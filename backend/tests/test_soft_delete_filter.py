"""Default ORM visibility for every SoftDeleteMixin model."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from _test_config import TEST_DATABASE_URL
from models import (
    Conversation,
    DiscordAccountLink,
    DiscordChannelGuild,
    Guild,
    GuildMember,
    Thread,
    User,
)
from sqlalchemy import create_engine, delete, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session, aliased, joinedload, registry, relationship, selectinload
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.fixture
def session(_setup_schema):
    engine = create_engine(make_url(TEST_DATABASE_URL).set(drivername="postgresql+psycopg2"))
    try:
        with Session(engine, expire_on_commit=False) as session:
            yield session
    finally:
        engine.dispose()


def _guild_pair():
    now = datetime.now(UTC)
    slug = f"filter-{uuid4().hex}"
    return (
        Guild(slug=slug, created_at=now),
        Guild(slug=slug, created_at=now, deleted_at=now),
    )


@pytest.fixture
def guilds(session):
    live, deleted = _guild_pair()
    session.add_all([deleted, live])
    session.flush()
    return live, deleted


@pytest.fixture
def user(session):
    now = datetime.now(UTC)
    user_id = f"filter-{uuid4().hex}"
    user = User(id=user_id, github_id=user_id, created_at=now, updated_at=now)
    session.add(user)
    session.flush()
    return user


def test_guild_default_filter_and_reused_slug(session, guilds):
    live, deleted = guilds
    statement = select(Guild).where(Guild.slug == live.slug)
    assert session.scalars(statement).all() == [live]
    assert {
        row.id for row in session.scalars(statement.execution_options(include_deleted=True))
    } == {
        live.id,
        deleted.id,
    }
    # Opting out on one statement must not disable subsequent default filtering.
    assert session.scalars(statement).all() == [live]


def test_column_only_select_and_alias(session, guilds):
    live, deleted = guilds
    statement = select(Guild.id).where(Guild.slug == live.slug)
    assert session.scalars(statement).all() == [live.id]
    assert set(session.scalars(statement.execution_options(include_deleted=True))) == {
        live.id,
        deleted.id,
    }
    guild_alias = aliased(Guild)
    statement = select(guild_alias).where(guild_alias.slug == live.slug)
    assert session.scalars(statement).all() == [live]
    assert len(session.scalars(statement.execution_options(include_deleted=True)).all()) == 2


@pytest.mark.parametrize("model", [GuildMember, Thread, DiscordChannelGuild, DiscordAccountLink])
def test_all_soft_delete_models(session, guilds, user, model):
    live_guild, _ = guilds
    now = datetime.now(UTC)
    token = uuid4().hex
    if model is GuildMember:
        fields = {"guild_id": live_guild.id, "user_id": user.id}
    elif model is Thread:
        conversation = Conversation(guild_id=live_guild.id, created_at=now, updated_at=now)
        session.add(conversation)
        session.flush()
        fields = {"conversation_id": conversation.id, "updated_at": now}
    elif model is DiscordChannelGuild:
        fields = {
            "discord_guild_id": token,
            "discord_channel_id": token,
            "ps_guild_id": live_guild.slug,
        }
    else:
        fields = {"ps_user_id": user.id, "discord_user_id": token, "discord_username": token}
    live = model(**fields, created_at=now, **({"id": f"live-{token}"} if model is Thread else {}))
    deleted = model(
        **fields,
        created_at=now,
        deleted_at=now,
        **({"id": f"deleted-{token}"} if model is Thread else {}),
    )
    session.add_all([deleted, live])
    session.flush()
    statement = select(model).where(model.id.in_([live.id, deleted.id]))
    assert session.scalars(statement).all() == [live]
    assert len(session.scalars(statement.execution_options(include_deleted=True)).all()) == 2


def test_join_filters_both_guilds_and_members(session, guilds, user):
    live, deleted = guilds
    now = datetime.now(UTC)
    members = [
        GuildMember(guild_id=live.id, user_id=user.id, created_at=now),
        GuildMember(guild_id=live.id, user_id=user.id, created_at=now, deleted_at=now),
        GuildMember(guild_id=deleted.id, user_id=user.id, created_at=now),
    ]
    session.add_all(members)
    session.flush()
    statement = (
        select(GuildMember.id, Guild.id)
        .join(Guild, Guild.id == GuildMember.guild_id)
        .where(Guild.slug == live.slug)
    )
    assert session.execute(statement).all() == [(members[0].id, live.id)]
    assert len(session.execute(statement.execution_options(include_deleted=True)).all()) == 3
    guild_alias = aliased(Guild)
    statement = (
        select(GuildMember.id)
        .join(guild_alias, guild_alias.id == GuildMember.guild_id)
        .where(guild_alias.slug == live.slug)
    )
    assert session.scalars(statement).all() == [members[0].id]


@pytest.mark.parametrize(
    "loader", [None, selectinload, joinedload], ids=["lazy", "selectin", "joined"]
)
def test_relationship_loads(session, guilds, user, loader):
    live, _ = guilds
    now = datetime.now(UTC)
    session.add_all(
        [
            GuildMember(guild_id=live.id, user_id=user.id, created_at=now),
            GuildMember(guild_id=live.id, user_id=user.id, created_at=now, deleted_at=now),
        ]
    )
    session.flush()

    # Existing soft-delete models have no relationships; map a test-only reader
    # onto the existing users table without changing production mappers/schema.
    class UserWithMembers:
        pass

    mappings = registry()
    mappings.map_imperatively(
        UserWithMembers,
        User.__table__,
        properties={"members": relationship(GuildMember, viewonly=True)},
    )
    try:
        statement = select(UserWithMembers).where(UserWithMembers.id == user.id)
        if loader is not None:
            statement = statement.options(loader(UserWithMembers.members))
        owner = session.execute(statement).unique().scalar_one()
        assert len(owner.members) == 1
        assert owner.members[0].deleted_at is None
        session.expunge_all()
        owner = (
            session.execute(statement.execution_options(include_deleted=True)).unique().scalar_one()
        )
        assert len(owner.members) == 2
    finally:
        mappings.dispose()


def test_non_soft_delete_model_is_unchanged(session, user):
    statement = select(User).where(User.id == user.id)
    assert session.scalars(statement).one() is user
    assert session.scalars(statement.execution_options(include_deleted=True)).one() is user


def test_raw_sql_core_and_writes_are_unchanged(session, guilds):
    live, deleted = guilds
    assert set(
        session.scalars(text("SELECT id FROM guilds WHERE slug = :slug"), {"slug": live.slug})
    ) == {live.id, deleted.id}
    assert set(
        session.scalars(select(Guild.__table__.c.id).where(Guild.__table__.c.slug == live.slug))
    ) == {live.id, deleted.id}
    assert set(
        session.scalars(
            update(Guild).where(Guild.slug == live.slug).values(name="updated").returning(Guild.id)
        )
    ) == {live.id, deleted.id}
    assert set(
        session.scalars(delete(Guild).where(Guild.slug == live.slug).returning(Guild.id))
    ) == {
        live.id,
        deleted.id,
    }


def test_get_queries_are_filtered_but_identity_map_is_not(session, guilds):
    _, deleted = guilds
    deleted_id = deleted.id
    assert session.get(Guild, deleted_id) is deleted
    session.expunge_all()
    assert session.get(Guild, deleted_id) is None
    assert session.get(Guild, deleted_id, execution_options={"include_deleted": True}) is not None


async def test_async_session_default_filter_and_optout(_setup_schema):
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            live, deleted = _guild_pair()
            session.add_all([deleted, live])
            await session.flush()
            statement = select(Guild).where(Guild.slug == live.slug)
            assert (await session.exec(statement)).all() == [live]
            assert (
                len((await session.exec(statement.execution_options(include_deleted=True))).all())
                == 2
            )
            assert (await session.exec(select(Guild.id).where(Guild.slug == live.slug))).all() == [
                live.id
            ]
    finally:
        await engine.dispose()
