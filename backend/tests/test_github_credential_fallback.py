"""Only missing configuration permits a pre-operation credential transition."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import github_app_auth as app_auth
import github_credentials as policy
import httpx
import pytest
from github_app_auth import GithubAppNotConfigured
from github_credentials import GithubCredentialError, GithubOperation


@pytest.fixture
def lookup(monkeypatch):
    db = AsyncMock()
    db.exec.return_value.first = Mock(
        return_value=SimpleNamespace(access_token="human-token", github_username="human")
    )
    monkeypatch.setattr(policy, "list_installation_ids", AsyncMock(return_value=["123"]))
    monkeypatch.setattr(policy, "resolve_repo_installation", AsyncMock(return_value="123"))
    monkeypatch.setattr(policy, "get_app_installation_token", Mock(return_value="app-token"))
    return db


@pytest.mark.parametrize("operation", list(GithubOperation))
@pytest.mark.parametrize("missing", ["binding", "app", "cache_refresh"])
async def test_only_missing_configuration_allows_legacy_human_transition(
    lookup, monkeypatch, operation, missing
):
    if missing == "binding":
        policy.list_installation_ids.return_value = []
    elif missing == "app":
        policy.get_app_installation_token.return_value = None
    else:
        policy.resolve_repo_installation.side_effect = GithubAppNotConfigured("Not configured")
    result = await policy.resolve_github_credential(lookup, 1, "owner/repo", operation, "actor")
    if operation == GithubOperation.DISMISS_REVIEW:
        assert result is None
        lookup.exec.assert_not_awaited()
    else:
        assert result.access_token == "human-token"
        assert not result.is_app


def lookup_failure(kind):
    request = httpx.Request("POST", "https://api.github.com/app/installations/123/access_tokens")
    if isinstance(kind, int):
        response = httpx.Response(kind, request=request, json={"message": "original denial"})
        return httpx.HTTPStatusError("original denial", request=request, response=response)
    if kind == "network":
        return httpx.ConnectError("GitHub unavailable", request=request)
    return RuntimeError("App unavailable")


@pytest.mark.parametrize(
    "operation",
    [
        GithubOperation.READ,
        GithubOperation.REVIEW,
        GithubOperation.AUTOMATION_WRITE,
        GithubOperation.DISMISS_REVIEW,
    ],
)
@pytest.mark.parametrize("kind", [401, 403, 404, 429, "network", "unavailable"])
@pytest.mark.parametrize("stage", ["grant", "mint"])
async def test_lookup_failure_preserved_without_human_fallback(lookup, operation, kind, stage):
    failure = lookup_failure(kind)
    target = (
        policy.resolve_repo_installation if stage == "grant" else policy.get_app_installation_token
    )
    target.side_effect = failure
    with pytest.raises(type(failure)) as caught:
        await policy.resolve_github_credential(lookup, 1, "owner/repo", operation, "actor")
    assert caught.value is failure
    lookup.exec.assert_not_awaited()
    lookup.rollback.assert_awaited_once()


async def test_repository_grant_denial_preserves_reason_without_human_fallback(lookup):
    policy.resolve_repo_installation.side_effect = ValueError(
        "Repository installation is not bound"
    )
    with pytest.raises(GithubCredentialError) as caught:
        await policy.resolve_github_credential(
            lookup, 1, "owner/repo", GithubOperation.READ, "actor"
        )
    assert caught.value.reason == "repository_grant_denied"
    assert str(caught.value) == "Repository installation is not bound"
    assert caught.value.status_code == 403
    lookup.exec.assert_not_awaited()


@pytest.mark.parametrize("operation", list(GithubOperation))
async def test_missing_acting_user_token_never_selects_owner(lookup, operation):
    policy.list_installation_ids.return_value = []
    lookup.exec.return_value.first.return_value = None
    if operation == GithubOperation.DISMISS_REVIEW:
        assert (
            await policy.resolve_github_credential(lookup, 1, "owner/repo", operation, "actor")
            is None
        )
        lookup.exec.assert_not_awaited()
    else:
        with pytest.raises(GithubCredentialError) as caught:
            await policy.resolve_github_credential(lookup, 1, "owner/repo", operation, "actor")
        assert caught.value.reason == "acting_user_token_missing"
        assert caught.value.status_code == 401
        assert lookup.exec.await_count == 1


@pytest.mark.parametrize("minutes_to_expiry", [-1, 2])
@pytest.mark.parametrize("kind", [401, 403, 404, 429, "network"])
async def test_expired_app_token_refresh_failure_never_selects_human(
    lookup, monkeypatch, minutes_to_expiry, kind
):
    failure = lookup_failure(kind)
    monkeypatch.setattr(policy, "get_app_installation_token", app_auth.get_app_installation_token)
    monkeypatch.setattr(app_auth, "_app_key_credentials", lambda: ("app-id", "key"))
    monkeypatch.setattr(
        app_auth,
        "_token_cache",
        {
            "123": {
                "token": "expired-token",
                "expires_at": datetime.now(UTC) + timedelta(minutes=minutes_to_expiry),
            }
        },
    )
    refresh = Mock(side_effect=failure)
    monkeypatch.setattr(app_auth, "_request_installation_token", refresh)
    with pytest.raises(type(failure)) as caught:
        await policy.resolve_github_credential(
            lookup, 1, "owner/repo", GithubOperation.READ, "actor"
        )
    assert caught.value is failure
    refresh.assert_called_once()
    lookup.exec.assert_not_awaited()


@pytest.mark.parametrize("operation", [GithubOperation.WRITE, GithubOperation.CLAIM])
async def test_human_write_does_not_try_app_on_missing_actor_token(lookup, operation):
    lookup.exec.return_value.first.return_value = None
    with pytest.raises(GithubCredentialError):
        await policy.resolve_github_credential(lookup, 1, "owner/repo", operation, "actor")
    policy.resolve_repo_installation.assert_not_awaited()
    policy.get_app_installation_token.assert_not_called()
