"""App transport authentication, inventory and tenant isolation."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import database
import github_installations
import pytest
from helpers import _sync_session, insert_guild
from installation_helpers import set_bindings
from models import GithubAppInstallation, GithubEvent, GithubInstallationRepository, Guild
from sqlalchemy import select
from test_github_webhooks import _signed_headers


def post(client, payload, event="issues", delivery="app-delivery", secret="app-secret"):
    body = json.dumps(payload).encode()
    return client.post(
        "/webhooks/github-app",
        content=body,
        headers=_signed_headers(secret, body, event=event, delivery=delivery),
    )


def bind(db_url, slug, installation="42", repo="org/repo"):
    insert_guild(db_url, slug)
    with _sync_session(db_url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == slug, Guild.deleted_at.is_(None)))
        guild.primary_repo = repo
        set_bindings(db, guild, [installation])
        inventory = db.get(GithubAppInstallation, installation)
        inventory.active = True
        inventory.repositories_synced_at = datetime.now(UTC)
        db.add(inventory)
        db.merge(
            GithubInstallationRepository(
                installation_id=installation, full_name=repo.casefold(), payload={"full_name": repo}
            )
        )
        db.commit()


def test_installation_token_invalidation_is_scoped(monkeypatch):
    import github_app_auth as auth

    monkeypatch.setattr(auth, "_token_cache", {"42": {"token": "old"}, "99": {"token": "other"}})
    monkeypatch.setattr(
        auth, "_publish_token_cache", {("42", "org/repo"): {}, ("99", "other/repo"): {}}
    )
    auth.invalidate_installation_tokens("42")
    assert set(auth._token_cache) == {"99"}
    assert set(auth._publish_token_cache) == {("99", "other/repo")}


def test_app_authentication(client, monkeypatch):
    http, _ = client
    assert post(http, {}).status_code == 503
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    assert post(http, {}, secret="wrong").status_code == 401
    assert post(http, {}, event="ping").status_code == 204
    assert post(http, []).status_code == 400
    assert post(http, {}).status_code == 400


@pytest.mark.parametrize(
    "event",
    [
        "pull_request",
        "pull_request_review",
        "pull_request_review_comment",
        "issue_comment",
        "check_run",
        "status",
        "issues",
        "check_suite",
    ],
)
def test_all_app_events_route_only_authorized_guilds(client, monkeypatch, event):
    http, url = client
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    bind(url, "allowed")
    bind(url, "other-install", "99")
    bind(url, "other-repo", repo="org/private")
    process = AsyncMock()
    monkeypatch.setattr("routes.github_app.process_github_delivery", process)
    assert (
        post(
            http, {"installation": {"id": 42}, "repository": {"full_name": "org/repo"}}, event
        ).status_code
        == 202
    )
    delivered = [call.args[1] for call in process.await_args_list]
    assert delivered.count("allowed") == 1
    assert "other-install" not in delivered
    assert "other-repo" not in delivered
    assert all(call.args[4] == event for call in process.await_args_list)


def test_app_delivery_deduplicates_per_guild(client, monkeypatch):
    http, url = client
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    bind(url, "first", "4242")
    bind(url, "second", "4242")
    payload = {
        "installation": {"id": 4242},
        "repository": {"full_name": "org/repo"},
        "action": "edited",
        "issue": {"number": 7, "title": "Title", "state": "open"},
    }
    assert post(http, payload).status_code == 202
    assert post(http, payload).status_code == 202
    with _sync_session(url) as db:
        rows = (
            db.execute(select(GithubEvent).where(GithubEvent.delivery_id == "app-delivery"))
            .scalars()
            .all()
        )
        assert len(rows) == 2
        assert len({row.guild_id for row in rows}) == 2


async def test_suspension_rejects_populated_fresh_repository_cache(client, monkeypatch):
    http, url = client
    installation_id = "424243"
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    bind(url, "suspend-populated", installation_id)
    with _sync_session(url) as db:
        assert db.get(GithubAppInstallation, installation_id).repositories_synced_at is not None
        assert db.get(GithubInstallationRepository, (installation_id, "org/repo")) is not None
    installation = {
        "id": int(installation_id),
        "account": {"login": "org"},
        "repository_selection": "selected",
    }
    assert (
        post(
            http,
            {"installation": installation, "action": "suspend"},
            event="installation",
            delivery="suspend-populated-cache",
        ).status_code
        == 202
    )
    with _sync_session(url) as db:
        inventory = db.get(GithubAppInstallation, installation_id)
        assert not inventory.active
        assert inventory.repositories_synced_at is None
        assert db.get(GithubInstallationRepository, (installation_id, "org/repo")) is not None
    mint = Mock(side_effect=AssertionError("Suspended cache must not fetch credentials"))
    monkeypatch.setattr(github_installations, "get_app_installation_token", mint)
    async with database.AsyncSessionLocal() as db:
        with pytest.raises(ValueError, match="suspended"):
            await github_installations.list_installation_repositories(db, installation_id)
    mint.assert_not_called()
    process = AsyncMock()
    monkeypatch.setattr("routes.github_app.process_github_delivery", process)
    assert (
        post(
            http,
            {"installation": installation, "repository": {"full_name": "org/repo"}},
            delivery="suspended-repo-event",
        ).status_code
        == 202
    )
    process.assert_not_awaited()


def test_installation_inventory_and_suspension(client, monkeypatch):
    http, url = client
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    bind(url, "allowed")
    installation = {
        "id": 42,
        "account": {"login": "org"},
        "repository_selection": "selected",
        "permissions": {"contents": "read", "pull_requests": "write"},
    }
    assert (
        post(
            http,
            {
                "installation": installation,
                "action": "created",
                "repositories": [{"full_name": "org/repo"}],
            },
            "installation",
        ).status_code
        == 202
    )
    assert (
        post(
            http,
            {
                "installation": installation,
                "action": "removed",
                "repositories_removed": [{"full_name": "org/repo"}],
            },
            "installation_repositories",
            delivery="remove-repo",
        ).status_code
        == 202
    )
    with _sync_session(url) as db:
        inventory = db.get(GithubAppInstallation, "42")
        assert inventory.permissions == {"contents": "read", "pull_requests": "write"}
        assert inventory.repositories_synced_at is None
        assert db.get(GithubInstallationRepository, ("42", "org/repo")) is None
    # A delayed redelivery of creation must not restore a removed repository.
    assert (
        post(
            http,
            {
                "installation": installation,
                "action": "created",
                "repositories": [{"full_name": "org/repo"}],
            },
            "installation",
        ).status_code
        == 202
    )
    with _sync_session(url) as db:
        assert db.get(GithubInstallationRepository, ("42", "org/repo")) is None
    assert (
        post(
            http,
            {"installation": installation, "action": "suspend"},
            "installation",
            delivery="suspend",
        ).status_code
        == 202
    )
    process = AsyncMock()
    monkeypatch.setattr("routes.github_app.process_github_delivery", process)
    assert (
        post(
            http, {"installation": installation, "repository": {"full_name": "org/repo"}}
        ).status_code
        == 202
    )
    process.assert_not_awaited()
