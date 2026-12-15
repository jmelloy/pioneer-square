"""Unit tests for _guild_github_token's user_id-aware lookup and owner fallback."""

from __future__ import annotations

import os
import sys
import threading
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import database as database_module
from _test_config import TEST_DATABASE_URL  # noqa: E402
from foreman import tools
from foreman.tools import _guild_github_token
from helpers import create_db, insert_guild, insert_member, make_auth_token, truncate_all


@pytest.fixture()
def db_session(monkeypatch):
    create_db(TEST_DATABASE_URL)
    truncate_all(TEST_DATABASE_URL)
    db_url = TEST_DATABASE_URL
    monkeypatch.setenv("DATABASE_URL", db_url)
    engine = create_async_engine(db_url, echo=False, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(database_module, "AsyncSessionLocal", session_factory)
    yield db_url


@pytest.mark.asyncio
async def test_no_user_id_uses_owner_token(db_session):
    db_url = db_session
    make_auth_token(db_url, user_id="owner-1", username="owner-login")
    insert_guild(db_url, "g1", owner_user_id="owner-1")

    creds = await _guild_github_token("g1")

    assert creds == ("gh_tok_fake", "owner-login")


@pytest.mark.asyncio
async def test_user_id_with_own_token_prefers_it_over_owner(db_session):
    db_url = db_session
    make_auth_token(db_url, user_id="owner-1", username="owner-login")
    insert_guild(db_url, "g1", owner_user_id="owner-1")
    make_auth_token(db_url, user_id="member-1", username="member-login")
    insert_member(db_url, "g1", "member-1")

    creds = await _guild_github_token("g1", user_id="member-1")

    assert creds == ("gh_tok_fake", "member-login")


@pytest.mark.asyncio
async def test_user_id_without_token_falls_back_to_owner(db_session):
    db_url = db_session
    make_auth_token(db_url, user_id="owner-1", username="owner-login")
    insert_guild(db_url, "g1", owner_user_id="owner-1")
    insert_member(db_url, "g1", "member-no-token")

    creds = await _guild_github_token("g1", user_id="member-no-token")

    assert creds == ("gh_tok_fake", "owner-login")


@pytest.mark.asyncio
async def test_app_token_refresh_releases_connection_and_runs_off_event_loop(
    db_session, monkeypatch
):
    insert_guild(db_session, "g1")
    session = database_module.AsyncSessionLocal()
    main_thread = threading.get_ident()

    def refresh_token(installation_id):
        assert not session.in_transaction()
        assert threading.get_ident() != main_thread
        return "app-token"

    monkeypatch.setattr(tools, "get_db", AsyncMock(return_value=session))
    monkeypatch.setattr(tools, "get_app_installation_token", refresh_token)
    monkeypatch.setattr(tools, "get_app_slug", lambda: "pioneer")
    assert await _guild_github_token("g1") == ("app-token", "pioneer")


@pytest.mark.asyncio
@pytest.mark.parametrize("app_result", ["app-token", None, RuntimeError("secret must not leak")])
async def test_review_prefers_app_then_triggering_member(
    db_session, monkeypatch, caplog, app_result
):
    from unittest.mock import Mock

    make_auth_token(db_session, user_id="owner-1", username="owner-login")
    insert_guild(db_session, "g1", owner_user_id="owner-1")
    make_auth_token(db_session, user_id="member-1", username="member-login")
    insert_member(db_session, "g1", "member-1")
    monkeypatch.setattr(tools.logger, "disabled", False)
    app = Mock(return_value=app_result)
    if isinstance(app_result, Exception):
        app.side_effect = app_result
    monkeypatch.setattr(tools, "get_app_installation_token", app)
    monkeypatch.setattr(tools, "get_app_slug", lambda: "pioneer-square[bot]")

    creds = await _guild_github_token("g1", user_id="member-1", prefer_app=True)

    expected = (
        ("app-token", "pioneer-square[bot]")
        if app_result == "app-token"
        else ("gh_tok_fake", "member-login")
    )
    assert creds == expected
    app.assert_called_once()
    if app_result != "app-token":
        assert "falling back" in caplog.text
    assert "secret must not leak" not in caplog.text


@pytest.mark.asyncio
async def test_review_dispatch_requests_app_first_even_for_human(db_session, monkeypatch):
    from types import SimpleNamespace

    insert_guild(db_session, "g1")
    lookup = AsyncMock(return_value=("app-token", "pioneer-square[bot]"))
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    tool = SimpleNamespace(name="review_pr_internal", id="review-call", input={"pr_url": "invalid"})

    result = await tools._exec_one_tool("g1", tool, user_id="member-1")

    assert "Invalid GitHub PR URL" in result["content"]
    lookup.assert_awaited_once_with("g1", "member-1", prefer_app=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["list_github_issues", "get_github_issue", "search_github_issues"])
async def test_issue_reads_prefer_app_for_human(db_session, monkeypatch, name):
    from types import SimpleNamespace

    insert_guild(db_session, "g1")
    lookup = AsyncMock(return_value=("app-token", "pioneer-square[bot]"))
    handler = AsyncMock(return_value=("issues", False))
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    monkeypatch.setitem(
        tools._TOOL_REGISTRY, name, tools.ForemanTool(name, tools._CTX_GITHUB, handler)
    )
    tool = SimpleNamespace(name=name, id="issue-call", input={})

    result = await tools._exec_one_tool("g1", tool, user_id="member-1")

    assert result["content"] == "issues"
    lookup.assert_awaited_once_with("g1", "member-1", prefer_app=True)
    assert handler.call_args.args[1].github_token == "app-token"


@pytest.mark.asyncio
async def test_issue_writes_keep_human_credentials(db_session, monkeypatch):
    from types import SimpleNamespace

    insert_guild(db_session, "g1")
    lookup = AsyncMock(return_value=("human-token", "member-login"))
    handler = AsyncMock(return_value=("created", False))
    name = "create_github_issue"
    monkeypatch.setattr(tools, "_guild_github_token", lookup)
    monkeypatch.setitem(
        tools._TOOL_REGISTRY, name, tools.ForemanTool(name, tools._CTX_GITHUB, handler)
    )

    await tools._exec_one_tool(
        "g1", SimpleNamespace(name=name, id="write-call", input={}), user_id="member-1"
    )

    lookup.assert_awaited_once_with("g1", "member-1")


@pytest.mark.asyncio
async def test_unknown_guild_returns_none(db_session):
    creds = await _guild_github_token("no-such-guild", user_id="whoever")

    assert creds is None
