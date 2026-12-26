import importlib.util
import io
import re
import urllib.error
from pathlib import Path

import pytest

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
            {"id": "00000000000000000000000010", "conversation_id": 1, "task_id": "t-a"},
            {"id": "00000000000000000000000011", "conversation_id": 99, "task_id": "t-gone"},
        ],
        "workers": [{"id": "w", "auth_token": "w-tok", "container_id": "c", "state": "busy"}],
        "tasks": [
            {"id": "t-a", "guild_id": 7, "worker_id": "w", "thread_id": "th", "pr_repo": None},
            {"id": "t-other-guild", "guild_id": 8, "worker_id": None, "thread_id": None},
        ],
        "task_logs": [
            {
                "id": "00000000000000000000000001",
                "task_id": "t-a",
                "line": "first",
                "data": '{"tool": "read"}',
            },
            {"id": "00000000000000000000000002", "task_id": "t-other-guild", "line": "excluded"},
            {
                "id": "00000000000000000000000003",
                "task_id": "t-a",
                "line": "last",
                "level": "worker",
            },
        ],
        "github_issues": [],
        "github_pull_requests": [{"id": 4, "repo": "o/r", "number": 5, "conversation_id": 42}],
    }

    def fetch(sql):
        calls.append(sql)
        table = re.search(r"FROM (\w+)", sql).group(1)
        after = re.search(r"AND id>('?)([^' ]+)", sql)
        rows = tables[table]
        if table == "task_logs":
            task_ids = re.search(r"task_id IN \(([^)]+)\)", sql).group(1)
            rows = [r for r in rows if copier.lit(r["task_id"]) in task_ids.split(",")]
        if after:
            key = after.group(2) if after.group(1) else int(after.group(2))
            rows = [r for r in rows if r["id"] > key]
        return rows[: copier.PAGE_SIZE]

    return fetch


def test_logged_query_reports_progress_without_rows_or_token(monkeypatch, capsys):
    rows = [{"webhook_secret": "private-row-data"}]
    monkeypatch.setattr(copier, "query", lambda *args: rows)
    times = iter([10.0, 12.5])
    monkeypatch.setattr(copier.time, "monotonic", lambda: next(times))

    assert (
        copier.logged_query("https://example.com", "private-token", "SELECT * FROM guilds") == rows
    )

    output = capsys.readouterr()
    assert "Query: SELECT * FROM guilds" in output.err
    assert "1 rows in 2.50s" in output.err
    assert "private" not in output.err
    assert not output.out


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (
            b'{"detail":"Query exceeded the 30s statement timeout"}',
            "Query exceeded the 30s statement timeout",
        ),
        (b'{"detail":"private-row-data"}', "response body omitted"),
        (b"<html>private-row-data</html>", "response body omitted"),
    ],
)
def test_main_reports_timed_out_query_safely(monkeypatch, capsys, body, detail):
    monkeypatch.setenv("DEBUG_TOKEN", "private-token")
    monkeypatch.setattr("sys.argv", [str(SCRIPT), "--guild", "7", "--dry-run"])
    times = iter([10.0, 40.1])
    monkeypatch.setattr(copier.time, "monotonic", lambda: next(times))

    def fail(*args):
        raise urllib.error.HTTPError(
            "https://example.com/debug/query", 504, "Gateway Timeout", {}, io.BytesIO(body)
        )

    monkeypatch.setattr(copier, "query", fail)
    assert copier.main() == 1

    output = capsys.readouterr()
    assert "Query: SELECT * FROM guilds WHERE id=7" in output.err
    assert "Failed after 30.10s" in output.err
    assert f"Copy failed: HTTP 504 ({detail})" in output.err
    assert "private" not in output.err
    assert not output.out


def test_fetch_by_ids_batches_without_losing_rows(monkeypatch):
    monkeypatch.setattr(copier, "PAGE_SIZE", 50)
    monkeypatch.setattr(copier, "CHUNK", 50)
    calls = []
    ids = set(range(125))

    def fetch(sql):
        calls.append(sql)
        batch = {int(value) for value in re.search(r"IN \(([\d,]+)\)", sql).group(1).split(",")}
        assert len(batch) <= 50
        assert sql.endswith("LIMIT 50")
        after = re.search(r"AND id>(\d+)", sql)
        return [
            {"id": value} for value in sorted(batch) if after is None or value > int(after.group(1))
        ][:50]

    rows = copier.fetch_by_ids(fetch, "conversations", ids)

    assert {row["id"] for row in rows} == ids
    assert len(rows) == len(ids)
    assert len(calls) == 5  # Two full batches need an empty page; the last is partial.


@pytest.mark.parametrize(
    ("conversations", "where"),
    [([], "guild_id=7"), ([1, 2], "guild_id=7 AND id IN (1,2)")],
)
def test_collect_conversations_without_history_filter(conversations, where):
    calls = []
    copier.collect(fake_fetch(calls), 7, 14, conversations)

    conversation_queries = [sql for sql in calls if sql.startswith("SELECT * FROM conversations ")]
    assert conversation_queries == [
        f"SELECT * FROM conversations WHERE ({where}) ORDER BY id LIMIT 1000"
    ]
    assert not any(sql.startswith("SELECT * FROM messages ") for sql in calls)
    message_where = copier.message_where(7, 14, conversations)
    assert "created_at>=now() - interval '14 days'" in message_where
    if conversations:
        assert "conversation_id IN (1,2)" in message_where


def test_collect_pages_scrubs_and_orders(monkeypatch):
    monkeypatch.setattr(copier, "PAGE_SIZE", 2)
    calls = []
    data = copier.scrub(copier.collect(fake_fetch(calls), 7, 14, []))

    assert [c["id"] for c in data["conversations"]] == [1, 2, 3]  # paged past PAGE_SIZE
    assert not any(t in sql for sql in calls for t in FORBIDDEN)
    assert data["guilds"][0]["webhook_secret"] is None
    assert [t["id"] for t in data["tasks"]] == ["t-a"]
    assert [r["id"] for r in data["task_logs"]] == [
        "00000000000000000000000001",
        "00000000000000000000000003",
    ]
    assert any(
        "FROM task_logs WHERE (task_id IN ('t-a')) AND id>'00000000000000000000000003'" in sql
        for sql in calls
    )
    assert data["tasks"][0]["worker_id"] == "w" and data["tasks"][0]["thread_id"] is None
    worker = data["workers"][0]
    assert worker["auth_token"] is None and worker["container_id"] is None
    assert worker["state"] == "offline" and worker["disabled"] is True
    assert [r["id"] for r in data["conversation_tasks"]] == [1, 3]
    messages = copier.scrub_messages(
        [
            {"id": "00000000000000000000000010", "conversation_id": 1, "task_id": "t-a"},
            {"id": "00000000000000000000000011", "conversation_id": 99, "task_id": "t-gone"},
        ],
        data,
    )
    assert messages == [
        {"id": "00000000000000000000000010", "conversation_id": 1, "task_id": "t-a"},
        {"id": "00000000000000000000000011", "conversation_id": None, "task_id": None},
    ]
    assert data["github_pull_requests"][0]["conversation_id"] is None

    sql = copier.build_sql(data, "o'brien")
    inserts = re.findall(r"INSERT INTO (\w+)(?: \([^)]*\))? SELECT", sql)
    assert inserts == [
        "guilds",
        "workers",
        "conversations",
        "tasks",
        "task_logs",
        "conversation_tasks",
        "github_pull_requests",
        "guild_members",
    ]
    assert "s3cret" not in sql and "w-tok" not in sql
    assert '"line": "first"' in sql and '"level": "worker"' in sql
    assert "excluded" not in sql
    assert "pg_get_serial_sequence('task_logs','id')" not in sql
    assert "pg_get_serial_sequence('conversations','id')" in sql
    assert "github_login='o''brien'" in sql
    # Autocommit: each table commits on its own, after the guild identity check.
    assert "BEGIN;" not in sql and "COMMIT;" not in sql
    assert sql.startswith("DO $$ BEGIN IF EXISTS")


def test_main_loads_messages_last_one_page_per_call(monkeypatch, capsys):
    monkeypatch.setenv("DEBUG_TOKEN", "token")
    monkeypatch.setattr("sys.argv", [str(SCRIPT), "--guild", "7"])
    monkeypatch.setattr(copier, "PAGE_SIZE", 1)
    calls = []
    monkeypatch.setattr(copier, "logged_query", lambda url, token, sql: fake_fetch(calls)(sql))
    loads = []
    monkeypatch.setattr(
        copier.subprocess,
        "run",
        lambda cmd, input, **kw: loads.append(input) or type("R", (), {"returncode": 0}),
    )

    assert copier.main() == 0

    assert "INSERT INTO conversations" in loads[0] and "INSERT INTO messages" not in loads[0]
    assert [re.findall(r"INSERT INTO (\w+)", sql) for sql in loads[1:]] == [["messages"]] * 2
    assert '"conversation_id": null' in loads[2]  # message 11's conversation is not copied
    assert "messages               2" in capsys.readouterr().out


def test_copy_logs_omits_database_only_legacy_id(client):
    from helpers import _sync_session
    from sqlalchemy import text

    _, db_url = client
    log_id = "00000000000000000000000077"
    sql = copier.insert_sql(
        "task_logs",
        [
            {
                "id": log_id,
                "legacy_id": 2147483647,
                "line": "copied",
                "timestamp": "2026-12-27T00:00:00Z",
            },
            {
                "id": "00000000000000000000000078",
                "line": "second",
                "timestamp": "2026-12-27T00:00:00Z",
                "level": "warning",
            },
        ],
    )
    with _sync_session(db_url) as session:
        session.execute(text(sql[0]))
        row = session.execute(
            text("SELECT id, legacy_id, line FROM task_logs WHERE id = :id"), {"id": log_id}
        ).one()
        assert row.id == log_id
        assert row.line == "copied"
        assert row.legacy_id is None
        assert (
            session.scalar(
                text("SELECT level FROM task_logs WHERE id = '00000000000000000000000078'")
            )
            == "warning"
        )
        session.rollback()
