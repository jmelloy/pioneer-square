"""Task action OpenAPI and HTTP serialization contracts, without a database."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from database import get_db_dep
from fastapi import FastAPI, HTTPException
from routes import tasks
from starlette.testclient import TestClient

TASK_PATH = "/guilds/{guild_id}/tasks/{task_id}"
TASK_URL = "/guilds/guild/tasks/t-test"
FINISHED_AT = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
ACTION_STATUSES = {
    "retry": "queued_for_foreman",
    "followup": "queued_for_foreman",
    "redirect": "redirected",
    "message": "sent",
    "cancel": "cancelled",
    "finalize": "finalized",
}
RESPONSE_MODELS = [
    (
        "post",
        TASK_PATH + "/notifications/{notification_id}/read",
        "TaskNotificationReadResponse",
    ),
    (
        "post",
        "/guilds/{guild_id}/tasks/notifications/read",
        "TaskNotificationReadResponse",
    ),
    ("get", TASK_PATH + "/actions", "TaskActionsResponse"),
    ("post", TASK_PATH + "/actions", "TaskActionResponse"),
    ("post", TASK_PATH + "/followup", "TaskActionResponse"),
    ("post", TASK_PATH + "/finalize", "TaskFinalizeResponse"),
    ("post", TASK_PATH + "/message", "TaskActionResponse"),
    ("post", TASK_PATH + "/cancel", "TaskActionResponse"),
    ("post", TASK_PATH + "/redirect", "TaskActionResponse"),
]


@pytest.fixture(scope="module")
def task_app():
    app = FastAPI()
    app.include_router(tasks.router)
    return app


@pytest.fixture
def task_client(task_app, monkeypatch):
    db = Mock(exec=AsyncMock(), commit=AsyncMock(), get=AsyncMock())
    db.get.return_value = SimpleNamespace(pending=True)
    task_app.dependency_overrides[get_db_dep] = lambda: db
    task_app.dependency_overrides[tasks.require_user] = lambda: "user"
    task_app.dependency_overrides[tasks._require_task_operator] = lambda: "user"
    task_app.dependency_overrides[tasks._inbox_member] = lambda: (1, "user")
    monkeypatch.setattr(tasks, "ensure_membership", AsyncMock(return_value="member"))
    monkeypatch.setattr(
        tasks,
        "_action_task",
        AsyncMock(return_value=SimpleNamespace(id="t-test", guild_id=1, state="working")),
    )
    monkeypatch.setattr(
        tasks, "task_controls", AsyncMock(return_value=(list(get_args(tasks.TaskAction)), None))
    )
    monkeypatch.setattr(tasks, "claim_task_request", AsyncMock(return_value=None))
    monkeypatch.setattr(
        tasks,
        "finalize_task",
        AsyncMock(return_value=SimpleNamespace(finalized=True, finished_at=FINISHED_AT)),
    )
    for name in (
        "_cancel_task",
        "request_foreman_action",
        "send_task_command",
        "broadcast_msg",
        "broadcast",
    ):
        monkeypatch.setattr(tasks, name, AsyncMock())
    with TestClient(task_app) as client:
        yield client, db
    task_app.dependency_overrides.clear()


@pytest.mark.parametrize(("method", "path", "model"), RESPONSE_MODELS)
def test_task_action_openapi_names_all_nine_response_models(task_app, method, path, model):
    document = task_app.openapi()
    response = document["paths"][path][method]["responses"]["200"]
    assert response["content"]["application/json"]["schema"] == {
        "$ref": f"#/components/schemas/{model}"
    }


def test_task_action_openapi_preserves_fields_statuses_and_open_states(task_app):
    schemas = task_app.openapi()["components"]["schemas"]
    expected_fields = {
        "TaskNotificationReadResponse": {"status"},
        "TaskActionsResponse": {"state", "actions"},
        "TaskActionResponse": {"status", "taskId"},
        "TaskFinalizeResponse": {"status", "taskId", "finishedAt"},
    }
    for name, fields in expected_fields.items():
        assert set(schemas[name]["properties"]) == fields
        assert set(schemas[name]["required"]) == fields
    assert schemas["TaskNotificationReadResponse"]["properties"]["status"]["const"] == "ok"
    actions = schemas["TaskActionsResponse"]["properties"]
    assert actions["state"] == {"type": "string", "title": "State"}
    assert actions["actions"]["type"] == "array"
    assert set(actions["actions"]["items"]["enum"]) == set(get_args(tasks.TaskAction))
    response = schemas["TaskActionResponse"]["properties"]
    assert set(response["status"]["enum"]) == set(ACTION_STATUSES.values())
    assert response["taskId"]["type"] == "string"
    finalize = schemas["TaskFinalizeResponse"]["properties"]
    assert finalize["status"]["const"] == "finalized"
    assert finalize["finishedAt"]["type"] == "string"


def test_only_small_task_operations_have_response_models():
    typed_operations = {
        (method.lower(), route.path)
        for route in tasks.router.routes
        if getattr(route, "response_model", None) is not None
        for method in route.methods
    }
    assert typed_operations == {(method, path) for method, path, _ in RESPONSE_MODELS}


@pytest.mark.parametrize("actions", [[], list(get_args(tasks.TaskAction))])
def test_action_discovery_keeps_unknown_state_strings(task_client, actions):
    client, _ = task_client
    tasks._action_task.return_value.state = "worker-paused-v2"
    tasks.task_controls.return_value = (actions, None)
    response = client.get(TASK_URL + "/actions")
    assert response.status_code == 200
    assert response.json() == {"state": "worker-paused-v2", "actions": actions}


def test_notification_read_keeps_status_only_for_new_and_already_read(task_client):
    client, db = task_client
    notification = SimpleNamespace(read_at=None)
    db.exec.return_value = Mock(one_or_none=Mock(return_value=notification))
    for _ in range(2):
        response = client.post(TASK_URL + "/notifications/1/read")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    db.commit.assert_awaited_once()
    tasks.broadcast.assert_awaited_once()


def test_batch_notification_read_keeps_status_only(task_client):
    client, db = task_client
    db.exec.return_value = Mock(all=Mock(return_value=[("t-test",), ("t-other",)]))
    response = client.post(
        "/guilds/guild/tasks/notifications/read", json={"notification_ids": [1, 2]}
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    db.commit.assert_awaited_once()
    assert tasks.broadcast.await_count == 2


@pytest.mark.parametrize("action", ["followup", "finalize", "message", "cancel", "redirect"])
def test_legacy_actions_keep_status_task_id_and_finalize_timestamp(task_client, action):
    client, _ = task_client
    body = {"message": "hello"} if action == "message" else {"instructions": "continue"}
    response = client.post(TASK_URL + "/" + action, json=body)
    assert response.status_code == 200, response.text
    expected = {"status": ACTION_STATUSES[action], "taskId": "t-test"}
    if action == "finalize":
        expected["finishedAt"] = FINISHED_AT.isoformat()
    assert response.json() == expected


@pytest.mark.parametrize("action", list(get_args(tasks.TaskAction)))
def test_generic_action_and_replay_omit_finished_at(task_client, action):
    client, _ = task_client
    tasks.claim_task_request.side_effect = [None, "t-test"]
    body = {
        "action": action,
        "state": "working",
        "request_id": str(uuid4()),
        "instructions": "" if action in {"cancel", "finalize"} else "continue",
    }
    for _ in range(2):
        response = client.post(TASK_URL + "/actions", json=body)
        assert response.status_code == 200, response.text
        assert response.json() == {"status": ACTION_STATUSES[action], "taskId": "t-test"}
    handler = {
        "finalize": tasks.finalize_task,
        "cancel": tasks._cancel_task,
        "retry": tasks.request_foreman_action,
        "followup": tasks.request_foreman_action,
        "message": tasks.send_task_command,
        "redirect": tasks.send_task_command,
    }[action]
    handler.assert_awaited_once()


@pytest.mark.parametrize("status", [400, 404, 409, 422])
def test_action_errors_keep_status_and_detail(task_client, status):
    client, _ = task_client
    body = {"instructions": "continue"}
    if status == 400:
        body["instructions"] = " "
    elif status == 404:
        tasks._action_task.side_effect = HTTPException(status_code=404, detail="Task not found")
    elif status == 409:
        tasks.task_controls.return_value = ([], None)
    else:
        body = {}
    response = client.post(TASK_URL + "/followup", json=body)
    assert response.status_code == status
    if status == 422:
        assert response.json()["detail"][0]["loc"] == ["body", "instructions"]
    else:
        assert response.json() == {
            "detail": {
                400: "Instructions required",
                404: "Task not found",
                409: "Task changed or action unavailable",
            }[status]
        }
