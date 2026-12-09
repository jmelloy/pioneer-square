"""Conversation names remain complete until the Foreman supplies a short title."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from foreman.conversation_service import name_from_message
from foreman.tools import _handle_rename_conversation


def test_fallback_name_preserves_full_message():
    text = "A long conversation title " * 10
    assert name_from_message(text) == text.strip()
    assert name_from_message(" \n ") is None


@pytest.mark.parametrize("name", ["", " \n ", "x" * 49, None])
async def test_rename_rejects_invalid_names(name):
    ctx = SimpleNamespace(conversation_id=1, guild_pk=2, db=AsyncMock())
    _, error = await _handle_rename_conversation({"name": name}, ctx)
    assert error
    ctx.db.get.assert_not_awaited()


@pytest.mark.parametrize("guild_pk, scope", [(3, None), (2, 99)])
async def test_rename_rejects_other_guild_or_conversation(guild_pk, scope):
    conversation = SimpleNamespace(id=1, guild_id=2, name="Old title")
    ctx = SimpleNamespace(
        conversation_id=scope,
        guild_pk=guild_pk,
        db=SimpleNamespace(get=AsyncMock(return_value=conversation)),
    )
    with patch("foreman.tools.rename_conversation", AsyncMock()) as rename:
        _, error = await _handle_rename_conversation(
            {"conversation_id": 1, "name": "Short title"}, ctx
        )
    assert error
    rename.assert_not_awaited()


@pytest.mark.parametrize("scope", [None, 1])
async def test_rename_uses_shared_service(scope):
    conversation = SimpleNamespace(id=1, guild_id=2, name="Old title")
    ctx = SimpleNamespace(
        conversation_id=scope,
        guild_pk=2,
        db=SimpleNamespace(get=AsyncMock(return_value=conversation)),
    )
    with patch("foreman.tools.rename_conversation", AsyncMock()) as rename:
        _, error = await _handle_rename_conversation(
            {"conversation_id": 1, "name": "  Sidebar   pulse fix "}, ctx
        )
    assert not error
    rename.assert_awaited_once_with(ctx.db, conversation, "Sidebar pulse fix")


async def test_rename_does_not_repeat_unchanged_name():
    conversation = SimpleNamespace(id=1, guild_id=2, name="Short title")
    ctx = SimpleNamespace(
        conversation_id=1,
        guild_pk=2,
        db=SimpleNamespace(get=AsyncMock(return_value=conversation)),
    )
    with patch("foreman.tools.rename_conversation", AsyncMock()) as rename:
        _, error = await _handle_rename_conversation({"name": "Short title"}, ctx)
    assert not error
    rename.assert_not_awaited()
