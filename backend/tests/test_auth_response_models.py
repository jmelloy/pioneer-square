"""Wire contracts for routes/auth.py, without a database or OAuth network calls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from auth_deps import require_user, require_worker_or_member
from database import get_db_dep
from fastapi import FastAPI
from models import User
from routes import auth
from starlette.testclient import TestClient


@pytest.fixture
def auth_client():
    app = FastAPI()
    app.include_router(auth.router)
    db = Mock(exec=AsyncMock(), get=AsyncMock(), commit=AsyncMock())
    app.dependency_overrides[get_db_dep] = lambda: db
    app.dependency_overrides[require_user] = lambda: "42"
    app.dependency_overrides[require_worker_or_member] = lambda: "worker:w-test"
    with TestClient(app) as client:
        yield client, db


def test_login_serialization(auth_client, monkeypatch):
    client, _ = auth_client
    monkeypatch.setattr(auth, "GITHUB_CLIENT_ID", "configured")
    url = "https://github.com/login/oauth/authorize?state=test"
    authorize = Mock(return_value=url)
    monkeypatch.setattr(auth, "make_authorize_url", authorize)
    response = client.get("/auth/github/login", params={"return_to": "https://team.localhost"})
    assert response.status_code == 200
    assert response.json() == {"url": url}
    authorize.assert_called_once_with("https://team.localhost")

    start = Mock(return_value={"url": url, "state": "native-state"})
    monkeypatch.setattr(auth, "start_native_login", start)
    response = client.get("/auth/github/native/login", params={"code_challenge": "a" * 43})
    assert response.status_code == 200
    assert response.json() == {"url": url, "state": "native-state"}
    assert response.headers["cache-control"] == "no-store"
    start.assert_called_once_with("a" * 43)


def test_exchange_serialization_preserves_browser_credentials(auth_client, monkeypatch):
    client, _ = auth_client
    payload = {
        "login_token": "session-token",
        "gh_token": "github-token",
        "gh_user_id": "42",
        "gh_login": "octocat",
        "gh_name": "",
        "gh_avatar": "",
    }
    exchange = AsyncMock(return_value=payload)
    monkeypatch.setattr(auth, "create_session", exchange)
    response = client.post("/auth/github/exchange", json={"code": "code", "state": "state"})
    assert response.status_code == 200
    assert response.json() == payload
    exchange.assert_awaited_once_with("code", "state")

    native_exchange = AsyncMock(return_value={"login_token": "native-token", "gh_token": "private"})
    monkeypatch.setattr(auth, "exchange_native_login", native_exchange)
    response = client.post(
        "/auth/github/native/exchange",
        json={"code": "code", "state": "state", "code_verifier": "v" * 43},
    )
    assert response.status_code == 200
    assert response.json() == {"login_token": "native-token"}
    assert response.headers["cache-control"] == "no-store"
    native_exchange.assert_awaited_once_with("code", "state", "v" * 43)


@pytest.mark.parametrize("nullable", [False, True])
def test_profiles_preserve_nullable_fields(auth_client, nullable):
    client, db = auth_client
    username = None if nullable else "octocat"
    scope = None if nullable else "repo"
    db.exec.return_value = Mock(
        first=Mock(
            return_value=SimpleNamespace(github_user_id="42", github_username=username, scope=scope)
        )
    )
    response = client.get("/auth/me")
    assert response.status_code == 200
    assert response.json() == {"github_user_id": "42", "github_username": username, "scope": scope}

    profile = {
        "id": "42",
        "github_id": "42",
        "github_login": username,
        "email": None if nullable else "ada@example.com",
        "display_name": None if nullable else "Ada",
        "avatar_url": None if nullable else "https://example.com/avatar.png",
    }
    db.exec.side_effect = [
        Mock(one_or_none=Mock(return_value=SimpleNamespace(**profile))),
        Mock(all=Mock(return_value=[SimpleNamespace(slug="guild", name=None, role="viewer")])),
    ]
    response = client.get("/api/me")
    assert response.status_code == 200
    assert response.json() == {
        "user": profile,
        "memberships": [{"guild_id": "guild", "guild_name": None, "role": "viewer"}],
    }


@pytest.mark.parametrize("known", [False, True])
def test_task_identity_serialization(auth_client, monkeypatch, known):
    client, db = auth_client
    db.exec.return_value = Mock(one_or_none=Mock(return_value=SimpleNamespace(id=1)))
    task = SimpleNamespace(
        guild_id=1, worker_id="w-test", finished_at=None, user_id="42" if known else None
    )
    db.get.side_effect = [task, User(id="42", github_id="42", github_login="ada")]
    monkeypatch.setattr(
        auth, "get_app_bot_identity", lambda: ("app[bot]", "bot@example.com") if known else None
    )
    response = client.get(
        "/auth/github/task-identity", params={"guild_id": "guild", "task_id": "task"}
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "author": {"name": "ada", "email": "42+ada@users.noreply.github.com"} if known else None,
        "committer": {"name": "app[bot]", "email": "bot@example.com"} if known else None,
    }


def test_guest_and_logout_serialization(auth_client, monkeypatch):
    client, db = auth_client
    monkeypatch.setenv("TEST_MODE", "1")
    monkeypatch.setattr(auth.secrets, "token_urlsafe", lambda _: "guest-session")
    db.exec.return_value = Mock(one_or_none=Mock(return_value="dev-guild"))
    response = client.post("/auth/guest")
    assert response.status_code == 200
    assert response.json() == {
        "login_token": "guest-session",
        "slug": "dev-guild",
        "gh_user_id": "dev-guest",
        "gh_login": "dev-guest",
        "gh_name": "Dev Guest",
        "gh_avatar": "",
    }
    response = client.delete("/auth/logout", headers={"Authorization": "Bearer guest-session"})
    assert response.status_code == 200
    assert response.json() == {"status": "logged_out"}


@pytest.mark.parametrize(
    ("path", "method", "model", "fields"),
    [
        ("/auth/github/login", "get", "GithubLoginOut", {"url"}),
        ("/auth/github/native/login", "get", "NativeLoginOut", {"url", "state"}),
        ("/auth/github/native/exchange", "post", "NativeExchangeOut", {"login_token"}),
        (
            "/auth/github/exchange",
            "post",
            "GithubExchangeOut",
            {"login_token", "gh_token", "gh_user_id", "gh_login", "gh_name", "gh_avatar"},
        ),
        (
            "/auth/guest",
            "post",
            "GuestLoginOut",
            {"login_token", "slug", "gh_user_id", "gh_login", "gh_name", "gh_avatar"},
        ),
        ("/auth/github/task-identity", "get", "TaskIdentityOut", {"author", "committer"}),
        ("/auth/me", "get", "AuthMeOut", {"github_user_id", "github_username", "scope"}),
        ("/api/me", "get", "ApiMeOut", {"user", "memberships"}),
        ("/auth/logout", "delete", "LogoutOut", {"status"}),
    ],
)
def test_auth_openapi_response_contracts(auth_client, path, method, model, fields):
    client, _ = auth_client
    document = client.get("/openapi.json").json()
    response = document["paths"][path][method]["responses"]["200"]
    assert response["content"]["application/json"]["schema"] == {
        "$ref": f"#/components/schemas/{model}"
    }
    schema = document["components"]["schemas"][model]
    assert schema["type"] == "object"
    assert set(schema["properties"]) == fields
    assert set(schema["required"]) == fields


def test_auth_openapi_nested_types_and_nullability(auth_client):
    client, _ = auth_client
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    profile = schemas["UserProfileOut"]
    assert set(profile["required"]) == {
        "id",
        "github_id",
        "github_login",
        "email",
        "display_name",
        "avatar_url",
    }
    for field in ("github_login", "email", "display_name", "avatar_url"):
        assert profile["properties"][field]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    for field in ("github_username", "scope"):
        assert schemas["AuthMeOut"]["properties"][field]["anyOf"] == [
            {"type": "string"},
            {"type": "null"},
        ]
    assert schemas["ApiMeOut"]["properties"]["user"] == {
        "$ref": "#/components/schemas/UserProfileOut"
    }
    assert schemas["ApiMeOut"]["properties"]["memberships"]["items"] == {
        "$ref": "#/components/schemas/UserMembershipOut"
    }
    assert schemas["UserMembershipOut"]["properties"]["guild_name"]["anyOf"] == [
        {"type": "string"},
        {"type": "null"},
    ]
    for field in ("author", "committer"):
        assert schemas["TaskIdentityOut"]["properties"][field]["anyOf"] == [
            {"$ref": "#/components/schemas/GitIdentityOut"},
            {"type": "null"},
        ]
    assert set(schemas["GitIdentityOut"]["required"]) == {"name", "email"}
    assert schemas["LogoutOut"]["properties"]["status"]["const"] == "logged_out"
