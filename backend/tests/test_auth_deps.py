"""Guild authorization must ignore soft-deleted rows, including reused keys."""

from datetime import UTC, datetime

from helpers import _sync_session, insert_conversation, insert_guild, insert_member, make_auth_token
from models import Guild, GuildMember
from sqlmodel import select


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
