"""Cached counts are independent of GitHub availability, including cold repositories."""

from unittest.mock import AsyncMock

import pytest
from routes import issues
from sqlalchemy import create_engine, text
from sqlmodel import Session


@pytest.fixture
def count_db(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(issues, "_require_repo", AsyncMock())
    with Session(engine) as session:
        for table in ("github_issues", "github_pull_requests"):
            session.execute(text(f"CREATE TABLE {table} (repo TEXT, state TEXT, merged BOOLEAN)"))
        yield session, AsyncMock(exec=AsyncMock(side_effect=session.exec))
    engine.dispose()


@pytest.mark.parametrize("kind", ["issues", "pull_requests", "both", "empty"])
async def test_cached_repo_uses_database_only(count_db, monkeypatch, kind):
    session, db = count_db
    token = AsyncMock(side_effect=AssertionError("Counts must not call GitHub"))
    monkeypatch.setattr(issues, "_get_github_token", token)
    if kind in ("issues", "both"):
        session.execute(text("INSERT INTO github_issues VALUES ('o/r', 'closed', 0)"))
    if kind in ("pull_requests", "both"):
        session.execute(
            text(
                "INSERT INTO github_pull_requests VALUES "
                "('o/r', 'closed', 0), ('o/r', 'closed', 1), ('o/r', 'merged', 1)"
            )
        )
    session.execute(text("INSERT INTO github_issues VALUES ('other/repo', 'open', 0)"))
    result = await issues.issue_counts("o", "r", "guild", "user", db)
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
