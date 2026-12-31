"""Wire contracts for GitHub credentials, without database or GitHub calls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import github_credentials as credentials
import pytest
from auth_deps import require_worker_or_member
from database import get_db_dep
from fastapi import FastAPI
from fastapi.exceptions import ResponseValidationError
from routes import auth
from starlette.testclient import TestClient


@pytest.fixture
def token_client(monkeypatch):
    app = FastAPI()
    app.include_router(auth.router)
    db = Mock(exec=AsyncMock(), commit=AsyncMock())
    db.exec.return_value = Mock(one_or_none=Mock(return_value=SimpleNamespace(id=1)))
    app.dependency_overrides[get_db_dep] = lambda: db
    app.dependency_overrides[require_worker_or_member] = lambda: "worker:w-test"
    monkeypatch.setattr(auth, "list_installation_ids", AsyncMock(return_value=["123"]))
    monkeypatch.setattr(auth, "resolve_repo_installation", AsyncMock(return_value="123"))
    monkeypatch.setattr(credentials, "list_installation_ids", AsyncMock(return_value=["123"]))
    monkeypatch.setattr(credentials, "resolve_repo_installation", AsyncMock(return_value="123"))
    monkeypatch.setattr(credentials, "get_app_installation_token", Mock(return_value=None))
    with TestClient(app) as client:
        yield client, db


@pytest.mark.parametrize("source", ["task", "owner", "review-fallback"])
@pytest.mark.parametrize("username", ["octocat", None])
def test_oauth_token_preserves_null_username_and_omits_identity(token_client, source, username):
    client, db = token_client
    token = SimpleNamespace(access_token="oauth-token", github_username=username)
    results = [Mock(one_or_none=Mock(return_value=SimpleNamespace(id=1)))]
    params = {"guild_id": "guild"}
    if source != "owner":
        params["task_id"] = "task"
        results.append(
            Mock(
                one_or_none=Mock(
                    return_value=SimpleNamespace(
                        user_id="42",
                        phase="review" if source == "review-fallback" else "execute",
                        pr_repo=None,
                        issue_repo=None,
                    )
                )
            )
        )
    if source == "review-fallback":
        params.update(repo="owner/repo", operation="review")
    results.append(Mock(first=Mock(return_value=token)))
    db.exec.side_effect = results

    response = client.get("/auth/github/token", params=params)

    assert response.status_code == 200
    assert response.json() == {"access_token": "oauth-token", "username": username}


@pytest.mark.parametrize(
    ("slug", "identity"),
    [
        (None, None),
        ("app[bot]", None),
        ("app[bot]", ("app[bot]", "9+app@users.noreply.github.com")),
    ],
)
def test_app_token_preserves_optional_identity(token_client, monkeypatch, slug, identity):
    client, _ = token_client
    monkeypatch.delenv("GITHUB_APP_SLUG", raising=False)
    if slug:
        monkeypatch.setenv("GITHUB_APP_SLUG", slug)
    monkeypatch.setattr(credentials, "get_app_installation_token", Mock(return_value="app-token"))
    monkeypatch.setattr(auth, "get_app_bot_identity", Mock(return_value=identity))
    expected = {"access_token": "app-token", "username": slug or "github-app[bot]"}
    if identity:
        expected.update(git_author_name=identity[0], git_author_email=identity[1])

    response = client.get(
        "/auth/github/token",
        params={"guild_id": "guild", "repo": "owner/repo", "operation": "read"},
    )

    assert response.status_code == 200
    assert response.json() == expected


@pytest.mark.parametrize("expiry", ["2099-01-01T00:00:00Z", "2099-01-01T00:00:00+00:00"])
def test_publish_token_preserves_strings_and_no_store(token_client, monkeypatch, expiry):
    client, _ = token_client
    payload = {"access_token": "scoped-token", "username": "app[bot]", "expires_at": expiry}
    mint = Mock(return_value={**payload, "internal_only": "not-for-workers"})
    monkeypatch.setattr(auth, "get_app_publish_credentials", mint)

    response = client.get(
        "/auth/github/publish-token", params={"guild_id": "guild", "repo": "owner/repo"}
    )

    assert response.status_code == 200
    assert response.json() == payload
    assert response.headers["cache-control"] == "no-store"
    mint.assert_called_once_with("owner/repo", "123")


@pytest.mark.parametrize("missing", ["access_token", "username", "expires_at"])
def test_publish_token_requires_all_helper_fields(token_client, monkeypatch, missing):
    client, _ = token_client
    payload = {
        "access_token": "scoped-token",
        "username": "app[bot]",
        "expires_at": "2099-01-01T00:00:00Z",
    }
    del payload[missing]
    monkeypatch.setattr(auth, "get_app_publish_credentials", Mock(return_value=payload))

    with pytest.raises(ResponseValidationError) as exc:
        client.get("/auth/github/publish-token", params={"guild_id": "guild", "repo": "owner/repo"})
    assert exc.value.errors()[0]["loc"] == ("response", missing)


@pytest.mark.parametrize("path", ["/auth/github/token", "/auth/github/publish-token"])
def test_missing_guild_keeps_404(token_client, path):
    client, db = token_client
    db.exec.return_value = Mock(one_or_none=Mock(return_value=None))

    response = client.get(path, params={"guild_id": "missing", "repo": "owner/repo"})

    assert response.status_code == 404
    assert response.json() == {
        "detail": "Guild not found"
        if path.endswith("publish-token")
        else "No GitHub account linked to this guild"
    }


@pytest.mark.parametrize(
    ("path", "model", "required", "optional"),
    [
        (
            "/auth/github/token",
            "GithubTokenOut",
            {"access_token", "username"},
            {"git_author_name", "git_author_email"},
        ),
        (
            "/auth/github/publish-token",
            "GithubPublishTokenOut",
            {"access_token", "username", "expires_at"},
            set(),
        ),
    ],
)
def test_token_openapi_response_contracts(token_client, path, model, required, optional):
    client, _ = token_client
    document = client.get("/openapi.json").json()
    response = document["paths"][path]["get"]["responses"]["200"]
    assert response["content"]["application/json"]["schema"] == {
        "$ref": f"#/components/schemas/{model}"
    }
    schema = document["components"]["schemas"][model]
    assert schema["type"] == "object"
    assert set(schema["properties"]) == required | optional
    assert set(schema["required"]) == required
    assert schema["properties"]["access_token"]["type"] == "string"
    if optional:
        for field in {"username"} | optional:
            assert schema["properties"][field]["anyOf"] == [
                {"type": "string"},
                {"type": "null"},
            ]
    else:
        assert schema["properties"]["username"]["type"] == "string"
        assert schema["properties"]["expires_at"]["type"] == "string"
        assert "format" not in schema["properties"]["expires_at"]
