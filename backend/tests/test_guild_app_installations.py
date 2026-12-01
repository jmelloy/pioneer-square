"""Multiple installation bindings preserve tenant and repository boundaries."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from github_app_auth import get_repo_installation_id
from helpers import _sync_session, insert_member, insert_task, make_auth_token
from models import Guild, Task
from sqlalchemy import select, update
from test_github_app_webhooks import bind, post


def test_owner_replaces_deduplicates_and_clears_bindings(client):
    http, url = client
    bind(url, "multi-settings", repo="org/settings")
    headers = {"Authorization": f"Bearer {make_auth_token(url)}"}
    endpoint = "/guilds/multi-settings/github-app-installations"
    response = http.put(endpoint, headers=headers, json={"installation_ids": ["42", "99", "42"]})
    assert response.status_code == 200
    assert response.json()["github_app_installation_ids"] == ["42", "99"]
    assert response.json()["github_app_installation_id"] == "42"
    for invalid in (["abc"], [""], ["42", " 99"], ["1"] * 101):
        assert (
            http.put(endpoint, headers=headers, json={"installation_ids": invalid}).status_code
            == 422
        )
    with _sync_session(url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "multi-settings"))
        assert guild.app_installation_ids == ["42", "99"]
    assert http.put(endpoint, headers=headers, json={"installation_ids": []}).status_code == 200
    with _sync_session(url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "multi-settings"))
        assert guild.app_installation_ids == []
        assert guild.github_app_installation_id is None


def test_only_owner_can_replace_installations(client):
    http, url = client
    bind(url, "multi-permissions", repo="org/permissions")
    token = make_auth_token(url, user_id="multi-member")
    insert_member(url, "multi-permissions", "multi-member")
    response = http.put(
        "/guilds/multi-permissions/github-app-installations",
        headers={"Authorization": f"Bearer {token}"},
        json={"installation_ids": ["99"]},
    )
    assert response.status_code == 403


def test_legacy_installation_endpoint_replaces_all_bindings(client):
    http, url = client
    bind(url, "multi-legacy", repo="org/legacy")
    headers = {"Authorization": f"Bearer {make_auth_token(url)}"}
    http.put(
        "/guilds/multi-legacy/github-app-installations",
        headers=headers,
        json={"installation_ids": ["42", "99"]},
    )
    assert (
        http.put(
            "/guilds/multi-legacy/github-app-installation",
            headers=headers,
            json={"installation_id": "7"},
        ).status_code
        == 200
    )
    with _sync_session(url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "multi-legacy"))
        assert guild.app_installation_ids == ["7"]


@pytest.mark.parametrize("installation,expected", [(42, 1), (99, 1), (123, 0)])
def test_events_accept_each_bound_installation_only(client, monkeypatch, installation, expected):
    http, url = client
    slug = f"multi-routing-{installation}"
    repo = f"org/repo-{installation}"
    bind(url, slug, repo=repo)
    with _sync_session(url) as db:
        db.execute(
            update(Guild).where(Guild.slug == slug).values(github_app_installation_ids=["42", "99"])
        )
        db.commit()
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    process = AsyncMock()
    monkeypatch.setattr("routes.github_app.process_github_delivery", process)
    assert (
        post(
            http, {"installation": {"id": installation}, "repository": {"full_name": repo}}
        ).status_code
        == 202
    )
    assert process.await_count == expected


@pytest.mark.parametrize(
    "age,explicit,expected", [(None, False, 1), (6, False, 1), (8, False, 0), (8, True, 1)]
)
def test_task_repo_routing_expires_only_finished_implicit_watches(
    client, monkeypatch, age, explicit, expected
):
    http, url = client
    slug = f"watch-age-{age}-{explicit}"
    repo = f"org/{slug}"
    bind(url, slug, repo="org/not-this-repo")
    task_id = f"t-{slug}"
    insert_task(url, slug, task_id, issue_repo=repo, state="done" if age else "working")
    with _sync_session(url) as db:
        if age is not None:
            db.execute(
                update(Task)
                .where(Task.id == task_id)
                .values(finished_at=datetime.now(UTC) - timedelta(days=age))
            )
        if explicit:
            db.execute(update(Guild).where(Guild.slug == slug).values(browse_repos=[repo]))
        db.commit()
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    process = AsyncMock()
    monkeypatch.setattr("routes.github_app.process_github_delivery", process)
    assert (
        post(http, {"installation": {"id": 42}, "repository": {"full_name": repo}}).status_code
        == 202
    )
    assert process.await_count == expected


def test_repository_resolution_never_uses_an_unbound_installation(monkeypatch):
    monkeypatch.setattr("github_app_auth._app_key_credentials", lambda: ("app", "key"))
    monkeypatch.setattr("github_app_auth.generate_jwt", lambda *_: "jwt")
    response = httpx.Response(
        200, json={"id": 99}, request=httpx.Request("GET", "https://api.github.com")
    )
    lookup = Mock(return_value=response)
    monkeypatch.setattr("github_app_auth.httpx.get", lookup)
    with pytest.raises(ValueError, match="No GitHub App installation"):
        get_repo_installation_id("org/repo", [])
    assert get_repo_installation_id("org/repo", ["42"]) == "42"
    lookup.assert_not_called()
    assert get_repo_installation_id("org/repo", ["42", "99"]) == "99"
    with pytest.raises(ValueError, match="not bound"):
        get_repo_installation_id("org/repo", ["42", "123"])
