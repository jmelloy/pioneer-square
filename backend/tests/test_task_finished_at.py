"""Tests for tasks.finished_at (replaced the deleted_at soft delete).

A task is active while ``finished_at`` is NULL. Finalize and cancel stamp the
field regardless of issue state. Finished rows are kept, just hidden from active lists.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from helpers import (  # noqa: E402
    _sync_session,
    insert_conversation,
    insert_guild,
    insert_task,
    make_auth_token,
    raw_conn,
)
from models import GithubPullRequest, Task  # noqa: E402
from sqlalchemy import select, update  # noqa: E402
from sqlmodel import col  # noqa: E402


def _auth(db_url: str) -> dict:
    return {"Authorization": f"Bearer {make_auth_token(db_url)}"}


def _create_worker(test_client, guild_id: str) -> str:
    return test_client.post(f"/guilds/{guild_id}/workers", json={"repos": []}).json()["id"]


def _create_task(test_client, guild_id: str, worker_id: str, desc: str, db_url: str) -> str:
    resp = test_client.post(
        f"/guilds/{guild_id}/workers/{worker_id}/tasks",
        json={"description": desc, "tool": "claude"},
        headers=_auth(db_url),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _set_finished_at(db_url: str, task_id: str, finished_at: datetime | None) -> None:
    with _sync_session(db_url) as session:
        session.execute(update(Task).where(col(Task.id) == task_id).values(finished_at=finished_at))
        session.commit()


def _set_issue(db_url: str, task_id: str, number: int, state: str) -> None:
    with _sync_session(db_url) as session:
        session.execute(
            update(Task)
            .where(col(Task.id) == task_id)
            .values(issue_repo="o/r", issue_number=number, issue_state=state)
        )
        session.commit()


def _read_task(db_url: str, task_id: str) -> dict:
    with _sync_session(db_url) as session:
        row = session.execute(select(Task).where(col(Task.id) == task_id)).scalar_one_or_none()
    return dict(row.model_dump()) if row else {}


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_migration_replaces_deleted_at_with_finished_at(client):
    _, db_url = client
    with raw_conn(db_url) as (conn, cur):
        cur.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'tasks' AND column_name IN ('deleted_at', 'finished_at')
        """)
        cols = {r["column_name"] for r in cur.fetchall()}
    assert cols == {"finished_at"}


# ---------------------------------------------------------------------------
# Listing hides finished tasks; logs stay readable
# ---------------------------------------------------------------------------


def test_list_hides_finished_tasks(client):
    test_client, db_url = client
    insert_guild(db_url, "gsd01")
    worker_id = _create_worker(test_client, "gsd01")
    t_live = _create_task(test_client, "gsd01", worker_id, "live task", db_url)
    t_done = _create_task(test_client, "gsd01", worker_id, "finished", db_url)
    _set_finished_at(db_url, t_done, datetime.now(UTC))

    resp = test_client.get("/guilds/gsd01/tasks", headers=_auth(db_url))
    assert resp.status_code == 200
    ids = {t["id"] for t in resp.json()}
    assert t_live in ids
    assert t_done not in ids
    assert _read_task(db_url, t_done)["id"] == t_done  # row is kept


def test_conversation_tasks_include_finished_and_secondary_links(client):
    test_client, db_url = client
    insert_guild(db_url, "g-history")
    conv = insert_conversation(db_url, "g-history")
    other = insert_conversation(db_url, "g-history")
    insert_task(db_url, "g-history", "t-history-live", conversation_id=conv)
    insert_task(db_url, "g-history", "t-history-done", conversation_id=other)
    insert_task(db_url, "g-history", "t-history-other", conversation_id=other)
    from models import Task, link_conversation_task
    from sqlalchemy import update

    with _sync_session(db_url) as session:
        session.execute(link_conversation_task(conv, "t-history-done"))
        session.execute(
            update(Task).where(Task.id == "t-history-live").values(issue_title="Clean up tables")
        )
        session.commit()
    _set_finished_at(db_url, "t-history-done", datetime.now(UTC))

    resp = test_client.get(f"/guilds/g-history/tasks?conversation_id={conv}", headers=_auth(db_url))
    assert resp.status_code == 200
    assert {t["id"] for t in resp.json()} == {"t-history-live", "t-history-done"}
    # The context pane shows the issue title when the GitHub cache has none.
    titles = {t["id"]: t["issue_title"] for t in resp.json()}
    assert titles["t-history-live"] == "Clean up tables"
    assert test_client.get(f"/guilds/g-history/tasks?conversation_id={conv}").status_code == 401
    insert_guild(db_url, "g-history-other")
    resp = test_client.get(
        f"/guilds/g-history-other/tasks?conversation_id={conv}", headers=_auth(db_url)
    )
    assert resp.status_code == 200
    assert resp.json() == []


def test_conversation_task_pr_status_comes_from_cache(client):
    api, db_url = client
    guild = "g-pr-history"
    insert_guild(db_url, guild)
    conv = insert_conversation(db_url, guild)
    insert_task(
        db_url,
        guild,
        "t-pr-history",
        conversation_id=conv,
        state="done",
        pr_url="https://github.com/o/app/pull/4339",
    )
    _set_finished_at(db_url, "t-pr-history", datetime.now(UTC))
    with _sync_session(db_url) as db:
        now = datetime.now(UTC)
        db.add(
            GithubPullRequest(
                repo="o/app",
                number=4339,
                title="Cleanup",
                state="merged",
                merged=True,
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()

    response = api.get(f"/guilds/{guild}/tasks?conversation_id={conv}", headers=_auth(db_url))
    assert response.status_code == 200
    [task] = response.json()
    assert task["completion_reason"] is None
    assert task.get("pr_state") == "merged"


def test_get_task_logs_accessible_after_finish(client):
    test_client, db_url = client
    insert_guild(db_url, "gsd03")
    worker_id = _create_worker(test_client, "gsd03")
    task_id = _create_task(test_client, "gsd03", worker_id, "task", db_url)
    _set_finished_at(db_url, task_id, datetime.now(UTC))
    resp = test_client.get(f"/guilds/gsd03/tasks/{task_id}/logs", headers=_auth(db_url))
    assert resp.status_code == 200
    assert resp.json() == {"logs": [], "next_cursor": None}
    insert_guild(db_url, "gsd03-other")
    assert (
        test_client.get(
            f"/guilds/gsd03-other/tasks/{task_id}/logs", headers=_auth(db_url)
        ).status_code
        == 404
    )
    assert test_client.get(f"/guilds/gsd03/tasks/{task_id}/logs").status_code == 401
    outsider = {
        "Authorization": "Bearer "
        + make_auth_token(db_url, user_id="gh-archived-logs-outsider", username="outsider")
    }
    assert (
        test_client.get(f"/guilds/gsd03/tasks/{task_id}/logs", headers=outsider).status_code == 403
    )


# ---------------------------------------------------------------------------
# Finalize endpoint
# ---------------------------------------------------------------------------


def test_finalize_endpoint_stamps_now(client):
    test_client, db_url = client
    insert_guild(db_url, "gsd04")
    worker_id = _create_worker(test_client, "gsd04")
    task_id = _create_task(test_client, "gsd04", worker_id, "task", db_url)

    before = datetime.now(UTC)
    resp = test_client.post(f"/guilds/gsd04/tasks/{task_id}/finalize", headers=_auth(db_url))
    assert resp.status_code == 200, resp.text
    parsed = datetime.fromisoformat(resp.json()["finishedAt"])
    assert timedelta(minutes=-1) <= parsed - before <= timedelta(minutes=1)
    assert _read_task(db_url, task_id)["finished_at"] == parsed


def test_finalize_endpoint_finishes_task_without_closing_its_issue(client, monkeypatch):
    monkeypatch.setattr("task_lifecycle.finalize_issue_phase", AsyncMock())
    monkeypatch.setattr("task_lifecycle.sync_task_links", AsyncMock())
    test_client, db_url = client
    insert_guild(db_url, "gsd05")
    worker_id = _create_worker(test_client, "gsd05")
    task_id = _create_task(test_client, "gsd05", worker_id, "task", db_url)
    _set_issue(db_url, task_id, 7, "open")

    resp = test_client.post(f"/guilds/gsd05/tasks/{task_id}/finalize", headers=_auth(db_url))
    assert resp.status_code == 200, resp.text
    row = _read_task(db_url, task_id)
    assert row["state"] == "done"
    assert row["finished_at"] is not None
    assert row["finished_at"] == datetime.fromisoformat(resp.json()["finishedAt"])
    assert (row["issue_number"], row["issue_state"]) == (7, "open")

    ids = {t["id"] for t in test_client.get("/guilds/gsd05/tasks", headers=_auth(db_url)).json()}
    assert task_id not in ids


# ---------------------------------------------------------------------------
# Foreman tool schema + prompt no longer expose an expiry knob
# ---------------------------------------------------------------------------


def test_finalize_task_schema_has_no_expiry_fields():
    from foreman.tools import FOREMAN_TOOLS

    finalize = next(t for t in FOREMAN_TOOLS if t["name"] == "finalize_task")
    props = finalize["input_schema"]["properties"]
    assert "expires_in_seconds" not in props
    assert "deleted_at" not in props
    assert set(props) == {"task_id", "outcome"}
    assert finalize["input_schema"]["required"] == ["task_id"]


def test_foreman_prompt_drops_expiry_knob():
    from foreman.prompt import FOREMAN_SYSTEM

    assert "expires_in_seconds" not in FOREMAN_SYSTEM


def test_mcp_list_tasks_hides_finished(client):
    import asyncio

    import routes.mcp as mcp

    test_client, db_url = client
    insert_guild(db_url, "gsd09")
    worker_id = _create_worker(test_client, "gsd09")
    t_live = _create_task(test_client, "gsd09", worker_id, "live", db_url)
    t_done = _create_task(test_client, "gsd09", worker_id, "done", db_url)
    _set_finished_at(db_url, t_done, datetime.now(UTC))

    text = str(asyncio.run(mcp._list_tasks({"guild_id": "gsd09"}, "p")))
    assert t_live in text
    assert t_done not in text
