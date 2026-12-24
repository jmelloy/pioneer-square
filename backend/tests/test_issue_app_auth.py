"""Issue reads prefer guild-authorized App access without changing write identity."""

from datetime import UTC, datetime
from unittest.mock import ANY, AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from helpers import _sync_session, make_auth_token
from installation_helpers import set_bindings
from models import Guild
from sqlalchemy import select
from test_github_catalog import mock_github, setup


@pytest.fixture
def issue_access(client, monkeypatch):
    http, headers = setup(client, "issue-app", ["42", "99"])
    resolver = AsyncMock(return_value="99")
    mint = Mock(return_value="app-token")
    monkeypatch.setattr("routes.issues.resolve_repo_installation", resolver)
    monkeypatch.setattr("routes.issues.get_app_installation_token", mint)

    def github(request):
        return httpx.Response(
            200, json=[] if request.url.path.endswith("/comments") else {"number": 1}
        )

    handler = Mock(side_effect=github)
    mock_github(monkeypatch, handler)
    return http, headers, resolver, mint, handler


def credentials(handler):
    return [call.args[0].headers["authorization"] for call in handler.call_args_list]


def test_issue_read_prefers_bound_app_without_user_oauth(issue_access, monkeypatch):
    http, headers, resolver, mint, handler = issue_access
    user_token = AsyncMock(side_effect=HTTPException(401, "Reconnect GitHub"))
    monkeypatch.setattr("routes.issues._get_github_token", user_token)
    response = http.get("/api/issues/team/primary/1?guild_id=issue-app", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"issue": {"number": 1}, "comments": []}
    resolver.assert_awaited_once_with(ANY, "team/primary", ["42", "99"])
    mint.assert_called_once_with("99")
    user_token.assert_not_awaited()
    assert credentials(handler) == ["Bearer app-token", "Bearer app-token"]


@pytest.mark.parametrize(
    "failure", [None, ValueError("not installed"), httpx.ConnectError("offline")]
)
def test_issue_read_falls_back_when_app_token_unavailable(issue_access, failure):
    http, headers, _, mint, handler = issue_access
    mint.return_value = None
    mint.side_effect = failure
    response = http.get("/api/issues/team/primary/1?guild_id=issue-app", headers=headers)
    assert response.status_code == 200
    assert credentials(handler) == ["Bearer gh_tok_fake", "Bearer gh_tok_fake"]


@pytest.mark.parametrize("status", [401, 403, 404])
@pytest.mark.parametrize("failed_path", ["/issues/1", "/issues/1/comments"])
def test_issue_read_retries_user_after_app_access_denied(issue_access, status, failed_path):
    http, headers, _, _, handler = issue_access

    def github(request):
        if request.headers["authorization"] == "Bearer app-token" and request.url.path.endswith(
            failed_path
        ):
            return httpx.Response(status)
        return httpx.Response(
            200, json=[] if request.url.path.endswith("/comments") else {"number": 1}
        )

    handler.side_effect = github
    response = http.get("/api/issues/team/primary/1?guild_id=issue-app", headers=headers)
    assert response.status_code == 200
    assert credentials(handler) == ["Bearer app-token"] * (
        2 if failed_path.endswith("/comments") else 1
    ) + ["Bearer gh_tok_fake", "Bearer gh_tok_fake"]


@pytest.mark.parametrize(
    "query,repo", [("", "team/primary"), ("?guild_id=issue-app", "private/other")]
)
def test_issue_read_never_uses_app_without_guild_repo_access(issue_access, query, repo):
    http, headers, resolver, mint, handler = issue_access
    response = http.get(f"/api/issues/{repo}/1{query}", headers=headers)
    assert response.status_code == 200
    resolver.assert_not_awaited()
    mint.assert_not_called()
    assert credentials(handler) == ["Bearer gh_tok_fake", "Bearer gh_tok_fake"]


def test_issue_read_uses_active_guild_when_slug_was_reused(client, issue_access):
    http, headers, resolver, mint, handler = issue_access
    now = datetime.now(UTC)
    with _sync_session(client[1]) as db:
        deleted_guild = Guild(
            slug="issue-app",
            created_at=now,
            deleted_at=now,
            primary_repo="team/primary",
        )
        db.add(deleted_guild)
        db.flush()
        set_bindings(db, deleted_guild, ["123"])
        db.commit()
    response = http.get("/api/issues/team/primary/1?guild_id=issue-app", headers=headers)
    assert response.status_code == 200
    resolver.assert_awaited_once_with(ANY, "team/primary", ["42", "99"])
    mint.assert_called_once_with("99")
    assert credentials(handler) == ["Bearer app-token", "Bearer app-token"]


def test_issue_read_without_bound_installation_uses_user(client, issue_access):
    http, headers, resolver, mint, handler = issue_access
    with _sync_session(client[1]) as db:
        guild = db.scalar(
            select(Guild).where(Guild.slug == "issue-app", Guild.deleted_at.is_(None))
        )
        set_bindings(db, guild, [])
        db.commit()
    response = http.get("/api/issues/team/primary/1?guild_id=issue-app", headers=headers)
    assert response.status_code == 200
    resolver.assert_not_awaited()
    mint.assert_not_called()
    assert credentials(handler) == ["Bearer gh_tok_fake", "Bearer gh_tok_fake"]


def test_issue_read_falls_back_when_repo_installation_lookup_fails(issue_access):
    http, headers, resolver, mint, handler = issue_access
    resolver.side_effect = ValueError("Repository installation is not bound to this guild")
    response = http.get("/api/issues/team/primary/1?guild_id=issue-app", headers=headers)
    assert response.status_code == 200
    mint.assert_not_called()
    assert credentials(handler) == ["Bearer gh_tok_fake", "Bearer gh_tok_fake"]


def test_issue_read_preserves_user_sso_failure_after_app_denial(issue_access):
    http, headers, _, _, handler = issue_access
    handler.side_effect = lambda request: httpx.Response(
        403,
        headers={"X-GitHub-SSO": "required; url=https://github.com/orgs/team/sso"},
    )
    response = http.get("/api/issues/team/primary/1?guild_id=issue-app", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "github_sso_required"
    assert credentials(handler) == ["Bearer app-token", "Bearer gh_tok_fake"]


def test_issue_read_requires_guild_membership_before_using_app(client, issue_access):
    http, _, resolver, mint, handler = issue_access
    token = make_auth_token(client[1], user_id="issue-outsider", username="outsider")
    response = http.get(
        "/api/issues/team/primary/1?guild_id=issue-app",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403
    resolver.assert_not_awaited()
    mint.assert_not_called()
    handler.assert_not_called()


def test_issue_read_does_not_retry_upstream_server_errors(issue_access):
    http, headers, _, _, handler = issue_access
    handler.side_effect = lambda request: httpx.Response(500, text="unavailable")
    response = http.get("/api/issues/team/primary/1?guild_id=issue-app", headers=headers)
    assert response.status_code == 500
    assert credentials(handler) == ["Bearer app-token"]


@pytest.mark.parametrize(
    "method,suffix,payload",
    [("POST", "/comments", {"body": "hello"}), ("PATCH", "", {"title": "updated"})],
)
def test_issue_writes_keep_user_identity(issue_access, method, suffix, payload):
    http, headers, resolver, mint, handler = issue_access
    response = http.request(
        method,
        f"/api/issues/team/primary/1{suffix}?guild_id=issue-app",
        headers=headers,
        json=payload,
    )
    assert response.status_code == 200
    resolver.assert_not_awaited()
    mint.assert_not_called()
    assert credentials(handler) == ["Bearer gh_tok_fake"]
