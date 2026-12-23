"""Guild authorization must ignore soft-deleted rows, including reused keys."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import auth_deps
import pytest
from fastapi import HTTPException
from foreman import execution_scope
from helpers import _sync_session, insert_conversation, insert_guild, insert_member, make_auth_token
from models import Guild, GuildMember
from sqlmodel import select


@pytest.mark.parametrize("human_scope", [False, True], ids=["authorize", "scope"])
async def test_human_auth_reuses_guild_pk_but_rechecks_access(client, monkeypatch, human_scope):
    _, db_url = client
    guild = f"g-auth-bounded-{human_scope}"
    other_guild = f"g-auth-other-{human_scope}"
    user_id = f"bounded-user-{human_scope}"
    insert_guild(db_url, guild, owner_user_id=None)
    insert_guild(db_url, other_guild, owner_user_id=None)
    insert_member(db_url, guild, user_id)
    conversation_id = insert_conversation(db_url, guild, user_id=user_id)
    other_conversation_id = insert_conversation(db_url, other_guild, user_id=user_id)
    token = make_auth_token(db_url, user_id=user_id)
    guild_lookup = AsyncMock(wraps=auth_deps.get_guild_pk)
    monkeypatch.setattr(auth_deps, "get_guild_pk", guild_lookup)
    monkeypatch.setattr(execution_scope, "get_guild_pk", guild_lookup)

    async def authorize(slug=guild, conversation=conversation_id):
        if human_scope:
            return await execution_scope.resolve_execution_scope(
                slug,
                conversation_id=conversation,
                task_id=None,
                user_id=user_id,
                is_human=True,
                trigger="conversation-message",
            )
        return await auth_deps.authorize_worker_or_member(slug, token)

    expected = (
        execution_scope.ExecutionScope(guild, conversation_id) if human_scope else f"user:{user_id}"
    )
    assert await authorize() == expected
    assert guild_lookup.await_count == 1

    with pytest.raises(HTTPException) as denied:
        await authorize(other_guild, other_conversation_id)
    assert denied.value.status_code == 403
    assert guild_lookup.await_count == 2

    if human_scope:
        with pytest.raises(ValueError, match="conversation does not belong to guild"):
            await authorize(other_guild, conversation_id)
        assert guild_lookup.await_count == 3
    calls_before_removal = guild_lookup.await_count

    with _sync_session(db_url) as db:
        member = db.scalars(
            select(GuildMember)
            .join(Guild)
            .where(Guild.slug == guild, GuildMember.user_id == user_id)
        ).one()
        member.deleted_at = datetime.now(UTC)
        db.commit()
    with pytest.raises(HTTPException) as denied:
        await authorize()
    assert denied.value.status_code == 403
    assert guild_lookup.await_count == calls_before_removal + 1

    insert_member(db_url, guild, user_id)
    assert await authorize() == expected
    assert guild_lookup.await_count == calls_before_removal + 2

    with _sync_session(db_url) as db:
        db.scalars(select(Guild).where(Guild.slug == guild)).one().deleted_at = datetime.now(UTC)
        db.commit()
    if human_scope:
        with pytest.raises(ValueError, match="Unknown Foreman guild"):
            await authorize()
    else:
        with pytest.raises(HTTPException) as missing:
            await authorize()
        assert missing.value.status_code == 404
    assert guild_lookup.await_count == calls_before_removal + 3


def test_require_member_rejects_removed_member_until_rejoined(client):
    api, db_url = client
    guild = "g-auth-rejoin"
    insert_guild(db_url, guild)
    insert_member(db_url, guild, "rejoining")
    headers = {"Authorization": f"Bearer {make_auth_token(db_url, user_id='rejoining')}"}
    url = f"/api/guilds/{guild}/conversations"
    with _sync_session(db_url) as db:
        member = db.scalars(
            select(GuildMember)
            .join(Guild)
            .where(Guild.slug == guild, GuildMember.user_id == "rejoining")
        ).one()
        member.deleted_at = datetime.now(UTC)
        db.commit()
    assert api.get(url, headers=headers).status_code == 403
    insert_member(db_url, guild, "rejoining")
    assert api.get(url, headers=headers).status_code == 200


def test_get_guild_pk_only_resolves_live_guild_when_slug_reused(client):
    api, db_url = client
    guild = "g-auth-reuse"
    insert_guild(db_url, guild)
    insert_conversation(db_url, guild)
    headers = {"Authorization": f"Bearer {make_auth_token(db_url)}"}
    url = f"/api/guilds/{guild}/conversations"
    with _sync_session(db_url) as db:
        db.scalars(select(Guild).where(Guild.slug == guild)).one().deleted_at = datetime.now(UTC)
        db.commit()
    assert api.get(url, headers=headers).status_code == 404
    insert_guild(db_url, guild)
    response = api.get(url, headers=headers)
    assert response.status_code == 200
    assert response.json() == []
