"""Publication credentials are App-only, guild-authorized, and repository-scoped."""

from datetime import UTC, datetime
from unittest.mock import ANY, AsyncMock, Mock

import httpx
import pytest
from helpers import _sync_session, insert_guild, make_auth_token
from installation_helpers import set_bindings
from models import Guild, Task, User
from routes import auth
from sqlmodel import select


@pytest.fixture
def publication(client, monkeypatch):
    test_client, db_url = client
    slug = "g-publish"
    insert_guild(db_url, slug)
    worker = test_client.post(
        f"/guilds/{slug}/workers",
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
        json={"repos": ["owner/repo"]},
    ).json()
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == slug))
        set_bindings(db, guild, ["123"])
        db.merge(
            Task(
                id="t-publish",
                guild_id=guild.id,
                worker_id=worker["id"],
                description="publish",
                state="working",
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
    mint = Mock(
        return_value={
            "access_token": "scoped-app-token",
            "username": "app[bot]",
            "expires_at": "2099-01-01T00:00:00Z",
        }
    )
    monkeypatch.setattr(auth, "get_app_publish_credentials", mint)
    monkeypatch.setattr(auth, "resolve_repo_installation", AsyncMock(return_value="123"))
    return test_client, db_url, worker, mint


def request(publication, **params):
    client, _, worker, _ = publication
    return client.get(
        "/auth/github/publish-token",
        params={"guild_id": "g-publish", "task_id": "t-publish", "repo": "owner/repo", **params},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )


def test_publication_credentials_are_scoped_and_not_cacheable(publication):
    response = request(publication)
    assert response.status_code == 200, response.text
    assert response.json()["access_token"] == "scoped-app-token"
    assert response.headers["cache-control"] == "no-store"
    publication[3].assert_called_once_with("owner/repo", "123")


@pytest.mark.parametrize("repo", ["../repo", "owner/..", "owner/.", "owner/repo/extra"])
def test_publication_rejects_invalid_repository(publication, repo):
    assert request(publication, repo=repo).status_code == 422
    publication[3].assert_not_called()


def test_publication_accepts_other_guild_worker(publication):
    client, db_url, _, mint = publication
    worker = client.post(
        "/guilds/g-publish/workers",
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
        json={"repos": ["owner/repo"]},
    ).json()
    response = client.get(
        "/auth/github/publish-token",
        params={"guild_id": "g-publish", "task_id": "t-publish", "repo": "owner/repo"},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )
    assert response.status_code == 200, response.text
    mint.assert_called_once_with("owner/repo", "123")


@pytest.mark.parametrize(
    "field,value", [("state", "done"), ("phase", "review"), ("finished_at", datetime.now(UTC))]
)
def test_publication_does_not_depend_on_task_lifecycle(publication, field, value):
    _, db_url, _, mint = publication
    with _sync_session(db_url) as db:
        task = db.get(Task, "t-publish")
        setattr(task, field, value)
        db.add(task)
        db.commit()
    assert request(publication).status_code == 200
    mint.assert_called_once_with("owner/repo", "123")


def test_publication_accepts_guild_member_credentials(publication):
    client, db_url, _, mint = publication
    token = make_auth_token(db_url)
    response = client.get(
        "/auth/github/publish-token",
        params={"guild_id": "g-publish", "task_id": "t-publish", "repo": "owner/repo"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    mint.assert_called_once_with("owner/repo", "123")


def test_publication_rejects_outsider_credentials(publication):
    client, db_url, _, mint = publication
    token = make_auth_token(db_url, user_id="outsider", username="outsider")
    response = client.get(
        "/auth/github/publish-token",
        params={"guild_id": "g-publish", "repo": "owner/repo"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403
    mint.assert_not_called()


def test_publication_requires_auth(publication):
    response = publication[0].get(
        "/auth/github/publish-token",
        params={"guild_id": "g-publish", "task_id": "t-publish", "repo": "owner/repo"},
    )
    assert response.status_code == 401
    publication[3].assert_not_called()


def test_publication_ignores_legacy_task_parameter(publication):
    assert request(publication, task_id="missing").status_code == 200
    publication[3].assert_called_once_with("owner/repo", "123")


def test_publication_rejects_cross_guild_worker(publication):
    client, db_url, _, mint = publication
    insert_guild(db_url, "g-publish-other")
    worker = client.post(
        "/guilds/g-publish-other/workers",
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
        json={"repos": ["owner/repo"]},
    ).json()
    response = client.get(
        "/auth/github/publish-token",
        params={"guild_id": "g-publish", "repo": "owner/repo"},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )
    assert response.status_code == 401
    mint.assert_not_called()


def test_publication_needs_no_task_or_worker_repo_binding(publication):
    client, _, worker, mint = publication
    response = client.get(
        "/auth/github/publish-token",
        params={"guild_id": "g-publish", "repo": "other/repo"},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )
    assert response.status_code == 200, response.text
    mint.assert_called_once_with("other/repo", "123")


def test_publication_requires_explicit_guild_installation(publication):
    _, db_url, _, mint = publication
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-publish"))
        set_bindings(db, guild, [])
        db.commit()
    assert request(publication).status_code == 503
    mint.assert_not_called()


def test_publication_selects_bound_repository_installation(publication, monkeypatch):
    _, db_url, _, mint = publication
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "g-publish"))
        set_bindings(db, guild, ["123", "456"])
        db.commit()
    resolver = AsyncMock(return_value="456")
    monkeypatch.setattr(auth, "resolve_repo_installation", resolver)
    assert request(publication).status_code == 200
    resolver.assert_awaited_once_with(ANY, "owner/repo", ["123", "456"])
    mint.assert_called_once_with("owner/repo", "456")


@pytest.mark.parametrize("stage", ["lookup", "mint"])
def test_publication_never_falls_back_to_personal_token(publication, monkeypatch, stage):
    if stage == "lookup":
        monkeypatch.setattr(
            auth,
            "resolve_repo_installation",
            AsyncMock(side_effect=ValueError("App is not configured")),
        )
    else:
        publication[3].side_effect = ValueError("App is not configured")
    response = request(publication)
    assert response.status_code == 503
    assert response.json()["detail"] == "App is not configured"


@pytest.mark.parametrize("status", [401, 403, 404, 500])
@pytest.mark.parametrize("stage", ["lookup", "mint"])
@pytest.mark.parametrize("trace_id", [None, "trace-123"])
def test_publication_identifies_upstream_github_errors(
    publication, status, stage, trace_id, monkeypatch, caplog
):
    path = (
        "/installation/repositories"
        if stage == "lookup"
        else "/app/installations/123/access_tokens"
    )
    method = "GET" if stage == "lookup" else "POST"
    response = httpx.Response(
        status,
        request=httpx.Request(
            method,
            f"https://api.github.com{path}?token=secret",
            headers={"Authorization": "secret"},
        ),
        headers={"X-GitHub-Request-Id": "github-request-123"},
        text="secret response body",
    )
    error = httpx.HTTPStatusError(
        "secret must not leak", request=response.request, response=response
    )
    if stage == "lookup":
        monkeypatch.setattr(auth, "resolve_repo_installation", AsyncMock(side_effect=error))
    else:
        publication[3].side_effect = error
    sentry_log = Mock()
    monkeypatch.setattr("sentry_sdk.logger.warning", sentry_log)
    monkeypatch.setattr(
        "sentry_sdk.get_current_span", lambda: Mock(trace_id=trace_id) if trace_id else None
    )
    result = request(publication)
    assert result.status_code == 502
    assert result.json()["detail"] == f"GitHub rejected the App credential request (HTTP {status})"
    assert "secret" not in result.text
    sentry_log.assert_called_once()
    context = sentry_log.call_args.kwargs["attributes"]
    assert context == {
        "guild": "g-publish",
        "repo": "owner/repo",
        "installation_id": "unresolved" if stage == "lookup" else "123",
        "bound_installation_ids": "123",
        "github_method": method,
        "github_path": path,
        "github_status": status,
        "github_request_id": "github-request-123",
        "trace_id": trace_id or "none",
    }
    assert "GitHub App credential request failed" in caplog.text
    assert (trace_id or "none") in caplog.text
    assert "secret" not in caplog.text
    assert "secret" not in str(sentry_log.call_args)


def test_publication_identifies_github_connection_failure(publication):
    publication[3].side_effect = httpx.ConnectError("secret must not leak")
    result = request(publication)
    assert result.status_code == 503
    assert "Cannot reach GitHub" in result.json()["detail"]
    assert "secret" not in result.text


def test_task_identity_returns_author_and_committer(publication, monkeypatch):
    client, db_url, worker, _ = publication
    monkeypatch.setattr(auth, "get_app_bot_identity", lambda: ("app[bot]", "9+app@x"))
    with _sync_session(db_url) as db:
        db.add(
            User(
                id="42",
                github_id="42",
                github_login="ada",
                display_name="Ada L",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        task = db.get(Task, "t-publish")
        task.user_id = "42"
        db.add(task)
        db.commit()
    r = client.get(
        "/auth/github/task-identity",
        params={"guild_id": "g-publish", "task_id": "t-publish"},
        headers={"Authorization": f"Bearer {worker['auth_token']}"},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {
        "author": {"name": "Ada L", "email": "42+ada@users.noreply.github.com"},
        "committer": {"name": "app[bot]", "email": "9+app@x"},
    }
