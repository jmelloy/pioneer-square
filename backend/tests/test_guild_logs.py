"""HTTP regressions for guild-scoped log ownership and filter semantics."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from helpers import (
    _sync_session,
    insert_agent,
    insert_guild,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import Task, TaskLog
from sqlalchemy import delete


@pytest.fixture
def logs(client):
    http, db_url = client
    prefix = uuid4().hex[:10]
    guilds = [f"logs-{prefix}-{side}" for side in ("own", "foreign")]
    objects = []
    now = datetime.now(UTC)
    for guild in guilds:
        insert_guild(
            db_url,
            guild,
            owner_user_id="gh-user-test" if guild == guilds[0] else f"foreign-owner-{prefix}",
        )
        ids = {kind: f"{kind}-{guild}" for kind in ("task", "worker", "agent")}
        insert_worker(db_url, guild, ids["worker"], state="offline")
        insert_agent(db_url, guild, ids["agent"], worker_id=ids["worker"], state="offline")
        insert_task(db_url, guild, ids["task"], worker_id=ids["worker"], state="done")
        with _sync_session(db_url) as session:
            task = session.get(Task, ids["task"])
            task.finished_at = now
            session.add(task)
            session.add_all(
                [
                    TaskLog(
                        task_id=ids["task"],
                        worker_id=ids["worker"],
                        agent_id=ids["agent"],
                        timestamp=now,
                        line="task output",
                        data='{"input": "private payload"}',
                        level="tool",
                    ),
                    TaskLog(
                        worker_id=ids["worker"],
                        agent_id=ids["agent"],
                        timestamp=now - timedelta(seconds=1),
                        line="worker output",
                        data="invalid JSON",
                    ),
                    TaskLog(
                        worker_id=ids["worker"],
                        agent_id=ids["agent"],
                        timestamp=now - timedelta(seconds=2),
                        line="later inserted output",
                    ),
                ]
            )
            session.commit()
        objects.append(ids)
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    return http, db_url, f"/guilds/{guilds[0]}/logs", headers, objects


@pytest.mark.parametrize("kind", ["task", "worker", "agent"])
def test_foreign_object_returns_404(logs, kind):
    http, _, url, headers, (_, foreign) = logs
    response = http.get(url, params={f"{kind}_id": foreign[kind]}, headers=headers)
    assert response.status_code == 404
    assert response.json() == {"detail": f"{kind.title()} not found"}


@pytest.mark.parametrize("kind", ["task", "worker", "agent"])
def test_same_guild_history_payload_and_order(logs, kind):
    http, _, url, headers, (own, _) = logs
    response = http.get(url, params={f"{kind}_id": own[kind]}, headers=headers)
    assert response.status_code == 200
    rows = response.json()
    expected = {
        "task": ["task output"],
        "worker": ["worker output", "later inserted output"],
        "agent": ["task output", "worker output", "later inserted output"],
    }
    assert [row["line"] for row in rows] == expected[kind]
    for row in rows:
        assert row["worker_id"] == own["worker"]
        assert row["agent_id"] == own["agent"]
        assert "timestamp" in row
        assert set(row) == {"timestamp", "line", "worker_id", "agent_id", "task_id", "level"} | (
            {"detail"} if row["task_id"] else set()
        )
        if row["task_id"]:
            assert row["task_id"] == own["task"]
            assert row["detail"] == {"input": "private payload"}
            assert row["level"] == "tool"
        else:
            assert row["level"] is None


@pytest.mark.parametrize("kind", ["task", "worker", "agent"])
def test_missing_object_returns_404(logs, kind):
    http, _, url, headers, _ = logs
    response = http.get(url, params={f"{kind}_id": "missing"}, headers=headers)
    assert response.status_code == 404
    assert response.json() == {"detail": f"{kind.title()} not found"}


@pytest.mark.parametrize("kind", ["worker", "agent"])
def test_orphaned_logs_do_not_authorize_access(logs, kind):
    http, db_url, url, headers, _ = logs
    orphan = f"orphan-{uuid4().hex}"
    with _sync_session(db_url) as session:
        session.add(TaskLog(**{f"{kind}_id": orphan}, timestamp=datetime.now(UTC), line="orphan"))
        session.commit()
    assert http.get(url, params={f"{kind}_id": orphan}, headers=headers).status_code == 404


@pytest.mark.parametrize("kind", ["task", "worker", "agent"])
def test_owned_object_without_logs_returns_empty_list(logs, kind):
    http, db_url, url, headers, (own, _) = logs
    with _sync_session(db_url) as session:
        session.execute(delete(TaskLog).where(TaskLog.worker_id == own["worker"]))
        session.commit()
    response = http.get(url, params={f"{kind}_id": own[kind]}, headers=headers)
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize("kind", ["task", "worker", "agent"])
def test_authentication_and_membership(logs, kind):
    http, db_url, url, _, (own, _) = logs
    params = {f"{kind}_id": own[kind]}
    assert http.get(url, params=params).status_code == 401
    assert (
        http.get(url, params=params, headers={"Authorization": "Bearer invalid"}).status_code == 401
    )
    outsider = make_auth_token(db_url, user_id=f"outsider-{uuid4().hex}")
    assert (
        http.get(url, params=params, headers={"Authorization": f"Bearer {outsider}"}).status_code
        == 403
    )


@pytest.mark.parametrize("selected,lower", [("task", ["worker", "agent"]), ("worker", ["agent"])])
@pytest.mark.parametrize("lower_id", ["foreign", "missing"])
def test_lower_priority_filters_are_ignored(logs, selected, lower, lower_id):
    http, _, url, headers, (own, foreign) = logs
    params = {f"{selected}_id": own[selected]}
    params.update(
        {f"{kind}_id": foreign[kind] if lower_id == "foreign" else "missing" for kind in lower}
    )
    response = http.get(url, params=params, headers=headers)
    assert response.status_code == 200
    assert [row["line"] for row in response.json()] == (
        ["task output"] if selected == "task" else ["worker output", "later inserted output"]
    )


@pytest.mark.parametrize("selected,lower", [("task", ["worker", "agent"]), ("worker", ["agent"])])
@pytest.mark.parametrize("selected_id", ["foreign", "missing"])
def test_lower_priority_owned_filters_cannot_bypass_ownership(logs, selected, lower, selected_id):
    http, _, url, headers, (own, foreign) = logs
    params = {f"{selected}_id": foreign[selected] if selected_id == "foreign" else "missing"}
    params.update({f"{kind}_id": own[kind] for kind in lower})
    assert http.get(url, params=params, headers=headers).status_code == 404


def test_missing_filter_and_guild(logs):
    http, _, url, headers, (own, _) = logs
    assert http.get(url, headers=headers).status_code == 400
    assert (
        http.get(
            "/guilds/missing-guild/logs", params={"task_id": own["task"]}, headers=headers
        ).status_code
        == 404
    )
