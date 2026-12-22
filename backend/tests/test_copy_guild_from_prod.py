import importlib.util
import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/copy_guild_from_prod.py"
spec = importlib.util.spec_from_file_location("copy_guild_from_prod", SCRIPT)
copier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(copier)

FORBIDDEN = (
    "github_tokens",
    "user_sessions",
    "claude_credentials",
    "guild_keys",
    "push_tokens",
    "task_logs",
    "llm_usage",
    "api_request_log",
)


def fake_fetch(calls):
    tables = {
        "guilds": [{"id": 7, "slug": "g", "webhook_secret": "s3cret", "primary_repo": "o/r"}],
        "conversations": [{"id": n} for n in (1, 2, 3)],
        "conversation_tasks": [
            {"id": 1, "conversation_id": 1, "task_id": "t-a"},
            {"id": 2, "conversation_id": 1, "task_id": "t-other-guild"},
            {"id": 3, "conversation_id": 2, "pr_number": 5, "repo": "o/r"},
        ],
        "messages": [
            {"id": 10, "conversation_id": 1, "task_id": "t-a"},
            {"id": 11, "conversation_id": 99, "task_id": "t-gone"},
        ],
        "workers": [{"id": "w", "auth_token": "w-tok", "container_id": "c", "state": "busy"}],
        "tasks": [
            {"id": "t-a", "guild_id": 7, "worker_id": "w", "thread_id": "th", "pr_repo": None},
            {"id": "t-other-guild", "guild_id": 8, "worker_id": None, "thread_id": None},
        ],
        "github_issues": [],
        "github_pull_requests": [{"id": 4, "repo": "o/r", "number": 5, "conversation_id": 42}],
    }

    def fetch(sql):
        calls.append(sql)
        table = re.search(r"FROM (\w+)", sql).group(1)
        after = re.search(r"AND id>('?)([^' ]+)", sql)
        rows = tables[table]
        if after:
            key = after.group(2) if after.group(1) else int(after.group(2))
            rows = [r for r in rows if r["id"] > key]
        return rows[: copier.PAGE_SIZE]

    return fetch


def test_collect_pages_scrubs_and_orders(monkeypatch):
    monkeypatch.setattr(copier, "PAGE_SIZE", 2)
    calls = []
    data = copier.scrub(copier.collect(fake_fetch(calls), 7, 14, []))

    assert [c["id"] for c in data["conversations"]] == [1, 2, 3]  # paged past PAGE_SIZE
    assert not any(t in sql for sql in calls for t in FORBIDDEN)
    assert data["guilds"][0]["webhook_secret"] is None
    assert [t["id"] for t in data["tasks"]] == ["t-a"]
    assert data["tasks"][0]["worker_id"] == "w" and data["tasks"][0]["thread_id"] is None
    worker = data["workers"][0]
    assert worker["auth_token"] is None and worker["container_id"] is None
    assert worker["state"] == "offline" and worker["disabled"] is True
    assert [r["id"] for r in data["conversation_tasks"]] == [1, 3]
    assert data["messages"][1] == {"id": 11, "conversation_id": None, "task_id": None}
    assert data["github_pull_requests"][0]["conversation_id"] is None

    sql = copier.build_sql(data, "o'brien")
    inserts = re.findall(r"INSERT INTO (\w+) SELECT", sql)
    assert inserts == [
        "guilds",
        "workers",
        "conversations",
        "tasks",
        "conversation_tasks",
        "messages",
    ] + ["github_pull_requests"]
    assert "s3cret" not in sql and "w-tok" not in sql
    assert "github_login='o''brien'" in sql
    assert sql.startswith("BEGIN;") and sql.endswith("COMMIT;\n")
