"""Foreman trigger dispatch and message-formatting policy.

Centralizes what used to be ``ws_handlers._trigger_foreman`` — the single
entry point every worker/websocket/Discord/A2A event goes through to hand a
message to the embedded Foreman runner — plus the per-event message builders
that were duplicated as inline f-string blocks across ``ws_handlers.py``,
``discord/router.py``, ``routes/a2a.py``, ``routes/websocket.py``, and
``routes/tasks.py``. Those blocks hard-coded Foreman tool names
(``send_followup``, ``finalize_task``, ...) and policy ("DO NOT call
finalize_task now", ...); keeping them here means that policy only needs to
change in one place.

``event`` mirrors the trigger-type vocabulary: ``chat``, ``task-complete``,
``followup-done``, ``needs-input``, ``task-rejected``, ``task-error``,
``worker-online``, ``worker-offline``, ``periodic-check``, ``user-followup``.
See ``foreman.classify`` for the human/automated split.

Note: ``foreman.runner`` cannot import this module at load time —
``trigger_foreman`` needs ``run_foreman_ai`` from ``foreman.runner``, so the
dependency only runs one way (this module depends on ``foreman.runner``, never
the reverse). ``foreman/runner.py``'s own periodic-check trigger (inside
``_poll_loop``) calls ``run_foreman_ai`` directly instead of going through
``trigger_foreman`` for this reason — periodic-check is never a
human-originated event (see ``foreman.classify.is_human_event``), so it never
needs the conversation-ensure side effect ``trigger_foreman`` provides, and
importing this module back into ``foreman.runner`` would recreate the very
cycle this module exists to break.
"""

from __future__ import annotations

import database
from auth_deps import ensure_membership
from foreman.classify import is_human_event
from foreman.conversation_service import ensure_conversation
from foreman.execution_scope import resolve_execution_scope, scope_routing_enabled
from foreman.runner import run_foreman_ai
from models import Conversation, Guild
from sqlmodel import col, select
from util.tasks import spawn

# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


async def trigger_foreman(
    guild_id: str,
    event: str,
    human_message: str,
    *,
    user_id: str | None = None,
    task_id: str | None = None,
    conversation_id: int | None = None,
    task_name: str = "foreman.unknown",
    reply_channel_id: str | None = None,
    skip_conversation_ensure: bool = False,
) -> None:
    """Dispatch a trigger into the embedded Foreman runner.

    The standalone process no longer receives trigger events. It is only an API
    proxy used by ``backend.foreman.runner`` at the LLM-call boundary.

    ``reply_channel_id`` pins the Discord destination for this run's narration
    to a specific channel — set by ``discord/router.py`` so a reply to an
    @-mention lands back where it was asked. None (every other caller) keeps
    the default routing in ``discord_notifier.notify_foreman_chat``.

    ``skip_conversation_ensure`` lets a caller that already resolved/created the
    conversation for this message skip the redundant
    ``ensure_conversation`` round-trip below — ``ws_handlers.handle_chat``
    does this, since it already ensures the conversation (and stamps
    ``Message.conversation_id``) before this dispatcher ever runs.

    ``conversation_id`` pins the run to a specific, already-known
    :class:`Conversation` (#1297's conversation-scoped message endpoint,
    where the caller resolved the conversation from the URL, not from
    ``(guild_id, user_id)``). It implies ``skip_conversation_ensure`` — the
    caller's conversation already exists, so ``ensure_conversation``'s
    get-or-create-by-user lookup would be redundant at best and could
    resolve a *different* conversation for a user with more than one
    (#1296) at worst.
    """
    scoped = scope_routing_enabled()
    if not scoped and event in {"worker-online", "worker-offline"} and conversation_id is None:
        async with database.AsyncSessionLocal() as db:
            conversations = (
                await db.exec(
                    select(Conversation.id, Conversation.user_id)
                    .join(Guild, Guild.id == Conversation.guild_id)
                    .where(
                        Guild.slug == guild_id,
                        col(Guild.deleted_at).is_(None),
                        Conversation.status == "active",
                    )
                )
            ).all()
        for cid, owner in conversations:
            await trigger_foreman(
                guild_id,
                event,
                human_message,
                user_id=owner,
                conversation_id=cid,
                task_name=f"{task_name}:conversation:{cid}",
            )
        return

    # See foreman.classify for the human/automated event classification shared
    # with routes.tasks.create_task_followup's REST follow-up path.
    is_human = is_human_event(event)
    if scoped and is_human:
        if not user_id:
            raise ValueError("Foreman human request needs an authenticated actor")
        async with database.AsyncSessionLocal() as db:
            await ensure_membership(db, guild_id, user_id)

    # Foreman-owned conversation lifecycle (#1167): a brand-new human message with
    # no task_id yet is the start (or continuation) of a conversation — the
    # Foreman creates/reuses that conversation here, as a side
    # effect of handling the message, never something Discord or the
    # frontend originates. Worker-driven events (task-complete, etc.) already
    # carry an existing task_id whose conversation was stamped at task-creation
    # time (see foreman.tools' create_task/assign_task), so nothing to do here.
    if (
        is_human
        and task_id is None
        and conversation_id is None
        and user_id
        and not skip_conversation_ensure
    ):
        conversation = await ensure_conversation(
            guild_id, user_id, human_message, **({"force_new": True} if scoped else {})
        )
        if scoped:
            if conversation is None:
                raise ValueError("Unable to bind Foreman request to a conversation")
            conversation_id = conversation.id

    if scoped:
        scope = await resolve_execution_scope(
            guild_id,
            conversation_id=conversation_id,
            task_id=task_id,
            user_id=user_id,
            is_human=is_human,
            trigger=event,
        )
        conversation_id = scope.conversation_id

    spawn(
        run_foreman_ai(
            guild_id,
            human_message,
            user_id=user_id,
            task_id=task_id,
            is_human=is_human,
            reply_channel_id=reply_channel_id,
            trigger=event,
            conversation_id=conversation_id,
        ),
        name=task_name,
    )


# ---------------------------------------------------------------------------
# Shared text helpers
# ---------------------------------------------------------------------------


def format_last_output(text: str, max_chars: int = 4000) -> str:
    """Truncate worker output before it's embedded in a Foreman trigger message.

    Foreman messages are delivered over the WebSocket and fed into the LLM's
    context, so we still cap length — just far more generously than the old
    200-char slice, which was cutting off Discord message content.
    """
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "... [truncated]"


def format_queued_followup(index: int, payload: dict) -> str:
    """Render one queued pending-followup payload for a foreman trigger message.

    Includes tool/model/provider overrides (when present) so the foreman can
    reissue an equivalent send_followup call instead of losing the override.
    """
    overrides = ", ".join(
        f"{key}={payload[key]}" for key in ("tool", "model", "provider") if payload.get(key)
    )
    suffix = f" [{overrides}]" if overrides else ""
    return f"  {index + 1}. {payload.get('instructions', '')}{suffix}"


# ---------------------------------------------------------------------------
# Trigger message builders
# ---------------------------------------------------------------------------


def format_worker_online_message(
    worker_id: str,
    repos: list[str],
    tools: list[str],
    agent_count: int,
    provider: str | None,
    models: dict | None,
) -> str:
    repos_str = ",".join(repos) if repos else ""
    tools_str = ",".join(tools) if tools else ""
    tools_suffix = f" tools={tools_str}" if tools_str else ""
    provider_suffix = f" provider={provider}" if provider else ""
    model_suffix = ""
    if isinstance(models, dict) and models:
        counts = {
            tool_name: len(rows) for tool_name, rows in models.items() if isinstance(rows, list)
        }
        if counts:
            model_suffix = " models=" + ",".join(f"{k}:{v}" for k, v in sorted(counts.items()))
    message = (
        f"[worker-online] worker_id={worker_id} repos={repos_str} agent_count={agent_count}"
        f"{tools_suffix}{provider_suffix}{model_suffix}"
    )
    return message


def format_worker_offline_message(worker_id: str, reason: str) -> str:
    return f"[worker-offline] worker_id={worker_id} reason={reason}"


def format_worker_offline_batch_message(worker_ids: list[str]) -> str:
    """Batch variant used when several workers drop off a socket at once.

    Collapsed into a single trigger so a simultaneous mass-disconnect doesn't
    stampede the foreman with N concurrent embedded-foreman runs.
    """
    return "\n".join(
        f"[worker-offline] worker_id={wid} reason=disconnect" for wid in sorted(worker_ids)
    )


def format_task_rejected_message(worker_id: str, task_id: str, reason: str) -> str:
    return (
        f"[task-rejected] Worker {worker_id} rejected task {task_id}: {reason}. "
        "The task was returned to pending/unassigned. Pick another idle worker or spawn one."
    )


def format_task_error_message(
    worker_id: str,
    task_id: str,
    *,
    queued_payloads: list[dict],
    stop_reason: str = "",
    last_text: str = "",
) -> str:
    if queued_payloads:
        queued_summary = "\n".join(
            format_queued_followup(i, p) for i, p in enumerate(queued_payloads)
        )
        return (
            f"[task-error] Worker {worker_id} reported task {task_id} as errored. "
            f"While the task was locked, {len(queued_payloads)} follow-up request(s) were queued:\n"
            f"{queued_summary}\n"
            "The queued follow-ups were NOT dispatched because the task errored. "
            "Decide: call send_followup to retry, or call finalize_task with "
            "outcome='failed' to mark it failed."
        )
    detail = f" Stop reason: {stop_reason}." if stop_reason else ""
    if last_text:
        detail += f' Last output: "{format_last_output(last_text)}"'
    return (
        f"[task-error] Worker {worker_id} reported task {task_id} as errored.{detail} "
        "Decide: call send_followup to retry the task, or call finalize_task with "
        "outcome='failed' to mark it failed."
    )


def format_task_complete_message(
    worker_id: str,
    task_id: str,
    desc: str,
    branch: str,
    pr_url: str,
    stop_reason: str | None,
    last_text: str,
) -> str:
    pr_line = f" PR: {pr_url}." if pr_url else ""
    last_text_snippet = f' Last output: "{format_last_output(last_text)}".' if last_text else ""
    if pr_url:
        # PR exists: lifecycle is driven by GitHub webhooks, not the foreman.
        # The task will be auto-finalized on merge or auto-failed on close without merge.
        if stop_reason == "max_turns":
            return (
                f"[task-complete/max-turns] Worker {worker_id} task {task_id}: "
                f'"{desc[:80]}" — branch: {branch}.{pr_line} '
                f"The runner hit its max-turns limit before finishing. Partial work committed.{last_text_snippet} "
                "IMPORTANT: DO NOT call finalize_task — the task will be automatically "
                "marked done when the PR is merged or closed without merging, with the PR "
                "outcome recorded separately. Use send_followup to continue work on the same branch/worktree."
            )
        return (
            f"[task-complete] Worker {worker_id} finished task {task_id}: "
            f'"{desc[:80]}" — branch: {branch}.{pr_line} '
            "IMPORTANT: DO NOT call finalize_task now. The task will be automatically "
            "marked done when the PR is merged or closed without merging, with the PR "
            "outcome recorded separately. Only call send_followup if CI fails or reviewers "
            "request changes."
        )
    if stop_reason == "max_turns":
        return (
            f"[task-complete/max-turns] Worker {worker_id} task {task_id}: "
            f'"{desc[:80]}" — branch: {branch}. '
            f"The runner hit its max-turns limit and stopped before finishing. "
            f"Partial work has been committed and the branch pushed.{last_text_snippet} "
            "Call send_followup with a continuation prompt so the worker can resume on the "
            "same branch/worktree. Only call finalize_task if the partial work is sufficient "
            "or the task should be abandoned."
        )
    return (
        f"[task-complete] Worker {worker_id} finished task {task_id}: "
        f'"{desc[:80]}" — branch: {branch}. '
        "No PR was opened. Call send_followup for more work, or finalize_task to close "
        "this task (use outcome='failed' if the task did not succeed)."
    )


def format_followup_done_message(
    worker_id: str,
    task_id: str,
    *,
    stop_reason: str | None,
    last_text: str,
    queued_payloads: list[dict],
) -> str:
    if stop_reason == "max_turns":
        last_text_snippet = f' Last output: "{format_last_output(last_text)}".' if last_text else ""
        return (
            f"[followup-done/max-turns] Worker {worker_id} follow-up for task {task_id} "
            f"hit the runner's max-turns limit before finishing. Partial work committed.{last_text_snippet} "
            "Call send_followup with a continuation prompt to resume, or call finalize_task if "
            "the partial work is sufficient."
        )
    if queued_payloads:
        queued_summary = "\n".join(
            format_queued_followup(i, p) for i, p in enumerate(queued_payloads)
        )
        return (
            f"[followup-done] Worker {worker_id} completed a follow-up for task {task_id}. "
            f"While the task was locked, {len(queued_payloads)} follow-up request(s) were queued:\n"
            f"{queued_summary}\n"
            "Review the queued instructions and call send_followup with the relevant ones "
            "(or a combined version), or call finalize_task if the work is done."
        )
    return (
        f"[followup-done] Worker {worker_id} completed a follow-up for task {task_id}. "
        "Decide: call send_followup for more work, or call finalize_task to mark it done."
    )


def format_needs_input_message(
    worker_id: str, task_id: str, description: str, stop_reason: str, last_message: str
) -> str:
    return (
        f"Worker {worker_id} could not complete task {task_id} and needs your help.\n"
        f"Task: {description}\n"
        f"Stop reason: {stop_reason}" + (f"\nLast message: {last_message}" if last_message else "")
    )


def format_conversation_message(conversation_id: int, content: str) -> str:
    """Render a message posted through the conversation-scoped REST endpoint (#1297).

    Explicitly points the foreman at the ``## This conversation`` state-preamble
    block (see ``foreman.runner._load_conversation_context``), which lists this
    conversation's own tasks and GitHub events — the signal it needs to decide
    between ``send_followup`` on a running/awaiting-review task in this
    conversation versus replying directly with no tool call.
    """
    return (
        f"[conversation-message] conversation_id={conversation_id}: {content}\n"
        "Check the `## This conversation` section of your state for this conversation's "
        "tasks. If one is running or awaiting-review and this message concerns it, call "
        "send_followup on that task. Otherwise reply directly — no tool call needed."
    )


def format_user_followup_message(task_id: str, state: str, branch: str, instructions: str) -> str:
    branch_ctx = f" on branch `{branch}`" if branch else ""
    return (
        f"[user-followup] User requested follow-up on task {task_id}{branch_ctx} "
        f'(currently {state}): "{instructions}". '
        "Call send_followup to dispatch this work — it will pick the "
        "original worker if idle, otherwise any idle worker pulls the "
        "branch from GitHub."
    )
