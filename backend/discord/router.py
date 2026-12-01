"""Inbound Discord chat routing to Foreman (Phase 5): the consumer side of
the Gateway websocket (#743/#744) — decides which Foreman session a chat
message belongs to, forwards it, and lets the existing Foreman chat mirror
(``discord_notifier.notify_foreman_chat``) post the reply back into the same
thread.

Thread routing model (#885 — unified via the single ``discord_thread_bindings``
table, keyed on ``(subject_type, subject_key)``; made Conversation-first by
#1288):
    - a message in a Discord thread bound directly to a ``Conversation``
      (``Conversation.discord_thread_id`` — see
      ``_resolve_conversation_by_discord_thread``) is that conversation's
      ad-hoc Foreman chat — routed with ``task_id=None``, same as a plain
      wired channel, but the reply lands back in that same Discord thread
      (``notify_foreman_chat`` reads the binding straight off
      ``Conversation.discord_thread_id`` too) instead of the guild's main
      channel. This is the primary, no-``discord_thread_bindings``-lookup
      path for every conversation thread created since #1168; the table's
      ``"conversation"`` subject rows below only matter for legacy or
      superseded threads that predate or have fallen behind this lookup.
    - a message in an ``"issue"`` thread (a per-PR/issue thread) is chat about
      whichever task is linked to that issue/PR — routed with ``task_id`` set,
      so the reply lands back in the same thread (see
      ``discord_notifier.notify_foreman_chat``).
    - a message in a ``"task_stream"`` thread (a task's live terminal-output
      feed) is chat about that task directly — routed with ``task_id`` set to
      the task the thread streams for. Before this table unification, these
      threads carried no inbound binding at all, so a reply here was silently
      dropped before ever reaching this router (see
      ``discord/gateway.py:_query_channel_wired``, which now also covers them).
    - a *top-level* message — anything that isn't a reply inside an existing
      Discord thread already bound to a ``Conversation`` (issue #1296) —
      always starts a brand-new ``Conversation`` instead of continuing
      whatever conversation happens to already be active for that user. See
      ``_persist_inbound_message``'s ``force_new=True`` branch.
    - a message in a ``"foreman_daily"`` thread (a legacy, no-longer-created
      dated Foreman thread — kept only so previously existing threads keep
      routing), or in any other wired channel with no thread binding, is
      general/ad-hoc chat for that Pioneer Square guild — routed with
      ``task_id=None``, so the reply is posted directly to the guild's main
      configured channel. ``notify_foreman_chat`` never creates a Discord
      thread itself — one only exists here once the Foreman's own thread
      lifecycle (``foreman.conversation_service``) creates it and mirrors it via
      ``discord/thread_mirror.on_thread_created``.
    - one exception to the above: a message that @-mentions the bot user
      (``discord.auth.mentions_bot_user``) or the foreman role
      (``discord.auth.mentions_foreman_role``) always gets a response, in any
      channel or DM the Gateway forwards it from (see ``discord/gateway.py``).
      Channel scoping still applies first — a mention in a channel that *is*
      bound resolves to that channel's guild/task exactly as above. Only when
      the channel resolves to nothing does the mention fall back to routing by
      *author* (``_dispatch_author_scoped``) — preferring, among the projects
      that author can access, ones bound to the Discord server the mention came
      from — so a mention from a DM or an unbound channel still lands
      somewhere sensible. Mention tokens are stripped before the content is
      forwarded.
    - anything else has nowhere to route to and is silently ignored.

Replies to a mention are posted back into the channel or DM the mention came
from (``reply_channel_id``, threaded through to
``discord_notifier.notify_foreman_chat``) rather than the guild's main
configured channel — otherwise a mention from an unbound channel would be
answered somewhere the asker isn't looking.

A reply in a thread already bound to a task (``task_id`` resolved above) is
auto-routed (#959) straight to the task-mutating tool, bypassing the Foreman
AI entirely — see ``_auto_route_task_reply``:
    - task ``state == "working"`` → ``redirect_task`` (course-correct the
      running worker in place).
    - task ``state`` in ``awaiting-review``/``done``/``parked`` → ``send_followup``
      (continue on the same branch).
    - any other state (e.g. ``pending``, or the task can't be found) falls
      back to the normal Foreman-chat path below, tagged
      ``[discord-thread-reply]`` as before.

Consumes ``discord.gateway.gateway_message_queue``. Enable with the same
env vars as the Gateway (``DISCORD_GATEWAY_ENABLED`` + ``DISCORD_BOT_TOKEN``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from types import SimpleNamespace

from discord.auth import (
    is_member_authorized,
    mentions_bot_user,
    mentions_foreman_role,
    strip_bot_user_mention,
    strip_foreman_role_mention,
)
from discord.gateway import gateway_message_queue
from foreman import triggers

logger = logging.getLogger(__name__)

# Task states routed to send_followup by _auto_route_task_reply (#959) — the
# work is paused and needs a new iteration on the same branch. "working" is
# handled separately (redirect_task, course-correcting the live worker); any
# other state (pending, failed, cancelled, ...) falls back to normal Foreman
# chat routing.
_FOLLOWUP_STATES = frozenset({"awaiting-review", "done", "parked"})


async def _lookup_binding(thread_id: str) -> tuple[str, str] | None:
    """Return ``(subject_type, subject_key)`` for a bound Discord thread, or None."""
    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import DiscordThreadBinding  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(DiscordThreadBinding.subject_type, DiscordThreadBinding.subject_key).where(
                    col(DiscordThreadBinding.thread_id) == thread_id
                )
            )
            return result.first()
    except Exception:
        logger.warning(
            "discord router: thread binding lookup failed thread=%s", thread_id, exc_info=True
        )
        return None


async def _resolve_issue_session(subject_key: str) -> tuple[str, str] | None:
    """Return ``(ps_guild_slug, task_id)`` for an ``"issue"`` subject_key ``"repo#number"``.

    Picks the most recently created task for that (issue_repo, issue_number)
    pair when more than one exists (e.g. an execute task and a follow-up
    review task both linked to the same PR). Never raises.
    """
    repo, _, number_str = subject_key.rpartition("#")
    if not repo or not number_str.isdigit():
        return None
    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import Guild, Task  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(Task.id, Guild.slug)
                .join(Guild, col(Guild.id) == col(Task.guild_id))
                .where(
                    col(Task.issue_repo) == repo,
                    col(Task.issue_number) == int(number_str),
                )
                .order_by(col(Task.created_at).desc())
                .limit(1)
            )
            row = result.first()
            if not row:
                return None
            task_id, slug = row
            return (slug, task_id) if slug else None
    except Exception:
        logger.warning(
            "discord router: issue session lookup failed key=%s", subject_key, exc_info=True
        )
        return None


async def _resolve_task_stream_session(task_id: str) -> tuple[str, str] | None:
    """Return ``(ps_guild_slug, task_id)`` for a ``"task_stream"`` subject_key (a bare task_id).

    No issue/PR linkage required — a task's stream thread exists from the
    moment the task starts running, long before (if ever) it gains a PR.
    Never raises.
    """
    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import Guild, Task  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(Guild.slug)
                .join(Task, col(Task.guild_id) == col(Guild.id))
                .where(col(Task.id) == task_id)
            )
            slug = result.first()
            return (slug, task_id) if slug else None
    except Exception:
        logger.warning(
            "discord router: task-stream session lookup failed task=%s", task_id, exc_info=True
        )
        return None


def _resolve_foreman_daily_session(subject_key: str) -> str | None:
    """Return the guild slug encoded in a ``"foreman_daily"`` subject_key ``"slug:session_key"``."""
    slug, _, _session_key = subject_key.partition(":")
    return slug or None


def _resolve_conversation_session(subject_key: str) -> str | None:
    """Return the guild slug for a legacy ``"conversation"`` subject_key ``"slug:user_id"``.

    This is the pre-#1274 binding format, written only by the now-removed
    ``discord_notifier._ensure_conversation_thread`` fallback — no code path
    creates one anymore (issue #1288). Kept only so a Discord thread created
    under the old scheme before that removal still routes. Every
    Foreman-managed conversation thread created since (#1168) is resolved
    Conversation-first in ``resolve_session`` via
    ``Conversation.discord_thread_id`` directly, never through this table.

    Returns None for a bare Foreman ``Thread.id`` (``"th-..."``, no ``:``) —
    the caller (``resolve_session``) handles that format itself via the
    async ``_resolve_foreman_thread_session`` fallback.

    No task scoping — a per-conversation thread is ad-hoc Foreman
    chat, not tied to any one task.
    """
    if subject_key.startswith("th-"):
        return None
    slug, _, _user_id = subject_key.partition(":")
    return slug or None


async def _resolve_foreman_thread_session(thread_id: str) -> str | None:
    """Return the guild slug for a Foreman ``Thread.id`` (#1168), by joining
    Thread -> Conversation -> Guild.

    Compatibility fallback only (issue #1288) — ``resolve_session`` tries
    ``Conversation.discord_thread_id`` directly first; this only fires for a
    Discord thread bound in ``discord_thread_bindings`` under an *older*
    Foreman ``Thread`` that a newer thread has since superseded as its
    conversation's active one (so ``Conversation.discord_thread_id`` no
    longer points at it), e.g. a reply that lands in a stale thread just
    before Discord's own archive catches up. Never raises.
    """
    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import Conversation, Guild, Thread  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(col(Guild.slug))
                .join(Conversation, col(Conversation.guild_id) == col(Guild.id))
                .join(Thread, col(Thread.conversation_id) == col(Conversation.id))
                .where(
                    col(Thread.id) == thread_id,
                    col(Thread.deleted_at).is_(None),
                )
            )
            return result.first()
    except Exception:
        logger.warning(
            "discord router: foreman thread session lookup failed thread=%s",
            thread_id,
            exc_info=True,
        )
        return None


async def _resolve_conversation_by_discord_thread(channel_id: str) -> tuple[str, int] | None:
    """Return ``(ps_guild_slug, conversation_id)`` for a Discord thread bound
    directly to a :class:`Conversation`, or None (issue #1288).

    The primary, Conversation-first inbound resolution path:
    ``Conversation.discord_thread_id`` is the single source of truth for a
    conversation's Discord binding (unique index — see the model's
    docstring), set by ``discord/thread_mirror.on_conversation_created``. No ``Thread`` join, and no dependency on
    ``discord_thread_bindings`` at all — a reply in *any* Discord thread a
    conversation currently owns resolves here before ``resolve_session``
    ever consults the binding table's ``"conversation"`` rows (which only
    exist for legacy/stale threads — see ``_resolve_conversation_session``/
    ``_resolve_foreman_thread_session``). Never raises.
    """
    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import Conversation, Guild  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(col(Guild.slug), col(Conversation.id))
                .join(Conversation, col(Conversation.guild_id) == col(Guild.id))
                .where(col(Conversation.discord_thread_id) == channel_id)
            )
            row = result.first()
            return (row[0], row[1]) if row else None
    except Exception:
        logger.warning(
            "discord router: conversation-by-discord-thread lookup failed channel=%s",
            channel_id,
            exc_info=True,
        )
        return None


async def _resolve_channel_guild(channel_id: str) -> str | None:
    """Return the Pioneer Square guild slug bound to *channel_id* via ``/join-channel``.

    Used for messages posted directly in a wired channel, outside of any
    thread. Never raises.
    """
    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import DiscordChannelGuild  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(DiscordChannelGuild.ps_guild_id).where(
                    col(DiscordChannelGuild.discord_channel_id) == channel_id
                )
            )
            return result.first()
    except Exception:
        logger.warning(
            "discord router: channel binding lookup failed channel=%s", channel_id, exc_info=True
        )
        return None


async def _guild_pk_for_slug(guild_slug: str) -> int | None:
    """Return the integer ``guilds.id`` for *guild_slug*, or None. Never raises."""
    try:
        from auth_deps import get_guild_pk  # noqa: PLC0415
        from database import AsyncSessionLocal  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            return await get_guild_pk(db, guild_slug)
    except Exception:
        logger.warning("discord router: guild pk lookup failed slug=%s", guild_slug, exc_info=True)
        return None


async def resolve_session(channel_id: str) -> tuple[str, str | None] | None:
    """Return ``(ps_guild_slug, task_id)`` for *channel_id*, or None if unresolvable.

    ``task_id`` is None for general/ad-hoc chat. Resolution order (issue
    #1288 — Conversation-first):

    1. ``Conversation.discord_thread_id == channel_id`` directly
       (``_resolve_conversation_by_discord_thread``) — the primary path for
       every ad-hoc Foreman conversation thread, with no
       ``discord_thread_bindings``/``Thread`` involvement at all.
    2. The single ``discord_thread_bindings`` row for *channel_id*, dispatched
       on its ``subject_type`` — see the routing model in the module
       docstring. Its ``"conversation"`` rows are a compatibility fallback
       only (legacy or superseded threads) by this point, since (1) already
       catches every current one.
    3. The plain ``/join-channel`` binding, when *channel_id* isn't a known
       thread at all.
    """
    conversation_session = await _resolve_conversation_by_discord_thread(channel_id)
    if conversation_session:
        guild_slug, _conversation_id = conversation_session
        return (guild_slug, None)

    binding = await _lookup_binding(channel_id)
    if binding:
        subject_type, subject_key = binding
        if subject_type == "issue":
            session = await _resolve_issue_session(subject_key)
            if session:
                return session
        elif subject_type == "task_stream":
            session = await _resolve_task_stream_session(subject_key)
            if session:
                return session
        elif subject_type == "foreman_daily":
            slug = _resolve_foreman_daily_session(subject_key)
            if slug:
                return (slug, None)
        elif subject_type == "conversation":
            slug = _resolve_conversation_session(subject_key)
            if slug:
                return (slug, None)
            # Foreman-managed thread binding (#1168): async guild lookup
            if subject_key.startswith("th-"):
                slug = await _resolve_foreman_thread_session(subject_key)
                if slug:
                    return (slug, None)

    guild_slug = await _resolve_channel_guild(channel_id)
    return (guild_slug, None) if guild_slug else None


async def _resolve_identity(
    discord_user_id: str | None,
    username: str | None,
    *,
    is_bot: bool = False,
    guild_pk: int | None = None,
    channel_id: str | None = None,
) -> tuple[str | None, str]:
    """Return ``(ps_user_id, label)`` for a Discord author.

    Resolves through the ``/connect-account`` link, the single source of
    truth for Discord -> Pioneer Square identity. Falls back to
    ``(None, "a Discord user")`` — or the Discord username, if known — when
    the author has not linked an account, *unless* ``is_bot`` is set: an
    unlinked bot author is auto-provisioned its own ``users`` row (see
    ``discord.bot_users.ensure_bot_user``) so its actions get an audit trail
    and inherited guild permissions instead of resolving to nobody.
    ``channel_id``, when given, is the channel the bot's message landed in —
    passed through to ``ensure_bot_user`` as the bot's preferred channel for
    ``message_discord_bot``. Never raises.
    """
    generic = f"Discord user @{username}" if username else "a Discord user"
    if not discord_user_id:
        return None, generic

    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import DiscordAccountLink, User  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(DiscordAccountLink.ps_user_id).where(
                    col(DiscordAccountLink.discord_user_id) == discord_user_id
                )
            )
            ps_user_id = result.first()
            if ps_user_id:
                result = await db.exec(select(User.github_login).where(col(User.id) == ps_user_id))
                login = result.first()
                return ps_user_id, f"@{login}" if login else ps_user_id
    except Exception:
        logger.warning(
            "discord router: identity lookup failed discord_user=%s", discord_user_id, exc_info=True
        )
        return None, generic

    if is_bot:
        try:
            from discord.bot_users import ensure_bot_user  # noqa: PLC0415

            ps_user_id = await ensure_bot_user(discord_user_id, username, guild_pk, channel_id)
            return ps_user_id, f"🤖 {username}" if username else f"🤖 {discord_user_id}"
        except Exception:
            logger.warning(
                "discord router: bot auto-provisioning failed discord_user=%s",
                discord_user_id,
                exc_info=True,
            )

    return None, generic


def _is_authorized(message: dict) -> bool:
    return is_member_authorized(message.get("member"))


async def _task_state_row(task_id: str) -> tuple[str, str | None, str | None] | None:
    """Return ``(state, phase, worker_id)`` for *task_id*, or None if not found. Never raises."""
    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import Task  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(col(Task.state), col(Task.phase), col(Task.worker_id)).where(
                    col(Task.id) == task_id
                )
            )
            return result.first()
    except Exception:
        logger.warning("discord router: task state lookup failed task=%s", task_id, exc_info=True)
        return None


async def _auto_route_task_reply(
    guild_slug: str, task_id: str, instructions: str, *, user_id: str | None
) -> bool:
    """Route a task-bound thread reply straight to redirect_task/send_followup (#959),
    bypassing the Foreman AI — see the module docstring.

    Returns True only after successful dispatch. Missing tasks, unsupported states,
    and failed/empty tool results fall back to normal Foreman chat so the user gets
    an explanation or recovery rather than a silently swallowed reply.
    """
    row = await _task_state_row(task_id)
    if row is None:
        return False
    state, phase, worker_id = row

    if state == "working":
        tool_name = "redirect_task"
    elif state in _FOLLOWUP_STATES:
        tool_name = "send_followup"
    else:
        return False

    from foreman.tools import exec_tools  # noqa: PLC0415

    tool_use = SimpleNamespace(
        id=f"discord-auto-route:{task_id}",
        name=tool_name,
        input={"task_id": task_id, "instructions": instructions},
    )
    results = await exec_tools(guild_slug, [tool_use], user_id=user_id)
    result = results[0] if results else {}
    logger.info(
        "discord router: auto-routed thread reply task=%s state=%s phase=%s worker=%s "
        "action=%s error=%s result=%r",
        task_id,
        state,
        phase,
        worker_id,
        tool_name,
        result.get("is_error", False),
        result.get("content"),
    )
    return bool(results) and not result.get("is_error", False)


async def _resolve_user_guild_slugs(ps_user_id: str) -> list[str]:
    """Return every Pioneer Square guild slug *ps_user_id* is a member of.

    Ordered most-recently-created first — the closest available proxy for
    "most relevant," since there is no per-user "last active project" field
    to prefer instead (see ``routes/guilds.py:list_guilds``, which orders the
    same way for the same reason). Never raises.
    """
    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import Guild, GuildMember  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(Guild.slug)
                .join(GuildMember, col(GuildMember.guild_id) == col(Guild.id))
                .where(col(GuildMember.user_id) == ps_user_id)
                .order_by(col(Guild.created_at).desc())
            )
            return [slug for slug in result.all() if slug]
    except Exception:
        logger.warning(
            "discord router: accessible-guilds lookup failed user=%s", ps_user_id, exc_info=True
        )
        return []


def _default_guild_slug() -> str | None:
    """Return this instance's default guild slug (``GUILD_ID``), or None.

    A last resort, not a preference: it applies only where an inbound event
    carries no project of its own to resolve from — a bot @-mention in a DM,
    or in a Discord server wired to nothing. Anywhere a channel or server
    binding exists, that binding wins, so a multi-project server is never
    funnelled into the instance default.

    Shared with the ``foreman`` service, which reads the same var to pick the
    single guild it manages; the backend must be passed it explicitly in
    ``docker-compose.yml`` (it is not inherited).
    """
    return os.environ.get("GUILD_ID") or None


async def resolve_guild_slug(
    channel_id: str | None, discord_guild_id: str | None = None
) -> str | None:
    """Return the Pioneer Square guild a Discord interaction targets, or None.

    The same narrowing the inbound chat path applies, in the same order —
    most specific context first, instance default last:

        1. the channel/thread it came from, if bound (``resolve_session``)
        2. any project the Discord *server* is wired to, newest first
        3. this instance's default guild (``GUILD_ID``)

    Exists so slash commands resolve their target the way a bot @-mention
    does, instead of being pinned to a single env var: ``/ps status`` typed in
    a channel wired to a project should report on *that* project. Never raises
    — each step is individually fault-tolerant, so a lookup failure degrades
    to the next step rather than failing the command.
    """
    if channel_id:
        session = await resolve_session(str(channel_id))
        if session:
            return session[0]
    if discord_guild_id:
        bound = await _resolve_discord_guild_slugs(str(discord_guild_id))
        if bound:
            return bound[0]
    return _default_guild_slug()


async def _resolve_discord_guild_slugs(discord_guild_id: str) -> list[str]:
    """Return every Pioneer Square guild slug bound to *any* channel of the
    Discord server *discord_guild_id*, most-recently-created first.

    A Discord server can bind different channels to different projects (that
    is the whole point of ``/join-channel``), so this is a list rather than a
    single answer. It exists to give the author-scoped fallback some local
    context: a mention typed in an unbound channel of a server that clearly
    belongs to one or two projects should prefer those over whatever the
    author happened to create most recently. Never raises.
    """
    try:
        from database import AsyncSessionLocal  # noqa: PLC0415
        from models import DiscordChannelGuild, Guild  # noqa: PLC0415
        from sqlmodel import col, select  # noqa: PLC0415

        async with AsyncSessionLocal() as db:
            result = await db.exec(
                select(Guild.slug)
                .join(DiscordChannelGuild, col(DiscordChannelGuild.ps_guild_id) == col(Guild.slug))
                .where(col(DiscordChannelGuild.discord_guild_id) == discord_guild_id)
                .order_by(col(Guild.created_at).desc())
            )
            # A server can bind several channels to the same project, so dedupe
            # here rather than with SELECT DISTINCT — Postgres would then demand
            # the ORDER BY column in the select list.
            slugs: list[str] = []
            for slug in result.all():
                if slug and slug not in slugs:
                    slugs.append(slug)
            return slugs
    except Exception:
        logger.warning(
            "discord router: server-bound guild lookup failed discord_guild=%s",
            discord_guild_id,
            exc_info=True,
        )
        return []


async def _dispatch_author_scoped(message: dict, content: str, reply_channel_id: str) -> None:
    """Route an @-mention that landed somewhere with no channel binding —
    a DM, or a channel never wired via ``/join-channel`` — by *author*
    rather than by channel.

    Every other inbound path resolves a Foreman session from the *channel*
    a message landed in (see ``resolve_session``). This one can't, so it
    falls back to the author's own projects. The author has to resolve to a
    Pioneer Square user (``_resolve_identity``) with at least one accessible
    project (``_resolve_user_guild_slugs``) — an author that fails either
    check has nowhere well-defined to route to and is silently ignored, same
    as an unresolvable channel elsewhere in this module.

    A *bot* author resolves by being auto-provisioned rather than by having
    linked an account, exactly as on the channel-scoped path — see the
    ``guild_pk`` note below for where its parent comes from. Dropping the
    ``is_bot`` flag here is what made bot @-mentions from unwired channels
    resolve to nobody and get ignored (they reach this path at all only since
    the bot-mention bypass in #969).

    Candidates are the author's accessible projects, but ones bound to the
    Discord server the mention came from are preferred: a mention typed in an
    unbound channel of a server whose other channels are wired to a project
    almost certainly concerns that project, not whatever the author created
    most recently elsewhere. Projects the author cannot access are never
    considered, even when bound to this server, so this can only narrow the
    author's own list — never widen it. A DM (no ``guild_id``), or a server
    with no bindings the author can reach, keeps the plain author ordering.

    Whichever list survives, the most recently created project is used as the
    trigger target (a single Foreman trigger is inherently scoped to one
    project — see ``foreman.triggers.trigger_foreman``), with the rest listed in the forwarded
    message so the Foreman can answer with context spanning all of them
    rather than just the one it's replying from. Never raises.
    """
    author = message.get("author") or {}
    discord_guild_id = message.get("guild_id")
    # Resolved before the identity lookup, not after, because an unlinked *bot*
    # author gets provisioned during that lookup and needs a guild to parent
    # into. Unlike the channel-scoped path there is no binding to read it from,
    # so the server's own bindings stand in: the most-recently-created project
    # the mention's Discord server is wired to, falling back to the instance
    # default only when the server is wired to nothing (or it's a DM). Humans
    # are unaffected either way — guild_pk is read only when provisioning a bot.
    bound = await _resolve_discord_guild_slugs(str(discord_guild_id)) if discord_guild_id else []
    provision_slug = bound[0] if bound else _default_guild_slug()
    ps_user_id, label = await _resolve_identity(
        author.get("id"),
        author.get("username"),
        is_bot=bool(author.get("bot")),
        guild_pk=await _guild_pk_for_slug(provision_slug) if provision_slug else None,
        channel_id=reply_channel_id,
    )
    if not ps_user_id:
        logger.info(
            "discord inbound: stage=ignored message=%s channel=%s reason=unlinked_author "
            "discord_user=%s",
            message.get("id"),
            reply_channel_id,
            author.get("id"),
        )
        return

    guild_slugs = await _resolve_user_guild_slugs(ps_user_id)
    if not guild_slugs:
        logger.info(
            "discord inbound: stage=ignored message=%s channel=%s reason=no_accessible_projects "
            "user=%s",
            message.get("id"),
            reply_channel_id,
            ps_user_id,
        )
        return

    if discord_guild_id:
        # Intersect rather than replace: server bindings narrow the choice,
        # but must never route someone into a project they aren't a member of.
        accessible = set(guild_slugs)
        preferred = [slug for slug in bound if slug in accessible]
        if preferred:
            logger.info(
                "discord router: scoping mention to discord_guild=%s projects=%s "
                "(author also has: %s)",
                discord_guild_id,
                ",".join(preferred),
                ",".join(s for s in guild_slugs if s not in set(preferred)) or "none",
            )
            guild_slugs = preferred

    guild_slug, *other_projects = guild_slugs
    context_note = f" (also has access to: {', '.join(other_projects)})" if other_projects else ""
    human_message = (
        f"[discord-mention] project={guild_slug}{context_note}\n[Discord] {label}: {content}"
    )

    await _forward_to_foreman(
        guild_slug,
        content,
        human_message,
        ps_user_id=ps_user_id,
        task_id=None,
        reply_channel_id=reply_channel_id,
        author=author,
        task_name=f"foreman.discord-mention:{guild_slug}",
        discord_message_id=message.get("id"),
    )


async def _dispatch_channel_scoped(
    message: dict, content: str, session: tuple[str, str | None], reply_channel_id: str
) -> None:
    """Route a message whose channel/thread resolved to a Foreman session.

    Unlike ``_dispatch_author_scoped`` this does not require the author to
    have linked an account — the channel binding already establishes which
    project the message belongs to, so an unlinked human is forwarded as a
    generic "a Discord user" and a bot author is auto-provisioned its own
    ``users`` row. Never raises.
    """
    guild_slug, task_id = session
    author = message.get("author") or {}
    guild_pk = await _guild_pk_for_slug(guild_slug)
    ps_user_id, label = await _resolve_identity(
        author.get("id"),
        author.get("username"),
        is_bot=bool(author.get("bot")),
        guild_pk=guild_pk,
        channel_id=reply_channel_id,
    )
    discord_line = f"[Discord] {label}: {content}"
    # A resolved task_id means this message landed in a thread already bound to a task
    # (an "issue" or "task_stream" subject binding) — tag it so the Foreman can route
    # straight to redirect_task/send_followup without a lookup, mirroring [github-event].
    human_message = (
        f"[discord-thread-reply] task_id={task_id}\n{discord_line}" if task_id else discord_line
    )

    await _forward_to_foreman(
        guild_slug,
        content,
        human_message,
        ps_user_id=ps_user_id,
        task_id=task_id,
        reply_channel_id=reply_channel_id,
        author=author,
        task_name=f"foreman.discord-chat:{guild_slug}",
        discord_message_id=message.get("id"),
    )


async def _forward_to_foreman(
    guild_slug: str,
    content: str,
    human_message: str,
    *,
    ps_user_id: str | None,
    task_id: str | None,
    reply_channel_id: str,
    task_name: str,
    author: dict | None = None,
    discord_message_id: str | None = None,
) -> None:
    """Persist the inbound message, then trigger the Foreman for *guild_slug*.

    Shared tail of both dispatch paths. Persistence is best-effort: a failure
    there must not stop the message from reaching the Foreman. A task-bound
    reply (``task_id`` set) is first offered to ``_auto_route_task_reply``
    (#959) — if the task's state auto-routes, the message is handled straight
    away and never reaches the Foreman at all.

    ``_persist_inbound_message``'s resolved ``conversation_id`` is passed
    straight through to ``trigger_foreman`` rather than left for
    ``run_foreman_ai`` to re-derive from ``(guild_id, user_id)``: that generic
    fallback picks the user's *most recently updated* Conversation, which can
    disagree with the specific Conversation this message was just persisted
    under — e.g. a reply reactivating an older Discord-thread-bound
    Conversation while a newer, unrelated one exists for the same user (see
    ``foreman.conversation_service.ensure_conversation``). Without pinning it
    here, the Foreman's reply would silently land in the wrong Conversation, unlike
    ``routes/conversations.py``'s ``post_conversation_message``, which already
    pins its own already-known ``conversation_id`` for exactly this reason.
    """
    conversation_id: int | None = None
    logger.info(
        "discord inbound: stage=persisting message=%s channel=%s guild=%s task=%s",
        discord_message_id,
        reply_channel_id,
        guild_slug,
        task_id,
    )
    try:
        conversation_id = await _persist_inbound_message(
            guild_slug,
            content,
            user_id=ps_user_id,
            task_id=task_id,
            discord_thread_id=reply_channel_id,
            author=author,
        )
        logger.info(
            "discord inbound: stage=persistence_complete message=%s channel=%s conversation=%s",
            discord_message_id,
            reply_channel_id,
            conversation_id,
        )
    except Exception:
        logger.warning(
            "discord inbound: stage=persistence_failed message=%s channel=%s guild=%s — "
            "forwarding to Foreman anyway",
            discord_message_id,
            reply_channel_id,
            guild_slug,
            exc_info=True,
        )

    if task_id:
        if await _auto_route_task_reply(guild_slug, task_id, content, user_id=ps_user_id):
            logger.info(
                "discord inbound: stage=task_routed message=%s channel=%s task=%s conversation=%s",
                discord_message_id,
                reply_channel_id,
                task_id,
                conversation_id,
            )
            return
        human_message += (
            "\n[Direct task routing did not complete. Inspect the task/worker state before "
            "retrying a mutation: a failed dispatch may have partially applied.]"
        )

    from foreman.runner import reset_foreman_poll  # noqa: PLC0415

    await triggers.trigger_foreman(
        guild_slug,
        "chat",
        human_message,
        user_id=ps_user_id,
        task_id=task_id,
        conversation_id=conversation_id,
        task_name=task_name,
        reply_channel_id=reply_channel_id,
    )
    logger.info(
        "discord inbound: stage=foreman_triggered message=%s channel=%s guild=%s conversation=%s",
        discord_message_id,
        reply_channel_id,
        guild_slug,
        conversation_id,
    )
    reset_foreman_poll(guild_slug)


async def route_inbound_message(message: dict) -> bool:
    """Route one inbound Discord ``MESSAGE_CREATE`` payload to the Foreman AI.

    Never raises — this runs in a background consumer loop with no caller to
    propagate errors to. Returns True on success, False if routing failed
    (already logged), so the consumer loop can back off.
    """
    logger.info(
        "discord inbound: stage=routing message=%s channel=%s",
        message.get("id"),
        message.get("channel_id"),
    )
    try:
        await _route_inbound_message(message)
        return True
    except Exception:
        logger.warning(
            "discord inbound: stage=failed message=%s channel=%s",
            message.get("id"),
            message.get("channel_id"),
            exc_info=True,
        )
        return False


async def _route_inbound_message(message: dict) -> None:
    message_id = message.get("id")
    channel_id = message.get("channel_id")
    content = (message.get("content") or "").strip()
    if not content or not channel_id:
        logger.info(
            "discord inbound: stage=ignored message=%s channel=%s reason=%s",
            message_id,
            channel_id,
            "empty_content" if not content else "missing_channel",
        )
        return

    # An @-mention of the bot user or the foreman role always gets a response;
    # strip both tokens so the Foreman sees only what was actually asked.
    mentioned = mentions_bot_user(message) or mentions_foreman_role(message)
    if mentioned:
        content = strip_bot_user_mention(strip_foreman_role_mention(content))
        if not content:
            logger.info(
                "discord inbound: stage=ignored message=%s channel=%s reason=empty_mention",
                message_id,
                channel_id,
            )
            return

    if not _is_authorized(message):
        logger.info(
            "discord inbound: stage=ignored message=%s channel=%s reason=unauthorized",
            message_id,
            channel_id,
        )
        return

    # Channel scoping wins when it resolves: a mention in a bound channel or
    # task thread is chat about *that* project/task. Only an unresolvable
    # channel (a DM, or one never wired) falls back to the author's projects,
    # and only for an explicit mention.
    session = await resolve_session(channel_id)
    if session is not None:
        logger.info(
            "discord inbound: stage=resolved message=%s channel=%s guild=%s task=%s",
            message_id,
            channel_id,
            *session,
        )
        await _dispatch_channel_scoped(message, content, session, channel_id)
    elif mentioned:
        logger.info(
            "discord inbound: stage=author_scoped message=%s channel=%s",
            message_id,
            channel_id,
        )
        await _dispatch_author_scoped(message, content, channel_id)
    else:
        logger.info(
            "discord inbound: stage=ignored message=%s channel=%s reason=unresolved_channel",
            message_id,
            channel_id,
        )


async def _persist_inbound_message(
    guild_slug: str,
    content: str,
    *,
    user_id: str | None,
    task_id: str | None,
    discord_thread_id: str | None = None,
    author: dict | None = None,
) -> int | None:
    """Write the inbound Discord message to the ``messages`` table and
    broadcast it over WS so the frontend chat panel shows it live, tagged
    ``source="discord"``. Best-effort — a failure here must not stop the
    message from reaching the Foreman, so the caller wraps this call in its
    own try/except and forwards to ``foreman.triggers.trigger_foreman`` regardless.

    Returns the resolved ``conversation_id`` (or ``None``) so the caller
    (``_forward_to_foreman``) can pin the Foreman run to the exact same
    Conversation this message was just stamped with, instead of letting
    ``run_foreman_ai`` re-derive one from scratch — see
    ``_forward_to_foreman``'s docstring for why that matters.

    *discord_thread_id* is the Discord channel the message actually landed in
    (``reply_channel_id`` at the call site) — when it's already bound to a
    ``Conversation`` (issue #1278: ``Conversation.discord_thread_id`` is the
    source of truth for that binding), the message is a reply within that
    conversation's own Discord thread, so it's attributed straight to that
    conversation, reactivating it first if it had gone idle/archived. This
    matters whenever the two would otherwise disagree — e.g. a reply posted
    into a thread that Foreman's idle sweep already archived, which
    ``ensure_conversation_thread`` (an *active*-thread-only lookup) would
    otherwise silently fork a brand new Discord thread for instead of
    continuing this one.

    Otherwise (issue #1296) this is a *top-level* message — not a reply
    within any existing Discord thread/conversation — so it always starts a
    brand-new ``Conversation`` (``ensure_conversation_thread(..., force_new=True)``)
    rather than defaulting into whatever conversation happens to already be
    active for *user_id*.
    """
    from auth_deps import get_guild_pk  # noqa: PLC0415
    from database import AsyncSessionLocal  # noqa: PLC0415
    from events import broadcast_msg  # noqa: PLC0415
    from foreman.conversation_service import (  # noqa: PLC0415
        ensure_conversation,
        get_conversation_by_discord_thread_id,
        reactivate_conversation,
        resolve_conversation_id,
    )
    from message_authors import discord_author  # noqa: PLC0415
    from models import Message  # noqa: PLC0415
    from ws_types import ChatMsg  # noqa: PLC0415

    # The Discord author's own name/avatar (#1492), stored in meta so history
    # shows the Discord identity rather than the linked GitHub one.
    author_fields = discord_author(author) if author else {}
    created_at = datetime.now(UTC)
    conversation_id: int | None = None
    async with AsyncSessionLocal() as db:
        guild_pk = await get_guild_pk(db, guild_slug)
        if guild_pk is None:
            return None

        try:
            # The Discord thread binding is authoritative and needs no
            # author: a reply inside a Conversation's own thread belongs to
            # that Conversation whether the author is a linked human, an
            # auto-provisioned bot, or (if provisioning failed) nobody.
            conversation = (
                await get_conversation_by_discord_thread_id(db, guild_pk, discord_thread_id)
                if discord_thread_id
                else None
            )
            if conversation is not None:
                await reactivate_conversation(db, conversation)
                conversation_id = conversation.id
            elif task_id:
                conversation_id = await resolve_conversation_id(
                    db, guild_pk, task_id=task_id, user_id=user_id
                )
            elif user_id:
                # Issue #1296: a top-level message (posted directly in a
                # wired channel/DM, or an @-mention in an unbound channel)
                # always starts a brand-new Conversation rather than
                # silently continuing whatever is active for this user.
                new_conversation = await ensure_conversation(
                    guild_slug, user_id, content, force_new=True
                )
                conversation_id = new_conversation.id if new_conversation else None
            else:
                logger.warning(
                    "discord router: message in channel=%s has no conversation binding and "
                    "no resolved author — persisting without a conversation guild=%s",
                    discord_thread_id,
                    guild_slug,
                )
        except Exception:
            logger.warning(
                "discord router: failed to resolve conversation guild=%s task=%s",
                guild_slug,
                task_id,
                exc_info=True,
            )

        db.add(
            Message(
                guild_id=guild_pk,
                from_agent="user",
                to_agent="foreman",
                content=content,
                message_type="chat",
                created_at=created_at,
                user_id=user_id,
                task_id=task_id,
                conversation_id=conversation_id,
                source="discord",
                meta=json.dumps(author_fields) if author_fields else None,
            )
        )
        await db.commit()

    await broadcast_msg(
        guild_slug,
        ChatMsg(
            from_="user",
            to="foreman",
            content=content,
            createdAt=created_at.isoformat(),
            userId=user_id,
            taskId=task_id,
            conversationId=conversation_id,
            source="discord",
            **author_fields,
        ),
    )

    return conversation_id


async def _consume_forever(queue: asyncio.Queue) -> None:
    """Pull inbound messages off *queue* and route them, forever.

    Yields to the event loop after every message, and backs off briefly on a
    routing failure so a fast-failing broken message can't spin in a tight
    loop and starve other tasks.
    """
    logger.info("discord inbound: stage=consumer_started queue_size=%s", queue.qsize())
    while True:
        message = await queue.get()
        logger.info(
            "discord inbound: stage=dequeued message=%s channel=%s queue_size=%s",
            message.get("id"),
            message.get("channel_id"),
            queue.qsize(),
        )
        ok = await route_inbound_message(message)
        await asyncio.sleep(0 if ok else 1)


_router_task: asyncio.Task | None = None


def start_router() -> asyncio.Task | None:
    """Start the queue-consumer task, spawned via ``util.tasks.spawn``.

    No-op (returns None) unless the Gateway itself would start — there is
    nothing to consume otherwise. Safe to call more than once — returns the
    existing task if one is already running.
    """
    global _router_task
    from discord.gateway import _bot_token, _gateway_enabled  # noqa: PLC0415

    if not _gateway_enabled() or not _bot_token():
        return None
    if _router_task is not None and not _router_task.done():
        return _router_task

    from util.tasks import spawn  # noqa: PLC0415

    _router_task = spawn(_consume_forever(gateway_message_queue), name="discord-router")
    return _router_task


async def stop_router() -> None:
    """Cancel the running consumer task, if any, and wait for it to unwind."""
    global _router_task
    if _router_task is None:
        return
    _router_task.cancel()
    try:
        await _router_task
    except (asyncio.CancelledError, Exception):
        pass
    _router_task = None
