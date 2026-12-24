"""Repository discovery uses only guild-bound installations or the caller's stored OAuth token."""

import json
from datetime import UTC, datetime

import httpx
import pytest
from helpers import _sync_session, insert_guild, make_auth_token
from installation_helpers import set_bindings
from models import GithubAppInstallation, Guild, Worker
from sqlalchemy import select


def mock_github(monkeypatch, handler):
    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        "routes.github_catalog.httpx.AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(handler), **kwargs),
    )


def setup(client, slug, installations):
    http, url = client
    insert_guild(url, slug)
    with _sync_session(url) as db:
        guild = db.scalar(select(Guild).where(Guild.slug == slug, Guild.deleted_at.is_(None)))
        guild.primary_repo = "team/primary"
        guild.browse_repos = ["team/a", "team/b"]
        set_bindings(db, guild, installations)
        for installation_id in installations:
            inventory = db.get(GithubAppInstallation, installation_id)
            inventory.active = True
            inventory.repositories_synced_at = None
        db.commit()
    return http, {"Authorization": f"Bearer {make_auth_token(url)}"}


def test_repository_installations_pagination_and_filtering(client, monkeypatch):
    http, headers = setup(client, "catalog-apps", ["42", "99"])
    minted = []

    def token(installation_id):
        minted.append(installation_id)
        return f"installation-{installation_id}"

    monkeypatch.setattr("github_installations.get_app_installation_token", token)
    seen = []

    def github(request):
        seen.append(request)
        assert request.url.path == "/installation/repositories"
        credential = request.headers["authorization"]
        if credential == "Bearer installation-42":
            if request.url.params["page"] == "1":
                return httpx.Response(
                    200,
                    json={"total_count": 2, "repositories": [{"full_name": "team/a"}]},
                    headers={
                        "Link": '<https://evil.example/steal>; rel="next"',
                    },
                )
            return httpx.Response(
                200,
                json={
                    "total_count": 2,
                    "repositories": [{"full_name": "team/old", "archived": True}],
                },
            )
        assert credential == "Bearer installation-99"
        return httpx.Response(
            200,
            json={
                "total_count": 1,
                "repositories": [{"full_name": "other/b"}, {"full_name": "other/b"}],
            },
        )

    mock_github(monkeypatch, github)
    response = http.get("/api/guilds/catalog-apps/repositories", headers=headers)
    assert response.status_code == 200
    assert response.json() == [
        {"full_name": "other/b", "installation_id": "99"},
        {"full_name": "team/a", "installation_id": "42"},
    ]
    cached = http.get("/api/guilds/catalog-apps/repositories", headers=headers)
    assert cached.status_code == 200
    assert cached.json() == response.json()
    assert minted == ["42", "99"]
    assert len(seen) == 3
    assert all(request.url.host == "api.github.com" for request in seen)
    assert "installation-" not in response.text


@pytest.mark.parametrize("installations", [["42"], []])
def test_worker_catalog_uses_guild_credentials(client, monkeypatch, installations):
    slug = "catalog-worker-app" if installations else "catalog-worker-oauth"
    http, _ = setup(client, slug, installations)
    setup(client, "catalog-other", ["99"])
    token = f"worker-token-{slug}"
    with _sync_session(client[1]) as db:
        guild_pk = db.scalar(select(Guild.id).where(Guild.slug == slug))
        db.add(
            Worker(
                id=f"w-{slug}",
                guild_id=guild_pk,
                auth_token=token,
                created_at=datetime.now(UTC),
            )
        )
        db.commit()

    monkeypatch.setattr("github_installations.get_app_installation_token", lambda _: "app-token")

    def github(request):
        if installations:
            assert request.url.path == "/installation/repositories"
            assert request.headers["authorization"] == "Bearer app-token"
            return httpx.Response(
                200, json={"total_count": 1, "repositories": [{"full_name": "team/a"}]}
            )
        assert request.url.path == "/user/repos"
        assert request.headers["authorization"] == "Bearer gh_tok_fake"
        return httpx.Response(200, json=[{"full_name": "team/a"}])

    mock_github(monkeypatch, github)
    headers = {"Authorization": f"Bearer {token}"}
    response = http.get(f"/api/guilds/{slug}/repositories", headers=headers)
    assert response.status_code == 200
    assert response.json()[0]["full_name"] == "team/a"
    assert http.get("/api/guilds/catalog-other/repositories", headers=headers).status_code == 401


def test_oauth_only_catalog_uses_stored_credentials(client, monkeypatch):
    http, headers = setup(client, "catalog-oauth", [])

    def github(request):
        assert request.url.path == "/user/repos"
        assert request.url.params["affiliation"] == "owner,collaborator,organization_member"
        assert request.headers["authorization"] == "Bearer gh_tok_fake"
        return httpx.Response(200, json=[{"full_name": "personal/repo"}])

    mock_github(monkeypatch, github)
    response = http.get("/api/guilds/catalog-oauth/repositories", headers=headers)
    assert response.status_code == 200
    assert response.json() == [{"full_name": "personal/repo", "installation_id": None}]


@pytest.mark.parametrize("status", [403, 404, 429, 500])
def test_repository_failure_does_not_fall_back_or_return_partial_catalog(
    client, monkeypatch, status
):
    slug = f"catalog-error-{status}"
    http, headers = setup(client, slug, ["42", "99"])
    monkeypatch.setattr("github_installations.get_app_installation_token", lambda i: f"token-{i}")
    mock_github(monkeypatch, lambda request: httpx.Response(status, text="secret upstream details"))
    response = http.get(f"/api/guilds/{slug}/repositories", headers=headers)
    assert response.status_code == 502
    assert "secret" not in response.text


def test_catalog_requires_membership_and_app_credentials(client, monkeypatch):
    http, headers = setup(client, "catalog-access", ["42"])
    monkeypatch.setattr("github_installations.get_app_installation_token", lambda _: None)
    endpoint = "/api/guilds/catalog-access/repositories"
    assert http.get(endpoint).status_code == 401
    other = make_auth_token(client[1], user_id="catalog-outsider")
    assert http.get(endpoint, headers={"Authorization": f"Bearer {other}"}).status_code == 403
    assert http.get(endpoint, headers=headers).status_code == 503


def test_project_permission_errors_are_visible(client, monkeypatch):
    http, headers = setup(client, "catalog-project-errors", [])

    def github(request):
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "me"})
        if request.url.path == "/graphql":
            return httpx.Response(200, json={"errors": [{"type": "FORBIDDEN"}]})
        return httpx.Response(410)

    mock_github(monkeypatch, github)
    response = http.get("/api/guilds/catalog-project-errors/github-projects", headers=headers)
    assert response.status_code == 502
    assert "permissions" in response.json()["detail"]


def test_projects_merge_filter_and_paginate_using_saved_guild_repos(client, monkeypatch):
    http, headers = setup(client, "catalog-projects", ["42", "99"])
    seen = []

    def github(request):
        seen.append(request)
        assert request.headers["authorization"] == "Bearer gh_tok_fake"
        path = request.url.path
        if path == "/user":
            return httpx.Response(200, json={"login": "me"})
        if path == "/graphql":
            body = json.loads(request.content)
            if body["variables"]["login"] != "team" or "organization(" not in body["query"]:
                return httpx.Response(200, json={"data": {}})
            second = body["variables"]["after"] == "cursor"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "organization": {
                            "projectsV2": {
                                "nodes": [
                                    {
                                        "id": f"v{int(second)}",
                                        "title": f"V{int(second)}",
                                        "url": "https://x/v",
                                        "closed": False,
                                    },
                                    {
                                        "id": "closed",
                                        "title": "Closed",
                                        "url": "https://x/c",
                                        "closed": True,
                                    },
                                ],
                                "pageInfo": {"hasNextPage": not second, "endCursor": "cursor"},
                            }
                        }
                    }
                },
            )
        if path == "/orgs/team/projects":
            second = request.url.params["page"] == "2"
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 2 if second else 1,
                        "name": "O2" if second else "O1",
                        "html_url": "https://x/o",
                        "state": "open",
                    }
                ],
                headers={} if second else {"Link": '<https://api.github.com/next>; rel="next"'},
            )
        if path.startswith("/repos/team/"):
            return httpx.Response(
                200,
                json=[
                    {"id": 3, "name": "Repo board", "html_url": "https://x/r", "state": "open"},
                    {"id": 4, "name": "Closed", "html_url": "https://x/c", "state": "closed"},
                ],
            )
        return httpx.Response(404)

    mock_github(monkeypatch, github)
    response = http.get("/api/guilds/catalog-projects/github-projects", headers=headers)
    assert response.status_code == 200
    assert sorted(project["name"] for project in response.json()) == [
        "O1",
        "O2",
        "Repo board",
        "V0",
        "V1",
    ]
    paths = {request.url.path for request in seen}
    assert {
        "/repos/team/primary/projects",
        "/repos/team/a/projects",
        "/repos/team/b/projects",
    } <= paths
