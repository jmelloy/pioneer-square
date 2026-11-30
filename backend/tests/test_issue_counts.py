"""Cached counts and cold-repository GraphQL fallback, without live services."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from routes import issues
from sqlalchemy import create_engine, text
from sqlmodel import Session


@pytest.fixture
def count_db():
    # Only the count columns are needed to execute the real aggregate queries.
    engine = create_engine("sqlite://")
    with Session(engine) as session:
        for table in ("github_issues", "github_pull_requests"):
            session.execute(text(f"CREATE TABLE {table} (repo TEXT, state TEXT, merged BOOLEAN)"))
        yield session, AsyncMock(exec=AsyncMock(side_effect=session.exec))
    engine.dispose()


@pytest.mark.parametrize("kind", ["issues", "pull_requests", "both"])
async def test_cached_repo_uses_database_only(count_db, monkeypatch, kind):
    session, db = count_db
    token = AsyncMock()
    monkeypatch.setattr(issues, "_get_github_token", token)
    if kind in ("issues", "both"):
        session.execute(text("INSERT INTO github_issues VALUES ('o/r', 'closed', 0)"))
    if kind in ("pull_requests", "both"):
        session.execute(
            text(
                "INSERT INTO github_pull_requests VALUES "
                "('o/r', 'closed', 0), ('o/r', 'closed', 1), "
                "('o/r', 'merged', 1)"
            )
        )
    session.execute(text("INSERT INTO github_issues VALUES ('other/repo', 'open', 0)"))
    result = await issues.issue_counts("o", "r", "user", db)
    issue_closed = int(kind in ("issues", "both"))
    pull_closed = 3 if kind in ("pull_requests", "both") else 0
    assert result == {
        "open": 0,
        "closed": issue_closed + pull_closed,
        "all": issue_closed + pull_closed,
        "issues": {"open": 0, "closed": issue_closed, "all": issue_closed},
        "pulls": {"open": 0, "closed": pull_closed, "all": pull_closed},
    }
    token.assert_not_awaited()


async def test_open_counts_and_repo_filter(count_db):
    session, db = count_db
    for table in ("github_issues", "github_pull_requests"):
        session.execute(
            text(f"INSERT INTO {table} VALUES ('o/r', 'open', 0), ('other/repo', 'closed', 0)")
        )
    assert await issues._issue_count(db, "o/r", issues.GithubIssue) == (1, 1, 0)
    assert await issues._issue_count(db, "o/r", issues.GithubPullRequest) == (1, 1, 0)


@pytest.mark.parametrize("empty", [False, True])
async def test_cold_repo_uses_single_graphql_request(count_db, monkeypatch, empty):
    session, db = count_db
    session.execute(text("INSERT INTO github_issues VALUES ('other/repo', 'open', 0)"))
    requests = []
    values = [0, 0, 0, 0] if empty else [5, 201, 0, 994]

    def handler(request):
        requests.append(request)
        assert request.method == "POST"
        assert str(request.url) == "https://api.github.com/graphql"
        assert request.headers["authorization"] == "Bearer token"
        payload = json.loads(request.content)
        assert payload["variables"] == {"owner": "o", "repo": "r"}
        assert "[CLOSED, MERGED]" in payload["query"]
        return httpx.Response(
            200,
            json={
                "data": {
                    "repository": {
                        key: {"totalCount": value}
                        for key, value in zip(
                            ("openIssues", "closedIssues", "openPulls", "closedPulls"),
                            values,
                            strict=True,
                        )
                    }
                }
            },
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        issues.httpx, "AsyncClient", lambda **_: real_client(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(issues, "_get_github_token", AsyncMock(return_value="token"))
    result = await issues.issue_counts("o", "r", "user", db)
    a, b, c, d = values
    assert result == {
        "open": a + c,
        "closed": b + d,
        "all": a + b + c + d,
        "issues": {"open": a, "closed": b, "all": a + b},
        "pulls": {"open": c, "closed": d, "all": c + d},
    }
    assert len(requests) == 1


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (429, {}, 429),
        (403, {}, 403),
        (500, {}, 500),
        (200, {"errors": [{"message": "denied"}]}, 502),
        (200, {"data": {"repository": None}}, 404),
    ],
)
async def test_graphql_errors_are_not_zero_counts(count_db, monkeypatch, status, body, expected):
    _, db = count_db
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        issues.httpx,
        "AsyncClient",
        lambda **_: real_client(
            transport=httpx.MockTransport(lambda _: httpx.Response(status, json=body))
        ),
    )
    monkeypatch.setattr(issues, "_get_github_token", AsyncMock(return_value="token"))
    with pytest.raises(HTTPException) as error:
        await issues.issue_counts("o", "r", "user", db)
    assert error.value.status_code == expected
