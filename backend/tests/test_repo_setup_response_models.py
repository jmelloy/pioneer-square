"""Wire contracts for routes/repo_setup.py using an isolated application."""

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from auth_deps import require_worker_or_member_path
from database import get_db_dep
from fastapi import FastAPI
from fastapi.routing import APIRoute
from models import RepositorySetupSettings
from routes import repo_setup
from starlette.testclient import TestClient

SETUP_URL = "/guilds/guild/repos/Acme/Widget/setup"
SETUP_PATH = "/guilds/{guild_id}/repos/{repo}/setup"


@pytest.fixture
def setup_client(monkeypatch):
    app = FastAPI()
    app.include_router(repo_setup.router)
    db = Mock(exec=AsyncMock(), commit=AsyncMock(), delete=AsyncMock())
    db.exec.return_value = Mock(one_or_none=Mock(return_value=None))
    app.dependency_overrides[get_db_dep] = lambda: db
    app.dependency_overrides[require_worker_or_member_path] = lambda: "worker:w-test"
    # require_member() creates a closure; override only this router's write dependency.
    for route in repo_setup.router.routes:
        if isinstance(route, APIRoute) and route.methods & {"PUT", "DELETE"}:
            app.dependency_overrides[route.dependant.dependencies[0].call] = lambda: "member"
    guild_pk = AsyncMock(return_value=1)
    monkeypatch.setattr(repo_setup, "get_guild_pk", guild_pk)
    with TestClient(app) as client:
        yield client, db


def test_missing_setup_serialization(setup_client):
    client, _ = setup_client
    response = client.get(SETUP_URL)
    assert response.status_code == 200
    assert response.json() == {
        "repo": "Acme/Widget",
        "setupCommands": [],
        "timeoutSeconds": 600,
        "updatedAt": None,
    }


@pytest.mark.parametrize("offset", [UTC, timezone(timedelta(hours=5, minutes=30))])
def test_stored_setup_preserves_isoformat_timestamp(setup_client, offset):
    client, db = setup_client
    timestamp = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=offset)
    row = RepositorySetupSettings(
        guild_id=1,
        repo="acme/widget",
        setup_commands=["npm ci", "make"],
        timeout_seconds=120,
        created_at=timestamp,
        updated_at=timestamp,
    )
    db.exec.return_value.one_or_none.return_value = row
    response = client.get(SETUP_URL)
    assert response.status_code == 200
    assert response.json() == {
        "repo": "Acme/Widget",
        "setupCommands": ["npm ci", "make"],
        "timeoutSeconds": 120,
        "updatedAt": timestamp.isoformat(),
    }


def test_put_and_delete_setup_serialization(setup_client, monkeypatch):
    client, db = setup_client
    timestamp = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = timestamp
    monkeypatch.setattr(repo_setup, "datetime", clock)
    response = client.put(SETUP_URL, json={"setup_commands": [" make ", ""], "timeout_seconds": 30})
    assert response.status_code == 200
    assert response.json() == {
        "repo": "Acme/Widget",
        "setupCommands": ["make"],
        "timeoutSeconds": 30,
        "updatedAt": "2026-01-02T03:04:05+00:00",
    }
    row = db.add.call_args.args[0]
    assert row.repo == "acme/widget"
    db.commit.assert_awaited_once()
    db.exec.return_value.one_or_none.return_value = row
    response = client.delete(SETUP_URL)
    assert response.status_code == 200
    assert response.json() == {"status": "deleted"}
    db.delete.assert_awaited_once_with(row)
    # Deleting an absent row remains a successful no-op.
    db.exec.return_value.one_or_none.return_value = None
    assert client.delete(SETUP_URL).json() == {"status": "deleted"}
    assert db.commit.await_count == 2


@pytest.mark.parametrize("method", ["get", "put", "delete"])
def test_setup_openapi_response_contracts(setup_client, method):
    client, _ = setup_client
    document = client.get("/openapi.json").json()
    response = document["paths"][SETUP_PATH][method]["responses"]["200"]
    model = "RepoSetupDeleteOut" if method == "delete" else "RepoSetupOut"
    assert response["content"]["application/json"]["schema"] == {
        "$ref": f"#/components/schemas/{model}"
    }
    schema = document["components"]["schemas"][model]
    if method == "delete":
        assert set(schema["properties"]) == {"status"}
        assert schema["required"] == ["status"]
        assert schema["properties"]["status"]["const"] == "deleted"
    else:
        fields = {"repo", "setupCommands", "timeoutSeconds", "updatedAt"}
        assert set(schema["properties"]) == fields
        assert set(schema["required"]) == fields
        properties = schema["properties"]
        assert properties["repo"]["type"] == "string"
        assert properties["setupCommands"]["type"] == "array"
        assert properties["setupCommands"]["items"] == {"type": "string"}
        assert properties["timeoutSeconds"]["type"] == "integer"
        assert properties["updatedAt"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
