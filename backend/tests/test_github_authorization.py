"""GitHub user authorization failures remain actionable through HTTP proxies."""

import httpx
import pytest
from helpers import make_auth_token
from test_github_catalog import mock_github, setup

SSO_URL = "https://github.com/orgs/team/sso?request=abc"


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("GET", "/api/issues/team/repo/1", None),
        ("POST", "/api/issues/team/repo/1/comments", {"body": "hello"}),
        ("PATCH", "/api/issues/team/repo/1", {"title": "updated"}),
    ],
)
@pytest.mark.parametrize("status", [401, 403])
def test_issue_proxy_preserves_authorization_failure(
    client, monkeypatch, method, path, payload, status
):
    http, db_url = client
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    mock_github(
        monkeypatch,
        lambda request: httpx.Response(
            status, headers={"X-GitHub-SSO": f"required; url={SSO_URL}"}
        ),
    )

    response = http.request(method, path, headers=headers, json=payload)

    assert response.status_code == status
    detail = response.json()["detail"]
    assert detail["code"] == (
        "github_sso_required" if status == 403 else "github_reconnect_required"
    )
    if status == 403:
        assert detail["authorization_url"] == SSO_URL


@pytest.mark.parametrize("endpoint", ["repositories", "github-projects"])
def test_catalog_preserves_user_sso_failure(client, monkeypatch, endpoint):
    slug = f"sso-{endpoint}"
    http, headers = setup(client, slug, [])

    def github(request):
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "me"})
        return httpx.Response(403, headers={"X-GitHub-SSO": f"required; url={SSO_URL}"})

    mock_github(monkeypatch, github)
    response = http.get(f"/api/guilds/{slug}/{endpoint}", headers=headers)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "github_sso_required"
