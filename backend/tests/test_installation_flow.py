"""Exercise guild settings, repository discovery, review credentials and revocation together."""

import httpx
from helpers import _sync_session, insert_guild, insert_task, make_auth_token
from models import GithubAppInstallation, GithubInstallationRepository
from test_github_app_webhooks import post
from test_github_catalog import mock_github


def test_repository_cache_routes_review_credentials_and_webhook_revocation(client, monkeypatch):
    http, db_url = client
    slug = "installation-flow"
    insert_guild(db_url, slug, owner_user_id="installation-flow-user")
    headers = {
        "Authorization": f"Bearer {make_auth_token(db_url, user_id='installation-flow-user')}"
    }
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    monkeypatch.setattr("github_installations.get_app_installation_token", lambda i: f"app-{i}")
    monkeypatch.setattr("github_credentials.get_app_installation_token", lambda i: f"app-{i}")
    monkeypatch.setattr("github_credentials.get_app_slug", lambda: "pioneer-square[bot]")
    monkeypatch.setattr("routes.auth.get_app_bot_identity", lambda: None)
    repositories = {
        "app-70001": [{"id": 1, "full_name": "first/repo", "private": True}],
        "app-70002": [{"id": 2, "full_name": "second/repo", "private": True}],
    }
    requested = []

    def github(request):
        assert request.url.path == "/installation/repositories"
        credential = request.headers["authorization"].removeprefix("Bearer ")
        requested.append(credential)
        rows = repositories[credential]
        return httpx.Response(200, json={"total_count": len(rows), "repositories": rows})

    mock_github(monkeypatch, github)
    response = http.put(
        f"/guilds/{slug}/github-app-installations",
        headers=headers,
        json={"installation_ids": ["70001", "70002"]},
    )
    assert response.status_code == 200, response.text
    catalog = f"/api/guilds/{slug}/repositories"
    assert http.get(catalog, headers=headers).json() == [
        {**repositories["app-70001"][0], "installation_id": "70001"},
        {**repositories["app-70002"][0], "installation_id": "70002"},
    ]
    insert_task(
        db_url,
        slug,
        "t-installation-flow",
        phase="review",
        pr_repo="second/repo",
        pr_number=7,
        user_id="installation-flow-user",
    )
    token_params = {"guild_id": slug, "task_id": "t-installation-flow", "operation": "review"}
    response = http.get("/auth/github/token", params=token_params, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "app-70002", "username": "pioneer-square[bot]"}
    assert requested == ["app-70001", "app-70002"]

    response = post(
        http,
        {
            "action": "removed",
            "installation": {
                "id": 70002,
                "account": {"login": "second"},
                "repository_selection": "selected",
                "permissions": {"contents": "read"},
            },
            "repositories_removed": [{"full_name": "second/repo"}],
        },
        event="installation_repositories",
        delivery="installation-flow-removal",
    )
    assert response.status_code == 202
    with _sync_session(db_url) as db:
        installation = db.get(GithubAppInstallation, "70002")
        assert installation.repositories_synced_at is None
        assert installation.permissions == {"contents": "read"}
        assert db.get(GithubInstallationRepository, ("70002", "second/repo")) is None
    repositories["app-70002"] = []
    assert http.get(catalog, headers=headers).json() == [
        {**repositories["app-70001"][0], "installation_id": "70001"}
    ]
    response = http.get("/auth/github/token", params=token_params, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "gh_tok_fake", "username": "testuser"}
    assert requested == ["app-70001", "app-70002", "app-70002"]
