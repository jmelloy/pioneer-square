"""Cached issue/PR lists are bounded, type-specific, and guild-authorized."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from helpers import _sync_session, insert_guild, make_auth_token
from models import GithubIssue, GithubPullRequest, Guild
from sqlalchemy import delete, update


@pytest.fixture
def cached_api(client, monkeypatch):
    http, url = client
    insert_guild(url, "cached-lists")
    headers = {"Authorization": f"Bearer {make_auth_token(url)}"}
    now = datetime.now(UTC)
    with _sync_session(url) as db:
        db.execute(delete(GithubIssue).where(GithubIssue.repo.in_(["o/r", "private/other"])))
        db.execute(delete(GithubPullRequest).where(GithubPullRequest.repo == "o/r"))
        db.execute(update(Guild).where(Guild.slug == "cached-lists").values(primary_repo="o/r"))
        for model in (GithubIssue, GithubPullRequest):
            for n in range(1, 58):
                payload = {
                    "id": n + (1000 if model is GithubPullRequest else 0),
                    "html_url": f"https://github.com/o/r/{'pull' if model is GithubPullRequest else 'issues'}/{n}",
                    "labels": [
                        {"id": 1, "name": "bug", "color": "ffffff", "description": "large" * 1000}
                    ],
                    "body": "large" * 10000,
                    "comments": 20,
                    "sub_issues_summary": {"total": 2, "completed": 1, "percent_completed": 50},
                    "parent_issue_url": "https://api.github.com/repos/o/r/issues/1",
                }
                state = "open" if n <= 53 else "closed"
                db.add(
                    model(
                        repo="o/r",
                        number=n,
                        title=f"Item {n}",
                        state=state,
                        body=payload["body"],
                        labels=["bug"],
                        created_at=now + timedelta(seconds=n),
                        updated_at=now,
                        raw=payload,
                        **(
                            {"merged": n == 57, "merged_at": now if n == 57 else None}
                            if model is GithubPullRequest
                            else {}
                        ),
                    )
                )
        db.add(
            GithubIssue(
                repo="private/other",
                number=1,
                title="Do not expose",
                state="open",
                created_at=now,
                updated_at=now,
            )
        )
        db.commit()
    token = AsyncMock(side_effect=AssertionError("Cached lists must not call GitHub"))
    monkeypatch.setattr("routes.issues._get_github_token", token)
    return http, headers, token


def endpoint(query=""):
    return f"/api/issues/o/r?guild_id=cached-lists{query}"


def test_defaults_are_cached_bounded_issue_summaries(cached_api):
    http, headers, token = cached_api
    response = http.get(endpoint(), headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert "total_count" not in data
    assert (data["limit"], data["offset"], data["has_more"]) == (50, 0, True)
    assert [item["number"] for item in data["issues"]] == list(range(53, 3, -1))
    assert all(
        not {"body", "description", "comments", "user", "pull_request"} & item.keys()
        for item in data["issues"]
    )
    assert "description" not in data["issues"][0]["labels"][0]
    assert data["issues"][0]["sub_issues_summary"]["completed"] == 1
    assert "parent_issue_url" in data["issues"][0]
    assert len(response.content) < 40000
    token.assert_not_awaited()


@pytest.mark.parametrize("kind", ["issues", "pulls"])
@pytest.mark.parametrize(
    "offset,expected,more", [(50, [3, 2, 1], False), (53, [], False), (1000, [], False)]
)
def test_independent_pagination(cached_api, kind, offset, expected, more):
    http, headers, _ = cached_api
    data = http.get(endpoint(f"&kind={kind}&offset={offset}"), headers=headers).json()
    assert [item["number"] for item in data["issues"]] == expected
    assert data["has_more"] is more
    assert all(("pull_request" in item) == (kind == "pulls") for item in data["issues"])


def test_closed_pulls_include_merged_and_preserve_marker(cached_api):
    http, headers, _ = cached_api
    data = http.get(endpoint("&kind=pulls&state=closed"), headers=headers).json()
    assert [item["number"] for item in data["issues"]] == [57, 56, 55, 54]
    assert data["issues"][0]["pull_request"]["merged_at"]
    assert all(item["state"] == "closed" for item in data["issues"])
    assert data["has_more"] is False


def test_optional_large_fields(cached_api):
    http, headers, _ = cached_api
    item = http.get(
        endpoint("&state=all&limit=1&include=body,description,comments"), headers=headers
    ).json()["issues"][0]
    assert item["body"] == item["description"] == "large" * 10000
    assert item["comments"] == 20
    item = http.get(endpoint("&limit=1&include=description"), headers=headers).json()["issues"][0]
    assert item["description"] == "large" * 10000
    assert not {"body", "comments"} & item.keys()


@pytest.mark.parametrize(
    "query,status",
    [
        ("&limit=0", 422),
        ("&limit=101", 422),
        ("&offset=-1", 422),
        ("&state=bad", 422),
        ("&kind=bad", 422),
        ("&include=unknown", 400),
    ],
)
def test_invalid_queries(cached_api, query, status):
    http, headers, _ = cached_api
    assert http.get(endpoint(query), headers=headers).status_code == status


def test_empty_cache_does_not_trigger_live_fallback(cached_api, client):
    http, headers, token = cached_api
    with _sync_session(client[1]) as db:
        db.execute(
            update(Guild).where(Guild.slug == "cached-lists").values(browse_repos=["o/empty"])
        )
        db.commit()
    path = "/api/issues/o/empty"
    assert http.get(f"{path}?guild_id=cached-lists", headers=headers).json() == {
        "issues": [],
        "has_more": False,
        "limit": 50,
        "offset": 0,
    }
    counts = http.get(f"{path}/counts?guild_id=cached-lists", headers=headers).json()
    assert counts["issues"] == counts["pulls"] == {"open": 0, "closed": 0, "all": 0}
    token.assert_not_awaited()


def test_cached_counts_match_lists_without_github(cached_api):
    http, headers, token = cached_api
    response = http.get("/api/issues/o/r/counts?guild_id=cached-lists", headers=headers)
    assert response.status_code == 200
    assert response.json()["issues"] == {"open": 53, "closed": 4, "all": 57}
    assert response.json()["pulls"] == {"open": 53, "closed": 4, "all": 57}
    token.assert_not_awaited()


@pytest.mark.parametrize("suffix", ["", "/counts"])
def test_cache_access_requires_membership_and_repository_scope(cached_api, client, suffix):
    http, headers, _ = cached_api
    path = f"/api/issues/o/r{suffix}?guild_id=cached-lists"
    assert http.get(path).status_code == 401
    outsider = make_auth_token(client[1], user_id="cache-outsider")
    assert http.get(path, headers={"Authorization": f"Bearer {outsider}"}).status_code == 403
    assert (
        http.get(
            f"/api/issues/private/other{suffix}?guild_id=cached-lists", headers=headers
        ).status_code
        == 404
    )
