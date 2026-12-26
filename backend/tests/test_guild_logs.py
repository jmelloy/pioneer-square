"""HTTP regressions for guild-scoped log ownership and filter semantics."""

import re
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
    rows = response.json()["logs"]
    assert response.json()["next_cursor"] is None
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
    assert response.json() == {"logs": [], "next_cursor": None}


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
    assert [row["line"] for row in response.json()["logs"]] == (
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


@pytest.fixture(params=["task", "worker", "agent", "guild-task", "viewer"])
def paged_logs(logs, request):
    http, db_url, guild_url, headers, (own, foreign) = logs
    kind = request.param
    if kind == "viewer":
        url = f"/api/task/{own['task']}/log"
        foreign_url = f"/api/task/{foreign['task']}/log"
        params = {}
    elif kind == "guild-task":
        url = f"{guild_url[:-5]}/tasks/{own['task']}/logs"
        foreign_url = f"{guild_url[:-5]}/tasks/{foreign['task']}/logs"
        params = {}
    else:
        url = foreign_url = guild_url
        params = {f"{kind}_id": own[kind]}
    with _sync_session(db_url) as session:
        session.execute(delete(TaskLog).where(TaskLog.worker_id == own["worker"]))
        for i in range(5):
            session.add(
                TaskLog(
                    task_id=None if kind == "worker" else own["task"],
                    worker_id=own["worker"],
                    agent_id=own["agent"],
                    timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                    line=str(i),
                )
            )
        session.commit()
    return http, db_url, url, foreign_url, headers, params, own, foreign, kind


def test_page_boundaries_stable_order_and_complete_history(paged_logs):
    http, _, url, _, headers, params, *_ = paged_logs
    cursor = None
    lines = []
    sizes = []
    while True:
        query = {**params, "limit": 2}
        if cursor is not None:
            query["cursor"] = cursor
        response = http.get(url, params=query, headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()
        assert http.get(url, params=query, headers=headers).json() == page
        sizes.append(len(page["logs"]))
        lines.extend(row["line"] for row in page["logs"])
        if page["next_cursor"] is None:
            break
        assert re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", page["next_cursor"])
        assert cursor is None or page["next_cursor"] > cursor
        cursor = page["next_cursor"]
    assert sizes == [2, 2, 1]
    assert lines == [str(i) for i in range(5)]
    # Exactly-full pages must terminate without an extra request.
    page = http.get(url, params={**params, "limit": 5}, headers=headers).json()
    assert len(page["logs"]) == 5
    assert page["next_cursor"] is None


def test_appends_between_pages_are_not_skipped(paged_logs):
    http, db_url, url, _, headers, params, own, _, kind = paged_logs
    page = http.get(url, params={**params, "limit": 2}, headers=headers).json()
    lines = [row["line"] for row in page["logs"]]
    with _sync_session(db_url) as session:
        session.add(
            TaskLog(
                task_id=None if kind == "worker" else own["task"],
                worker_id=own["worker"],
                agent_id=own["agent"],
                # A delayed timestamp must not put new output behind the cursor.
                timestamp=datetime(2025, 1, 1, tzinfo=UTC),
                line="appended",
            )
        )
        session.commit()
    while page["next_cursor"] is not None:
        page = http.get(
            url, params={**params, "limit": 2, "cursor": page["next_cursor"]}, headers=headers
        ).json()
        lines.extend(row["line"] for row in page["logs"])
    assert lines == ["0", "1", "2", "3", "4", "appended"]


def test_pagination_does_not_bypass_authorization(paged_logs):
    http, db_url, url, foreign_url, headers, params, _, foreign, kind = paged_logs
    page = http.get(url, params={**params, "limit": 1}, headers=headers).json()
    query = {**params, "cursor": page["next_cursor"], "limit": 1}
    assert http.get(url, params=query).status_code == 401
    outsider = make_auth_token(db_url, user_id=f"outsider-{uuid4().hex}")
    assert (
        http.get(url, params=query, headers={"Authorization": f"Bearer {outsider}"}).status_code
        == 403
    )
    if kind not in ("viewer", "guild-task"):
        query[f"{kind}_id"] = foreign[kind]
    assert http.get(foreign_url, params=query, headers=headers).status_code == (
        403 if kind == "viewer" else 404
    )


@pytest.mark.parametrize(
    "query",
    [
        {"limit": 0},
        {"limit": 1001},
        {"cursor": -1},
        {"cursor": "invalid"},
        {"cursor": 0},
        {"cursor": "8" + "0" * 25},
        {"cursor": "0" * 25},
        {"cursor": "0" * 25 + "I"},
        {"cursor": "0" * 25 + "a"},
    ],
)
def test_invalid_page_parameters(paged_logs, query):
    http, _, url, _, headers, params, *_ = paged_logs
    assert http.get(url, params={**params, **query}, headers=headers).status_code == 422


def test_default_page_is_bounded(logs):
    http, db_url, url, headers, (own, _) = logs
    with _sync_session(db_url) as session:
        session.add_all(
            TaskLog(task_id=own["task"], timestamp=datetime.now(UTC), line=str(i))
            for i in range(1001)
        )
        session.commit()
    page = http.get(url, params={"task_id": own["task"]}, headers=headers).json()
    assert len(page["logs"]) == 1000
    assert page["next_cursor"] is not None
    last = http.get(
        url, params={"task_id": own["task"], "cursor": page["next_cursor"]}, headers=headers
    ).json()
    assert len(last["logs"]) == 2
    assert last["next_cursor"] is None
