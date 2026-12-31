"""Offline export and actual response serialization for the Swift types pilot."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from auth_deps import require_user
from database import get_db_dep
from fastapi import FastAPI
from routes.auth import router
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def exporter(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "export_openapi", ROOT / "scripts/export_openapi.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "DEFAULT_OUTPUT", tmp_path / "openapi.json")
    monkeypatch.setattr(module, "render_schema", Mock(return_value="{}\n"))
    monkeypatch.setattr(sys, "argv", ["export_openapi.py"])
    monkeypatch.setattr(
        module, "sys", SimpleNamespace(argv=sys.argv, platform="darwin", stderr=sys.stderr)
    )
    monkeypatch.setattr(module, "subprocess", SimpleNamespace(call=Mock(return_value=0)))
    return module


@pytest.mark.parametrize("check", [False, True])
@pytest.mark.parametrize("exit_code", [0, 7])
def test_export_with_swift_preserves_check_mode_and_exit_status(exporter, check, exit_code):
    exporter.DEFAULT_OUTPUT.write_text("{}\n")
    exporter.sys.argv += ["--swift", *(["--check"] if check else [])]
    exporter.subprocess.call.return_value = exit_code
    assert exporter.main() == exit_code
    assert exporter.DEFAULT_OUTPUT.read_text() == "{}\n"
    exporter.subprocess.call.assert_called_once_with(
        ["bash", str(exporter.ROOT / "ios/check-openapi.sh"), *(["--check"] if check else [])]
    )


def test_default_export_remains_python_only_on_linux(exporter):
    exporter.sys.platform = "linux"
    assert exporter.main() == 0
    exporter.subprocess.call.assert_not_called()


@pytest.mark.parametrize("invalid", ["platform", "output"])
def test_swift_export_rejects_unsupported_invocations_before_writing(exporter, invalid):
    exporter.sys.argv.append("--swift")
    if invalid == "platform":
        exporter.sys.platform = "linux"
    else:
        exporter.sys.argv += ["--output", str(exporter.ROOT / "other.json")]
    with pytest.raises(SystemExit, match="2"):
        exporter.main()
    exporter.render_schema.assert_not_called()
    exporter.subprocess.call.assert_not_called()
    assert not exporter.DEFAULT_OUTPUT.exists()


def test_stale_export_skips_swift_check(exporter):
    exporter.sys.argv += ["--check", "--swift"]
    assert exporter.main() == 1
    exporter.subprocess.call.assert_not_called()


@pytest.mark.parametrize(("username", "scope"), [("native-user", "repo read:user"), (None, None)])
def test_account_response_preserves_all_existing_fields(username, scope):
    app = FastAPI()
    app.include_router(router)
    row = SimpleNamespace(github_user_id="1703001", github_username=username, scope=scope)
    db = SimpleNamespace(exec=AsyncMock(return_value=Mock(first=Mock(return_value=row))))
    app.dependency_overrides[require_user] = lambda: "1703001"
    app.dependency_overrides[get_db_dep] = lambda: db
    with TestClient(app) as client:
        response = client.get("/auth/me")
    assert response.status_code == 200
    assert response.json() == {
        "github_user_id": "1703001",
        "github_username": username,
        "scope": scope,
    }


def test_account_missing_user_and_unauthorized_errors():
    app = FastAPI()
    app.include_router(router)
    db = SimpleNamespace(exec=AsyncMock(return_value=Mock(first=Mock(return_value=None))))
    app.dependency_overrides[get_db_dep] = lambda: db
    with TestClient(app) as client:
        response = client.get("/auth/me")
        assert response.status_code == 401
        assert isinstance(response.json()["detail"], str)
        db.exec.assert_not_awaited()
        app.dependency_overrides[require_user] = lambda: "missing"
        response = client.get("/auth/me")
        assert response.status_code == 404
        assert response.json() == {"detail": "User not found"}


def test_offline_export_is_deterministic_and_checks_drift(tmp_path):
    output = tmp_path / "openapi.json"
    command = [sys.executable, str(ROOT / "scripts/export_openapi.py"), "--output", str(output)]
    env = os.environ | {
        "DATABASE_URL": "not-a-database-url",
        "DEBUG_TOKEN": "must-not-enable-debug-routes",
        "VITE_DEV_URL": "http://127.0.0.1:1",
        "SENTRY_DSN": "must-not-initialize-sentry",
    }
    subprocess.run(command, env=env, check=True, capture_output=True)
    first = output.read_bytes()
    subprocess.run(command, env=env, check=True, capture_output=True)
    assert output.read_bytes() == first
    subprocess.run([*command, "--check"], env=env, check=True, capture_output=True)
    schema = json.loads(first)
    assert schema == json.loads((ROOT / "ios/openapi.json").read_text())
    assert not any(path.startswith("/debug/") for path in schema["paths"])
    assert "/{path}" not in schema["paths"]
    account = schema["paths"]["/auth/me"]["get"]
    assert account["operationId"] == "getAccount"
    assert account["security"] == [{"HTTPBearer": []}]
    assert account["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AuthMeOut"
    }
    account_schema = schema["components"]["schemas"]["AuthMeOut"]
    assert set(account_schema["required"]) == {"github_user_id", "github_username", "scope"}
    assert {"type": "null"} in account_schema["properties"]["github_username"]["anyOf"]
    conversations = schema["paths"]["/api/guilds/{guild_id}/conversations"]["get"]
    assert conversations["operationId"] == "listConversations"
    assert conversations["responses"]["200"]["content"]["application/json"]["schema"]["items"] == {
        "$ref": "#/components/schemas/ConversationOut"
    }
    output.write_text("{}\n")
    result = subprocess.run([*command, "--check"], env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert "artifact is stale" in result.stderr
