"""App transport authentication, inventory and tenant isolation."""

import json
from unittest.mock import AsyncMock

import pytest
from helpers import _sync_session, insert_guild
from models import GithubAppInstallation, GithubEvent, Guild
from sqlalchemy import select, update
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
        db.execute(
            update(Guild)
            .where(Guild.slug == slug)
            .values(github_app_installation_id=installation, primary_repo=repo)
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
    assert process.await_count == 1
    assert process.call_args.args[1] == "allowed"
    assert process.call_args.args[4] == event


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


def test_installation_inventory_and_suspension(client, monkeypatch):
    http, url = client
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    bind(url, "allowed")
    installation = {"id": 42, "account": {"login": "org"}, "repository_selection": "selected"}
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
        assert db.get(GithubAppInstallation, "42").repositories == []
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
        assert db.get(GithubAppInstallation, "42").repositories == []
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
