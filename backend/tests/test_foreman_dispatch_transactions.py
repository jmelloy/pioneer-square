"""Common tool setup must release its read transaction before dispatching."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import auth_deps
import pytest
from foreman import tools
from github_credentials import GithubOperation


@pytest.mark.parametrize("tool_name", ["get_task_status", "list_github_issues", "call_agent"])
@pytest.mark.parametrize("setup_reads", ["guild", "conversation", "guild_and_conversation"])
async def test_dispatch_tool_releases_setup_transaction(monkeypatch, tool_name, setup_reads):
    session = AsyncMock()
    transaction_open = False
    conversation_id = None if setup_reads == "guild" else 11

    async def get_guild_pk(db, guild_id):
        nonlocal transaction_open
        assert db is session
        assert guild_id == "guild1"
        transaction_open = True
        return 7

    async def get_conversation(model, key):
        nonlocal transaction_open
        assert model is tools.Conversation
        assert key == conversation_id
        transaction_open = True
        return SimpleNamespace(guild_id=7)

    async def commit_setup():
        nonlocal transaction_open
        if conversation_id is not None:
            session.get.assert_awaited_once_with(tools.Conversation, conversation_id)
        transaction_open = False

    def assert_setup_released():
        assert not transaction_open, "Setup transaction retained across dispatch"
        session.commit.assert_awaited_once()
        session.close.assert_not_awaited()
        session.rollback.assert_not_awaited()

    async def credentials(*args, **kwargs):
        assert_setup_released()
        return "token", "username"

    async def handler(inp, ctx):
        nonlocal transaction_open
        assert_setup_released()
        assert ctx.db is session
        assert ctx.guild_pk == 7
        assert ctx.conversation_id == conversation_id
        if tool_name == "list_github_issues":
            assert (ctx.github_token, ctx.github_username) == ("token", "username")
        # A handler's own transaction must not be committed by the dispatcher.
        transaction_open = True
        return "ok", False

    session.get.side_effect = get_conversation
    session.commit.side_effect = commit_setup
    guild_lookup = AsyncMock(side_effect=get_guild_pk)
    credential_lookup = AsyncMock(side_effect=credentials)
    tool_handler = AsyncMock(side_effect=handler)
    monkeypatch.setattr(tools, "get_db", AsyncMock(return_value=session))
    monkeypatch.setattr(auth_deps, "get_guild_pk", guild_lookup)
    monkeypatch.setattr(tools, "_guild_github_token", credential_lookup)
    monkeypatch.setitem(
        tools._TOOL_REGISTRY,
        tool_name,
        tools.ForemanTool(tool_name, tools._TOOL_REGISTRY[tool_name].context, tool_handler),
    )
    guild_pk_lookup = None
    if setup_reads == "conversation":
        guild_pk_lookup = asyncio.get_running_loop().create_future()
        guild_pk_lookup.set_result(7)

    result = await tools._dispatch_tool(
        "guild1",
        SimpleNamespace(name=tool_name, id="toolu_setup", input={"repo": "owner/repo"}),
        conversation_id=conversation_id,
        guild_pk_lookup=guild_pk_lookup,
    )

    assert result == {"type": "tool_result", "tool_use_id": "toolu_setup", "content": "ok"}
    tool_handler.assert_awaited_once()
    if tool_name == "list_github_issues":
        credential_lookup.assert_awaited_once_with(
            "guild1", None, repo="owner/repo", operation=GithubOperation.READ, guild_pk=7
        )
    else:
        credential_lookup.assert_not_awaited()
    assert guild_lookup.await_count == (setup_reads != "conversation")
    session.commit.assert_awaited_once()
    session.close.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.parametrize("tool_name", ["get_task_status", "list_github_issues", "call_agent"])
@pytest.mark.parametrize("conversation", [None, SimpleNamespace(guild_id=8)])
async def test_dispatch_tool_rejects_invalid_conversation(monkeypatch, tool_name, conversation):
    session = AsyncMock()
    session.get.return_value = conversation
    handler = AsyncMock()
    credentials = AsyncMock()
    monkeypatch.setattr(tools, "get_db", AsyncMock(return_value=session))
    monkeypatch.setattr(auth_deps, "get_guild_pk", AsyncMock(return_value=7))
    monkeypatch.setattr(tools, "_guild_github_token", credentials)
    monkeypatch.setitem(
        tools._TOOL_REGISTRY,
        tool_name,
        tools.ForemanTool(tool_name, tools._TOOL_REGISTRY[tool_name].context, handler),
    )

    result = await tools._dispatch_tool(
        "guild1",
        SimpleNamespace(name=tool_name, id="toolu_invalid", input={}),
        conversation_id=11,
    )

    assert result["is_error"] is True
    assert "Conversation does not belong to this guild" in result["content"]
    credentials.assert_not_awaited()
    handler.assert_not_awaited()
    session.commit.assert_not_awaited()
    session.close.assert_awaited_once()


async def test_dispatch_tool_closes_session_when_setup_commit_fails(monkeypatch):
    session = AsyncMock()
    session.commit.side_effect = RuntimeError("commit failed")
    handler = AsyncMock()
    credentials = AsyncMock()
    monkeypatch.setattr(tools, "get_db", AsyncMock(return_value=session))
    monkeypatch.setattr(auth_deps, "get_guild_pk", AsyncMock(return_value=7))
    monkeypatch.setattr(tools, "_guild_github_token", credentials)
    monkeypatch.setitem(
        tools._TOOL_REGISTRY,
        "list_github_issues",
        tools.ForemanTool("list_github_issues", tools._CTX_GITHUB, handler),
    )

    result = await tools._dispatch_tool(
        "guild1", SimpleNamespace(name="list_github_issues", id="toolu_failure", input={})
    )

    assert result["is_error"] is True
    assert "commit failed" in result["content"]
    handler.assert_not_awaited()
    credentials.assert_not_awaited()
    session.close.assert_awaited_once()
