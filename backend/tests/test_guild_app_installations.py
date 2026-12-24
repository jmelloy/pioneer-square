"""Multiple installation bindings preserve tenant and repository boundaries."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from helpers import _sync_session, insert_member, insert_task, make_auth_token
from installation_helpers import set_bindings
from models import Guild, GuildGithubAppInstallation, Task
from sqlalchemy import select, update
from test_github_app_webhooks import bind, post


def stored_bindings(db, guild):
    return db.scalars(
        select(GuildGithubAppInstallation.installation_id)
        .where(GuildGithubAppInstallation.guild_id == guild.id)
        .order_by(GuildGithubAppInstallation.position)
    ).all()


def test_owner_replaces_deduplicates_and_clears_bindings(client):
    http, url = client
    bind(url, "multi-settings", repo="org/settings")
    headers = {"Authorization": f"Bearer {make_auth_token(url)}"}
    endpoint = "/guilds/multi-settings/github-app-installations"
    response = http.put(endpoint, headers=headers, json={"installation_ids": ["42", "99", "42"]})
    assert response.status_code == 200
    assert response.json()["github_app_installation_ids"] == ["42", "99"]
    assert response.json()["github_app_installation_id"] == "42"
    settings = http.get("/guilds/multi-settings", headers=headers).json()
    assert settings["github_app_installation_ids"] == ["42", "99"]
    assert settings["github_app_installation_id"] == "42"
    for invalid in (["abc"], [""], ["42", " 99"], ["1"] * 101):
        assert (
            http.put(endpoint, headers=headers, json={"installation_ids": invalid}).status_code
            == 422
        )
    with _sync_session(url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "multi-settings"))
        assert stored_bindings(db, guild) == ["42", "99"]
    assert http.put(endpoint, headers=headers, json={"installation_ids": []}).status_code == 200
    with _sync_session(url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == "multi-settings"))
        assert stored_bindings(db, guild) == []


@pytest.mark.parametrize("plural", [True, False])
def test_only_owner_can_replace_installations(client, plural):
    http, url = client
    bind(url, "multi-permissions", repo="org/permissions")
    token = make_auth_token(url, user_id="multi-member")
    insert_member(url, "multi-permissions", "multi-member")
    response = http.put(
        f"/guilds/multi-permissions/github-app-installation{'s' if plural else ''}",
        headers={"Authorization": f"Bearer {token}"},
        json={"installation_ids": ["99"]} if plural else {"installation_id": "99"},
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
        assert stored_bindings(db, guild) == ["7"]
    response = http.put(
        "/guilds/multi-legacy/github-app-installation",
        headers=headers,
        json={"installation_id": ""},
    )
    assert response.status_code == 200
    assert response.json() == {"slug": "multi-legacy", "github_app_installation_id": None}
    settings = http.get("/guilds/multi-legacy", headers=headers).json()
    assert settings["github_app_installation_ids"] == []
    assert settings["github_app_installation_id"] is None


@pytest.mark.parametrize("installation,expected", [(42, 1), (99, 1), (123, 0)])
def test_events_accept_each_bound_installation_only(client, monkeypatch, installation, expected):
    http, url = client
    slug = f"multi-routing-{installation}"
    repo = f"org/repo-{installation}"
    bind(url, slug, repo=repo)
    with _sync_session(url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == slug))
        set_bindings(db, guild, ["42", "99"])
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
