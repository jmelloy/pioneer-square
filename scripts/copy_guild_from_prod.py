#!/usr/bin/env python3
"""Copy one guild's recent working set from a backend's read-only /debug/query
into the local docker Postgres, to check UI changes against real data.

Smaller than scripts/dump_prod_db: no EC2 tunnel, and no credential tables.
Copies guilds, workers, conversations, conversation_tasks, tasks, task_logs,
messages, github_issues and github_pull_requests. Includes all guild conversations unless
--conversation is supplied; --since limits recent history, not conversations.
Includes the full logs of each copied task, regardless of --since.
Never reads github_tokens,
user_sessions, claude_credentials, guild_keys, push_tokens, llm_usage or
api_request_log. Nulls guilds.webhook_secret,
workers.auth_token, workers.container_id, workers.user_id and
tasks.thread_id, and marks copied workers offline and disabled so the
local backend never probes, reaps or respawns them.

Usage:
  DEBUG_TOKEN=... scripts/copy_guild_from_prod.py --guild 3 --dry-run
  DEBUG_TOKEN=... scripts/copy_guild_from_prod.py --guild 3 --member my-github-login
  DEBUG_TOKEN=... scripts/copy_guild_from_prod.py --guild 3 --since 30 --conversation 812

Environment:
  DEBUG_TOKEN          operator token for /debug/query (required; never pass on argv)
  PIONEER_BACKEND_URL  source backend (default: https://pioneer-square.melloy.life)
  LOCAL_DATABASE_URL   target, as psql sees it inside the compose postgres container
                       (default: postgresql://pioneer@/pioneer)
  COMPOSE_PROJECT_NAME compose project of the target stack (default: pioneer-square)

Rows go in with INSERT ... ON CONFLICT DO NOTHING, one transaction per table,
so a rerun is safe and a failed load keeps the tables before it. Messages are
fetched and loaded last, one page per transaction, so the rest shows up first.
A local row that already uses a copied id wins over the copy.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from export_task_log_fixtures import query  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PAGE_SIZE = 1000
CHUNK = 1000
# Foreign-key order: each table only points at tables earlier in this list.
LOAD_ORDER = (
    "guilds",
    "workers",
    "conversations",
    "tasks",
    "task_logs",
    "conversation_tasks",
    "github_issues",
    "github_pull_requests",
)
# Columns that hold a secret or point at a table that is not copied.
# workers.user_id points at users, which are not copied.
NULLED = {
    "guilds": ("webhook_secret",),
    "workers": ("auth_token", "container_id", "user_id"),
    "tasks": ("thread_id",),
}


def logged_query(backend_url: str, token: str, sql: str) -> list[dict]:
    print(f"[copy-guild] Query: {sql}", file=sys.stderr, flush=True)
    started = time.monotonic()
    try:
        rows = query(backend_url, token, sql)
    except (OSError, ValueError):
        print(
            f"[copy-guild] Failed after {time.monotonic() - started:.2f}s",
            file=sys.stderr,
            flush=True,
        )
        raise
    print(
        f"[copy-guild] {len(rows)} rows in {time.monotonic() - started:.2f}s",
        file=sys.stderr,
        flush=True,
    )
    return rows


def lit(value) -> str:
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise ValueError(f"Unexpected key value {value!r}")
    return str(value) if isinstance(value, int) else "'" + value.replace("'", "''") + "'"


def lits(values) -> str:
    return ",".join(lit(v) for v in sorted(values, key=str))


def fetch_pages(fetch, table: str, where: str):
    """Yield pages of ``SELECT * FROM table WHERE where`` by ascending id."""
    after = None
    while True:
        cursor = "" if after is None else f" AND id>{lit(after)}"
        page = fetch(f"SELECT * FROM {table} WHERE ({where}){cursor} ORDER BY id LIMIT {PAGE_SIZE}")
        if page:
            yield page
        if len(page) < PAGE_SIZE:
            return
        after = page[-1]["id"]


def fetch_all(fetch, table: str, where: str) -> list[dict]:
    return [row for page in fetch_pages(fetch, table, where) for row in page]


def fetch_by_ids(fetch, table: str, ids, column: str = "id") -> list[dict]:
    ids = sorted(ids, key=str)
    return [
        row
        for i in range(0, len(ids), CHUNK)
        for row in fetch_all(fetch, table, f"{column} IN ({lits(ids[i : i + CHUNK])})")
    ]


def message_where(guild: int, since_days: int, conversations: list[int]) -> str:
    where = f"guild_id={guild} AND created_at>=now() - interval '{int(since_days)} days'"
    if conversations:
        where += f" AND conversation_id IN ({lits(conversations)})"
    return where


def collect(fetch, guild: int, since_days: int, conversations: list[int]) -> dict[str, list[dict]]:
    """Everything but messages, which main() streams in last."""
    since = f"now() - interval '{int(since_days)} days'"
    g = f"guild_id={guild}"
    guilds = fetch(f"SELECT * FROM guilds WHERE id={guild}")
    if not guilds:
        raise ValueError(f"Guild {guild} not found")

    conv_where = f"{g} AND id IN ({lits(conversations)})" if conversations else g
    convs = fetch_all(fetch, "conversations", conv_where)
    conv_ids = {c["id"] for c in convs}
    links = fetch_by_ids(fetch, "conversation_tasks", conv_ids, "conversation_id")

    # ponytail: tasks only messages point at are not copied; those messages lose task_id.
    task_ids = {r["task_id"] for r in links if r.get("task_id")}
    if not conversations:
        task_ids |= {r["id"] for r in fetch_all(fetch, "tasks", f"{g} AND created_at>={since}")}
    tasks = [t for t in fetch_by_ids(fetch, "tasks", task_ids) if t["guild_id"] == guild]
    workers = fetch_by_ids(fetch, "workers", {t["worker_id"] for t in tasks if t.get("worker_id")})

    refs = {(r["repo"], r["pr_number"]) for r in links if r.get("pr_number")}
    refs |= {
        (t["pr_repo"], t["pr_number"]) for t in tasks if t.get("pr_repo") and t.get("pr_number")
    }
    issue_refs = {(r["repo"], r["issue_number"]) for r in links if r.get("issue_number")}
    issue_refs |= {
        (t["issue_repo"], t["issue_number"])
        for t in tasks
        if t.get("issue_repo") and t.get("issue_number")
    }
    repos = {guilds[0].get("primary_repo"), *(guilds[0].get("browse_repos") or [])}
    repos |= {repo for repo, _ in refs | issue_refs}
    repos.discard(None)

    def github(table: str, numbers) -> list[dict]:
        if not repos:
            return []
        where = f"repo IN ({lits(repos)}) AND updated_at>={since}"
        if conv_ids:
            where = f"{where} OR conversation_id IN ({lits(conv_ids)})"
        if numbers:
            pairs = ",".join(f"({lit(r)},{lit(n)})" for r, n in sorted(numbers))
            where = f"{where} OR (repo,number) IN ({pairs})"
        return fetch_all(fetch, table, where)

    return {
        "guilds": guilds,
        "conversations": convs,
        "workers": workers,
        "tasks": tasks,
        "task_logs": fetch_by_ids(fetch, "task_logs", {t["id"] for t in tasks}, "task_id"),
        "conversation_tasks": links,
        "github_issues": github("github_issues", issue_refs),
        "github_pull_requests": github("github_pull_requests", refs),
    }


def scrub(data: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """Null secrets and links to rows that are not in the copy, so foreign keys hold."""
    conv_ids = {c["id"] for c in data["conversations"]}
    task_ids = {t["id"] for t in data["tasks"]}
    for table, columns in NULLED.items():
        for row in data[table]:
            row.update(dict.fromkeys(columns))
    worker_ids = {w["id"] for w in data["workers"]}
    for row in data["workers"]:
        row.update(state="offline", disabled=True)
    for row in data["tasks"]:
        if row.get("worker_id") not in worker_ids:
            row["worker_id"] = None
    for table in ("github_issues", "github_pull_requests"):
        for row in data[table]:
            if row.get("conversation_id") not in conv_ids:
                row["conversation_id"] = None
    # A link row names exactly one of task/PR/issue (check constraint), so a link
    # to an uncopied task is dropped rather than nulled.
    data["conversation_tasks"] = [
        r
        for r in data["conversation_tasks"]
        if r["conversation_id"] in conv_ids
        and (r.get("task_id") is None or r["task_id"] in task_ids)
    ]
    return data


def scrub_messages(rows: list[dict], data: dict[str, list[dict]]) -> list[dict]:
    conv_ids = {c["id"] for c in data["conversations"]}
    task_ids = {t["id"] for t in data["tasks"]}
    for row in rows:
        if row.get("conversation_id") not in conv_ids:
            row["conversation_id"] = None
        if row.get("task_id") not in task_ids:
            row["task_id"] = None
    return rows


def insert_sql(table: str, rows: list[dict]) -> list[str]:
    payload = json.dumps(rows, ensure_ascii=False)
    columns, projection = "", "*"
    if table in ("messages", "task_logs"):
        # Legacy integers are local database state, not portable identities.
        keys = dict.fromkeys(key for row in rows for key in row if key != "legacy_id")
        projection = ",".join('"' + key.replace('"', '""') + '"' for key in keys)
        columns = f" ({projection})"
    out = [
        f"INSERT INTO {table}{columns} SELECT {projection} FROM json_populate_recordset(NULL::{table}, "
        f"{lit(payload)}::json) ON CONFLICT DO NOTHING;"
    ]
    if table not in ("tasks", "workers", "messages", "task_logs"):
        out.append(
            f"SELECT setval(pg_get_serial_sequence('{table}','id'), "
            f"GREATEST((SELECT max(id) FROM {table}), 1));"
        )
    return out


def build_sql(data: dict[str, list[dict]], member: str | None) -> str:
    guild = data["guilds"][0]
    # psql autocommits each statement: one transaction per table.
    out = [
        # ON CONFLICT would keep a different local guild under this id and
        # attach the copied rows to it.
        f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM guilds WHERE id={lit(guild['id'])} "
        f"AND slug<>{lit(guild['slug'])}) THEN RAISE EXCEPTION "
        f"'local guild {guild['id']} is a different guild'; END IF; END $$;",
    ]
    for table in LOAD_ORDER:
        if data[table]:
            out += insert_sql(table, data[table])
    if member:
        out.append(
            "DO $$ DECLARE uid text; BEGIN "
            f"SELECT id INTO uid FROM users WHERE github_login={lit(member)}; "
            "IF uid IS NULL THEN RAISE EXCEPTION 'no local user with that GitHub login; "
            "sign in locally once first'; END IF; "
            "INSERT INTO guild_members (guild_id, user_id, role, created_at) "
            f"SELECT {lit(guild['id'])}, uid, 'member', now() WHERE NOT EXISTS "
            f"(SELECT 1 FROM guild_members WHERE guild_id={lit(guild['id'])} "
            "AND user_id=uid AND deleted_at IS NULL); END $$;"
        )
    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--guild", type=int, required=True, help="Guild id to copy")
    parser.add_argument("--since", type=int, default=14, help="Days of history (default: 14)")
    parser.add_argument(
        "--conversation", type=int, action="append", default=[], help="Copy only these (repeatable)"
    )
    parser.add_argument("--member", help="Local GitHub login to add to the guild")
    parser.add_argument("--dry-run", action="store_true", help="Print row counts only")
    parser.add_argument(
        "--backend-url",
        default=os.environ.get("PIONEER_BACKEND_URL", "https://pioneer-square.melloy.life"),
    )
    args = parser.parse_args()
    url = urlsplit(args.backend_url)
    if (
        not (
            url.scheme == "https"
            or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
        )
        or url.username
        or url.password
    ):
        parser.error("Use HTTPS, or HTTP on localhost, without credentials in the URL")
    token = os.environ.get("DEBUG_TOKEN")
    if not token:
        parser.error("Set DEBUG_TOKEN in the environment; do not pass it on the command line")
    if args.since < 1:
        parser.error("--since must be at least 1 day")

    def fetch(sql: str) -> list[dict]:
        return logged_query(args.backend_url, token, sql)

    try:
        data = scrub(
            collect(
                fetch,
                args.guild,
                args.since,
                args.conversation,
            )
        )
    except urllib.error.HTTPError as exc:
        detail = "response body omitted"
        # Only expose the known timeout message; other errors can contain private row data.
        try:
            body = json.loads(exc.read(4096))
            if body == {"detail": "Query exceeded the 30s statement timeout"}:
                detail = body["detail"]
        except (OSError, ValueError):
            pass
        print(f"Copy failed: HTTP {exc.code} ({detail})", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as exc:
        print(f"Copy failed: {exc}", file=sys.stderr)
        return 1
    for table in LOAD_ORDER:
        print(f"{table:22} {len(data[table])}")

    target = os.environ.get("LOCAL_DATABASE_URL", "postgresql://pioneer@/pioneer")
    target = target.replace("postgresql+asyncpg://", "postgresql://")
    project = os.environ.get("COMPOSE_PROJECT_NAME", "pioneer-square")
    psql = ["docker", "compose", "-p", project, "exec", "-T", "postgres"]
    psql += ["psql", "-q", "-v", "ON_ERROR_STOP=1", "-d", target]

    def load(sql: str) -> bool:
        if args.dry_run:
            return True
        result = subprocess.run(psql, input=sql, text=True, cwd=ROOT, stdout=subprocess.DEVNULL)
        if result.returncode:
            print("Load stopped; tables loaded before the error are kept.", file=sys.stderr)
        return not result.returncode

    if not load(build_sql(data, args.member)):
        return 1
    messages = 0
    try:
        pages = fetch_pages(
            fetch, "messages", message_where(args.guild, args.since, args.conversation)
        )
        for page in pages:
            if not load("\n".join(insert_sql("messages", scrub_messages(page, data))) + "\n"):
                return 1
            messages += len(page)
    except (OSError, ValueError) as exc:
        print(f"Message copy stopped after {messages}: {exc}", file=sys.stderr)
        return 1
    print(f"{'messages':22} {messages}")
    if not args.dry_run:
        print("Loaded. Private production data: do not commit dumps or screenshots of it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
