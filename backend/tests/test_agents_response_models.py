"""OpenAPI and HTTP serialization contracts for routes/agents.py."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from events import agent_owners
from fastapi import FastAPI
from helpers import (
    _sync_session,
    insert_agent,
    insert_guild,
    insert_task,
    insert_worker,
    make_auth_token,
)
from models import Agent, Task
from routes import agents


@pytest.fixture(scope="module")
def agent_openapi():
    app = FastAPI()
    app.include_router(agents.router)
    return app.openapi()


@pytest.mark.parametrize(
    ("method", "path", "model", "status", "fields"),
    [
        (
            "post",
            "/tasks/{task_id}/pi-ui-response",
            "PiUiQueuedResponse",
            "queued",
            {"status"},
        ),
        (
            "post",
            "/agents/{agent_id}/run",
            "AgentRunStartedResponse",
            "started",
            {"status", "agentId", "taskId", "tool"},
        ),
        (
            "delete",
            "/agents/{agent_id}/run",
            "AgentRunStoppedResponse",
            "stopped",
            {"status", "agentId", "taskId"},
        ),
    ],
)
def test_agent_openapi_publishes_exact_response_shapes(
    agent_openapi, method, path, model, status, fields
):
    operation = agent_openapi["paths"]["/guilds/{guild_id}" + path][method]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/" + model}
    response = agent_openapi["components"]["schemas"][model]
    assert set(response["properties"]) == fields
    assert set(response["required"]) == fields
    assert response["properties"]["status"]["const"] == status
    assert all(field["type"] == "string" for field in response["properties"].values())


def _auth(db_url):
    return {"Authorization": f"Bearer {make_auth_token(db_url)}"}


def test_agent_run_and_replay_keep_camel_case_and_stop_omits_tool(client, monkeypatch):
    http, db_url = client
    guild, worker, agent = "typed-agent-run", "w-typed-agent-run", "a-typed-agent-run"
    insert_guild(db_url, guild)
    insert_worker(db_url, guild, worker)
    insert_agent(db_url, guild, agent, worker_id=worker, state="idle")
    broadcast = AsyncMock()
    monkeypatch.setattr(agents, "broadcast_msg", broadcast)
    url = f"/guilds/{guild}/agents/{agent}/run"
    headers = _auth(db_url)
    request = {"tool": "PI", "prompt": "Check the wire contract", "request_id": str(uuid4())}
    started = http.post(url, headers=headers, json=request)
    assert started.status_code == 200, started.text
    task_id = started.json()["taskId"]
    assert started.json() == {
        "status": "started",
        "agentId": agent,
        "taskId": task_id,
        "tool": "pi",
    }
    replay = http.post(url, headers=headers, json=request)
    assert replay.status_code == 200, replay.text
    assert replay.json() == started.json()
    assert broadcast.await_count == 1
    with _sync_session(db_url) as db:
        row = db.get(Agent, agent)
        row.current_task_id = task_id
        row.state = "working"
        db.get(Task, task_id).state = "working"
        db.commit()
    stopped = http.delete(url, headers=headers)
    assert stopped.status_code == 200, stopped.text
    assert stopped.json() == {"status": "stopped", "agentId": agent, "taskId": task_id}
    repeated = http.delete(url, headers=headers)
    assert repeated.status_code == 409
    assert repeated.json() == {"detail": "Task is no longer running on this worker"}


def test_pi_ui_response_keeps_status_only_and_does_not_echo_private_input(client, monkeypatch):
    http, db_url = client
    guild, worker, agent, task = "typed-agent-ui", "w-typed-ui", "a-typed-ui", "t-typed-ui"
    insert_guild(db_url, guild)
    insert_worker(db_url, guild, worker)
    insert_task(db_url, guild, task, worker_id=worker, state="working", tool="pi")
    insert_agent(db_url, guild, agent, worker_id=worker, state="working", current_task_id=task)
    monkeypatch.setitem(agent_owners, agent, AsyncMock())
    send = AsyncMock()
    monkeypatch.setattr(agents, "send_ws_message", send)
    reply = {"id": "dialog-1", "value": "private-answer"}
    queued = http.post(
        f"/guilds/{guild}/tasks/{task}/pi-ui-response", headers=_auth(db_url), json=reply
    )
    assert queued.status_code == 200, queued.text
    assert queued.json() == {"status": "queued"}
    assert send.await_args.args[1].response == reply
