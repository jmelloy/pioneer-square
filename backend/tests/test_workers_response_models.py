"""OpenAPI and wire-compatibility coverage for routes/workers.py responses."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
import worker_runtime
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from helpers import _sync_session, insert_guild, insert_worker, make_auth_token
from models import Guild, SpawnSettings, Task, Worker, WorkerEnrollment
from routes import workers
from sqlmodel import select
from utils import row_to_dict


@pytest.fixture(scope="module")
def worker_openapi():
    app = FastAPI()
    app.include_router(workers.router)
    return app.openapi()


@pytest.mark.parametrize(
    ("method", "path", "model", "array"),
    [
        ("post", "/workers", "WorkerRegistrationResponse", False),
        ("get", "/worker-enrollment-config", "WorkerEnrollmentConfigResponse", False),
        ("get", "/worker-enrollments", "WorkerEnrollmentResponse", True),
        (
            "post",
            "/worker-enrollments/{enrollment_id}/decision",
            "WorkerEnrollmentDecisionResponse",
            False,
        ),
        ("post", "/spawn-worker", "SpawnWorkerResponse", False),
        ("get", "/spawn-credentials", "SpawnCredentialsResponse", False),
        ("get", "/workers/{worker_id}/capabilities", "WorkerCapabilitiesResponse", False),
        ("post", "/workers/{worker_id}/tasks", "AssignedWorkerTaskResponse", False),
        ("get", "/workers/{worker_id}/tasks", "WorkerTaskResponse", True),
        ("get", "/spawn-settings", "SpawnSettingsResponse", False),
        ("put", "/spawn-settings", "SpawnSettingsSavedResponse", False),
        ("get", "/spawn-defaults", "SpawnDefaultsResponse", False),
        ("put", "/spawn-defaults", "SpawnDefaultsResponse", False),
        ("post", "/workers/{worker_id}/message", "WorkerMessageResponse", False),
        ("post", "/workers/{worker_id}/shutdown", "WorkerShutdownResponse", False),
    ],
)
def test_worker_routes_publish_named_response_schemas(worker_openapi, method, path, model, array):
    operation = worker_openapi["paths"]["/guilds/{guild_id}" + path][method]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    if array:
        assert schema["type"] == "array"
        schema = schema["items"]
    assert schema == {"$ref": "#/components/schemas/" + model}


def test_worker_openapi_preserves_variants_required_nulls_and_nested_types(worker_openapi):
    operation = worker_openapi["paths"]["/guilds/{guild_id}/worker-enrollments"]["post"]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema["anyOf"] == [
        {"$ref": "#/components/schemas/PendingWorkerEnrollmentResponse"},
        {"$ref": "#/components/schemas/ApprovedWorkerEnrollmentResponse"},
    ]
    schemas = worker_openapi["components"]["schemas"]
    pending = schemas["PendingWorkerEnrollmentResponse"]
    assert set(pending["properties"]) == {"id", "status"}
    assert pending["properties"]["status"]["const"] == "pending"
    registration = schemas["WorkerRegistrationResponse"]
    assert set(registration["required"]) == set(registration["properties"])
    assert {"type": "null"} in registration["properties"]["org"]["anyOf"]
    assert registration["properties"]["repos"]["items"] == {"type": "string"}
    enrollment = schemas["WorkerEnrollmentResponse"]
    assert enrollment["properties"]["repos"]["type"] == "string"
    task = schemas["WorkerTaskResponse"]
    assert set(task["properties"]) == {column.name for column in Task.__table__.columns}
    assert set(task["required"]) == set(task["properties"])
    assert {"type": "null"} in task["properties"]["phase"]["anyOf"]
    settings = schemas["SpawnSettingsResponse"]
    assert not settings.get("required")
    assert {"type": "null"} in settings["properties"]["provider"]["anyOf"]
    assert settings["properties"]["toolEnvVars"]["additionalProperties"]["items"] == {
        "$ref": "#/components/schemas/EnvVarPair"
    }
    capabilities = schemas["WorkerCapabilitiesResponse"]
    assert set(capabilities["required"]) == {"tool", "tools", "models"}
    assert {"type": "null"} in capabilities["properties"]["tool"]["anyOf"]
    assert capabilities["properties"]["tools"]["items"] == {"type": "string"}
    assert capabilities["properties"]["models"]["additionalProperties"]["items"] == {
        "$ref": "#/components/schemas/WorkerCapabilityModel"
    }
    assert set(schemas["WorkerCapabilityModel"]["required"]) == {"provider", "id", "name"}
    credentials = schemas["SpawnCredentialsResponse"]["properties"]
    assert credentials["guild_tool_env_vars"]["additionalProperties"]["items"] == {
        "$ref": "#/components/schemas/MaskedSpawnEnvVar"
    }


def _auth(db_url):
    return {"Authorization": f"Bearer {make_auth_token(db_url)}"}


def test_worker_registration_keeps_nulls_token_and_iso_offset(client):
    http, db_url = client
    insert_guild(db_url, "typed-worker-registration")
    response = http.post(
        "/guilds/typed-worker-registration/workers", json={"repos": ["owner/repo"]}
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    with _sync_session(db_url) as db:
        worker = db.get(Worker, payload["id"])
        assert payload == {
            "id": worker.id,
            "name": worker.name,
            "repos": ["owner/repo"],
            "org": None,
            "created_at": worker.created_at.astimezone(UTC).isoformat(),
            "auth_token": worker.auth_token,
        }
    assert payload["created_at"].endswith("+00:00")
    assert payload["auth_token"]


@pytest.mark.parametrize("approve", [True, False])
def test_worker_enrollment_variants_do_not_add_credentials_to_pending(client, monkeypatch, approve):
    http, db_url = client
    guild = f"typed-enrollment-{approve}"
    insert_guild(db_url, guild)
    headers = _auth(db_url)
    monkeypatch.setenv("PIONEER_DNSID_ENROLLMENT_ENABLED", "true")
    monkeypatch.setenv("PIONEER_DNSID_ISSUER", "https://issuer.example")
    monkeypatch.setenv("PIONEER_DNSID_AUDIENCE", "pioneer-square")
    monkeypatch.setattr(
        "worker_enrollment._verify_token",
        Mock(return_value=("https://issuer.example", "agent.example")),
    )
    config = http.get(f"/guilds/{guild}/worker-enrollment-config")
    assert config.status_code == 200, config.text
    assert config.json() == {
        "issuer": "https://issuer.example",
        "audience": "pioneer-square:worker-enrollment:" + guild,
    }
    enrollment_url = f"/guilds/{guild}/worker-enrollments"
    enrollment_headers = {"Authorization": "Bearer enrollment-token"}
    response = http.post(enrollment_url, headers=enrollment_headers, json={"repos": ["a/b"]})
    assert response.status_code == 200, response.text
    pending = response.json()
    assert pending == {"id": pending["id"], "status": "pending"}
    listing = http.get(enrollment_url, headers=headers)
    assert listing.status_code == 200, listing.text
    with _sync_session(db_url) as db:
        row = db.get(WorkerEnrollment, pending["id"])
        # asyncpg returns timestamptz in UTC even when the sync connection does not.
        row.created_at = row.created_at.astimezone(UTC)
        assert listing.json() == [jsonable_encoder(row)]
    assert listing.json()[0]["repos"] == '["a/b"]'
    assert listing.json()[0]["approved_by"] is None
    assert listing.json()[0]["worker_id"] is None
    decision = http.post(
        enrollment_url + f"/{pending['id']}/decision",
        headers=headers,
        json={"approve": approve},
    )
    assert decision.status_code == 200, decision.text
    assert decision.json() == {
        "id": pending["id"],
        "status": "approved" if approve else "rejected",
    }
    claim = http.post(enrollment_url, headers=enrollment_headers, json={})
    if not approve:
        assert claim.status_code == 403
        assert claim.json() == {"detail": "Worker enrollment rejected"}
        return
    assert claim.status_code == 200, claim.text
    approved = claim.json()
    with _sync_session(db_url) as db:
        worker = db.get(Worker, approved["id"])
        worker.created_at = worker.created_at.astimezone(UTC)
        assert approved == {
            "status": "approved",
            **jsonable_encoder(workers._registration_response(worker)),
        }
    assert approved["org"] is None
    assert approved["auth_token"]
    assert approved["created_at"].endswith("+00:00")


def test_spawn_settings_keep_absent_row_distinct_from_saved_empty_row(client):
    http, db_url = client
    insert_guild(db_url, "typed-spawn-settings")
    url = "/guilds/typed-spawn-settings/spawn-settings"
    headers = _auth(db_url)
    absent = http.get(url, headers=headers)
    assert absent.status_code == 200, absent.text
    assert absent.json() == {}
    saved = http.put(url, headers=headers, json={})
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"status": "saved"}
    assert http.get(url, headers=headers).json() == {
        "repos": [],
        "tools": [],
        "envVars": [],
        "provider": None,
        "model": None,
        "toolDefaults": {},
        "toolEnvVars": {},
    }
    populated = {
        "repos": ["a/b"],
        "tools": ["pi"],
        "envVars": [{"key": "TOKEN", "value": "secret"}],
        "provider": None,
        "model": None,
        "toolDefaults": {"pi": {"provider": "bedrock", "model": "a-model"}},
        "toolEnvVars": {"pi": [{"key": "PI_TOKEN", "value": "pi-secret"}]},
    }
    assert http.put(url, headers=headers, json=populated).json() == {"status": "saved"}
    assert http.get(url, headers=headers).json() == populated


def test_spawn_defaults_keep_explicit_nullable_agent_count(client):
    http, db_url = client
    insert_guild(db_url, "typed-spawn-defaults")
    url = "/guilds/typed-spawn-defaults/spawn-defaults"
    headers = _auth(db_url)
    assert http.get(url, headers=headers).json() == {"repos": [], "tools": [], "agent_count": None}
    defaults = {"repos": ["a/b"], "tools": ["pi"], "agent_count": 2}
    saved = http.put(url, headers=headers, json=defaults)
    assert saved.status_code == 200, saved.text
    assert saved.json() == defaults
    assert http.get(url, headers=headers).json() == defaults
    assert http.put(url, headers=headers, json={}).json() == {
        "repos": [],
        "tools": [],
        "agent_count": None,
    }


@pytest.mark.parametrize("runtime", ["docker", "ecs"])
def test_spawn_credentials_and_container_keep_audited_shapes(client, monkeypatch, runtime):
    http, db_url = client
    guild = "typed-spawn-" + runtime
    insert_guild(db_url, guild)
    headers = _auth(db_url)
    credentials_url = f"/guilds/{guild}/spawn-credentials"
    assert http.get(credentials_url, headers=headers).json() == {
        "guild_env_vars": [],
        "guild_tool_env_vars": {},
    }
    with _sync_session(db_url) as db:
        guild_pk = db.scalar(select(Guild.id).where(Guild.slug == guild))
        db.add(
            SpawnSettings(
                guild_id=guild_pk,
                user_id=None,
                env_vars={"TOKEN": "0123456789secret"},
                tool_env_vars={"pi": {"PI_KEY": "abc"}, "codex": {}},
                updated_at=datetime.now(UTC),
            )
        )
        db.commit()
    credentials = http.get(credentials_url, headers=headers)
    assert credentials.status_code == 200, credentials.text
    assert credentials.json() == {
        "guild_env_vars": [{"key": "TOKEN", "masked_value": "01…cret"}],
        "guild_tool_env_vars": {"pi": [{"key": "PI_KEY", "masked_value": "•••"}]},
    }
    monkeypatch.setattr(worker_runtime, "check_runtime_available", AsyncMock())
    monkeypatch.setattr(
        worker_runtime,
        "start_worker_container",
        AsyncMock(
            return_value=(
                worker_runtime.SpawnedWorker(
                    handle="spawn-handle", short_id="short-handle", runtime=runtime
                )
            )
        ),
    )
    spawned = http.post(f"/guilds/{guild}/spawn-worker", headers=headers, json={"repos": ["a/b"]})
    assert spawned.status_code == 200, spawned.text
    payload = spawned.json()
    assert payload == {
        "worker_id": payload["worker_id"],
        "container_id": "short-handle",
        "runtime": runtime,
    }
    assert payload["worker_id"].startswith("w-")


def test_worker_task_assignment_and_listing_keep_all_columns_and_nulls(client):
    http, db_url = client
    insert_guild(db_url, "typed-worker-tasks")
    insert_worker(db_url, "typed-worker-tasks", "w-typed-tasks")
    url = "/guilds/typed-worker-tasks/workers/w-typed-tasks/tasks"
    assigned = http.post(url, headers=_auth(db_url), json={"description": "Inspect typing"})
    assert assigned.status_code == 200, assigned.text
    task_id = assigned.json()["id"]
    assert assigned.json() == {"id": task_id, "worker_id": "w-typed-tasks", "state": "pending"}
    with _sync_session(db_url) as db:
        task = db.get(Task, task_id)
        task.phase = None
        db.commit()
        task.created_at = task.created_at.astimezone(UTC)
        expected = jsonable_encoder(row_to_dict(task))
    listed = http.get(url)
    assert listed.status_code == 200, listed.text
    assert listed.json() == [expected]
    assert expected["created_at"].endswith("+00:00")
    assert expected["phase"] is None
    assert expected["finished_at"] is None
    assert expected["session_id"] is None
    assert "conversation_id" not in expected


def test_worker_control_responses_are_status_only_and_errors_stay_errors(client, monkeypatch):
    http, db_url = client
    insert_guild(db_url, "typed-worker-controls")
    insert_worker(db_url, "typed-worker-controls", "w-typed-controls")
    headers = _auth(db_url)
    url = "/guilds/typed-worker-controls/workers/w-typed-controls"
    monkeypatch.setattr(workers, "broadcast_msg", AsyncMock())
    monkeypatch.setattr(workers, "emit_terminal_line", AsyncMock())
    monkeypatch.setattr(workers, "spawn", lambda coro, **kwargs: coro.close())
    message = http.post(url + "/message", headers=headers, json={"message": "hello"})
    assert message.status_code == 200, message.text
    assert message.json() == {"status": "sent"}
    empty = http.post(url + "/message", headers=headers, json={"message": " "})
    assert empty.status_code == 400
    assert empty.json() == {"detail": "Empty message"}
    shutdown = http.post(url + "/shutdown", headers=headers)
    assert shutdown.status_code == 200, shutdown.text
    assert shutdown.json() == {"status": "shutdown-signalled"}
