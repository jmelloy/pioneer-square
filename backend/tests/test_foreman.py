"""Comprehensive tests for the foreman subsystem.

Covers:
1. Tool-call dispatching — each tool routes to the correct handler
2. Tool-call result handling — serialisation, error capture, edge cases
3. Foreman prompt building — dynamic context, primary_repo behaviour
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import database as database_module
import discord_notifier
from _test_config import TEST_DATABASE_URL  # noqa: E402
from auth_deps import get_guild_pk
from database import get_db
from foreman.constants import MAX_HISTORY_MESSAGES, MAX_TOOL_RESULT_CHARS
from foreman.message_utils import (
    _serialize_content,
    _summarize_task,
    prune_history,
    truncate_tool_result,
)
from foreman.prompt import FOREMAN_SYSTEM, build_state_preamble, build_system_prompt
from foreman.runner import (
    _fetch_online_workers,  # noqa: E402
    _load_history,
    _save_turn,
)
from foreman.tools import _spawn_discord_task_assigned, exec_tools, notify_discord_task_assigned
from helpers import (
    _sync_session,
    create_db,
    insert_agent,
    insert_guild,
    insert_member,
    insert_task,
    insert_worker,
)
from models import (  # noqa: E402
    Conversation,
    ForemanTurn,
    Guild,
    Lock,
    ModelCatalog,
    Task,
    TaskEvent,
    TaskLog,
    Worker,
    task_conversation_id,
)
from sqlalchemy import func, select, update  # noqa: E402
from sqlmodel import col  # noqa: E402

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_session(monkeypatch):
    """Provide the PostgreSQL test database for foreman tests.

    Truncates all tables before each test for isolation. The schema is
    already set up by the session-scoped _setup_schema fixture in conftest.py.
    """
    from helpers import truncate_all

    create_db(TEST_DATABASE_URL)
    truncate_all(TEST_DATABASE_URL)
    db_url = TEST_DATABASE_URL

    monkeypatch.setenv("DATABASE_URL", db_url)

    engine = create_async_engine(db_url, echo=False, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(database_module, "AsyncSessionLocal", session_factory)

    yield db_url


def _fake_tool_use(name: str, inputs: dict, tool_id: str = "tool-abc123") -> SimpleNamespace:
    """Build a minimal tool-use object that exec_tools expects."""
    return SimpleNamespace(name=name, input=inputs, id=tool_id)


def _extract_task_id(content: str) -> str:
    """Pull the t-XXXX task id out of a tool-result message, independent of the
    surrounding wording — a positional split()[1] silently breaks if the
    success-message phrasing changes."""
    match = re.search(r"\bt-\w+\b", content)
    assert match, f"no task id found in tool result: {content!r}"
    return match.group(0)


async def _seed_catalog(provider: str, model_ids: list[str]) -> None:
    now = datetime.now(UTC)
    async with database_module.AsyncSessionLocal() as db:
        for mid in model_ids:
            db.add(
                ModelCatalog(
                    provider=provider,
                    model_id=mid,
                    display_name=mid,
                    fetched_at=now,
                )
            )
        await db.commit()


def _insert_worker(db_url: str, guild_id: str, worker_id: str) -> None:
    insert_worker(db_url, guild_id, worker_id, state="idle")


def _insert_task(
    db_url: str,
    task_id: str,
    guild_id: str,
    worker_id: str,
    state: str = "awaiting-review",
    phase: str = "execute",
    issue_number: int | None = None,
    issue_repo: str | None = None,
    branch: str | None = "claude/test-branch-abc123",
) -> None:
    insert_task(
        db_url,
        guild_id,
        task_id,
        worker_id=worker_id,
        description="do the thing",
        state=state,
        phase=phase,
        tool="claude",
        branch=branch,
        issue_number=issue_number,
        issue_repo=issue_repo,
    )


def _insert_agent(
    db_url: str,
    guild_id: str,
    worker_id: str,
    agent_id: str = "a-test01",
    state: str = "idle",
) -> None:
    """Add a worker-attached agent (defaults to idle) so send_followup has a target."""
    insert_agent(db_url, guild_id, agent_id, worker_id=worker_id, state=state)


# ---------------------------------------------------------------------------
# 1. Prompt building
# ---------------------------------------------------------------------------


class TestBuildSystemPrompt:
    def test_contains_base_system_text(self):
        prompt = build_system_prompt("[]", "[]")
        assert "Foreman AI" in prompt
        assert "Pioneer Square" in prompt

    def test_contains_workers_block(self):
        workers = '[{"id": "w-abc", "state": "idle"}]'
        prompt = build_system_prompt(workers, "[]")
        assert workers in prompt
        assert "## Current workers" in prompt

    def test_contains_tasks_block(self):
        tasks = '[{"id": "t-xyz", "state": "done"}]'
        prompt = build_system_prompt("[]", tasks)
        assert tasks in prompt
        assert "## Recent tasks" in prompt

    def test_extra_context_included(self):
        prompt = build_system_prompt("[]", "[]", extra_context="Task t-001 just completed.")
        assert "## Context" in prompt
        assert "Task t-001 just completed." in prompt

    def test_extra_context_omitted_when_empty(self):
        prompt = build_system_prompt("[]", "[]", extra_context="")
        assert "## Context" not in prompt

    def test_primary_repo_included_when_set(self):
        prompt = build_system_prompt("[]", "[]", primary_repo="acme/backend")
        assert "acme/backend" in prompt
        assert "Check it first" in prompt

    def test_primary_repo_omitted_when_none(self):
        prompt = build_system_prompt("[]", "[]", primary_repo=None)
        assert "Check it first" not in prompt

    def test_primary_repo_omitted_when_empty_string(self):
        prompt = build_system_prompt("[]", "[]", primary_repo="")
        assert "Check it first" not in prompt

    def test_primary_repo_line_appears_before_workers(self):
        prompt = build_system_prompt("[]", "[]", primary_repo="org/repo")
        repo_pos = prompt.index("org/repo")
        workers_pos = prompt.index("## Current workers")
        assert repo_pos < workers_pos

    def test_prompt_structure_without_primary_repo(self):
        prompt = build_system_prompt('["w1"]', '["t1"]')
        assert prompt.startswith(FOREMAN_SYSTEM)

    def test_empty_workers_renders_no_workers_message(self):
        prompt = build_system_prompt("[]", "[]")
        assert "## Current workers" in prompt
        assert "No workers are currently online" in prompt
        # Should not render an empty JSON code block when there are no workers
        assert "```json\n[]\n```" not in prompt.split("## Recent tasks", 1)[0]

    def test_pretty_printed_empty_workers_renders_no_workers_message(self):
        # json.dumps([], indent=2) produces "[]" but be defensive about whitespace
        prompt = build_system_prompt("[\n]", "[]")
        assert "No workers are currently online" in prompt

    def test_non_empty_workers_renders_json_block(self):
        workers = '[{"id": "w-abc", "state": "online"}]'
        prompt = build_system_prompt(workers, "[]")
        assert workers in prompt
        assert "No workers are currently online" not in prompt

    def test_review_phase_dispatched_as_worker_task(self):
        """Prompt must describe full reviews as worker tasks (phase='review'), not foreman-only."""
        prompt = build_system_prompt("[]", "[]")
        # Worker-based review is the primary path
        assert "phase='review'" in prompt or 'phase="review"' in prompt
        assert "assign_task" in prompt
        # Standard worker review instructions must appear
        assert "gh pr review" in prompt
        assert "Do NOT commit" in prompt or "Do NOT open a new PR" in prompt

    def test_review_prompt_forbids_new_pr_from_review_task(self):
        """Prompt must explicitly instruct workers not to open a new PR for reviews."""
        prompt = build_system_prompt("[]", "[]")
        assert "Do NOT open a new PR" in prompt

    def test_review_prompt_no_blanket_never_assign_worker(self):
        """Old blanket 'NEVER assign a worker to review a PR' rule must be gone."""
        prompt = build_system_prompt("[]", "[]")
        assert "NEVER assign a worker to review a PR" not in prompt

    def test_review_pr_internal_described_as_fallback(self):
        """review_pr_internal must be positioned as shallow/fallback, not the primary path."""
        from foreman.prompt import FOREMAN_SYSTEM

        assert "shallow" in FOREMAN_SYSTEM or "fallback" in FOREMAN_SYSTEM

    def test_review_prompt_focuses_on_architecture_not_compile_checks(self):
        """Review tasks should challenge necessity/fit, not duplicate CI."""
        from foreman.prompt import FOREMAN_SYSTEM

        assert "Ask whether the code should exist at all" in FOREMAN_SYSTEM
        assert "fits the linked issue and epic" in FOREMAN_SYSTEM
        assert "implements behavior already available elsewhere" in FOREMAN_SYSTEM
        assert "Do not spend the\nreview proving the code compiles" in FOREMAN_SYSTEM

    def test_state_preamble_includes_fresh_current_time(self):
        """The dynamic <state> block must carry a per-turn UTC timestamp so the
        Foreman has a reliable "now" anchor for judging task staleness (#748)."""
        out = build_state_preamble("[]", "[]")
        assert "Current UTC time: " in out
        assert out.index("Current UTC time: ") < out.index("## Current workers")

    def test_current_time_not_in_cacheable_stable_system_text(self):
        """The dynamic timestamp line must never leak into the cached system
        prefix, or it would poison the prompt cache on every turn. (The prose
        that merely refers to the "Current UTC time" label is fine — it's
        static and doesn't change per turn.)"""
        assert "Current UTC time: " not in FOREMAN_SYSTEM

    def test_review_task_assign_requires_parent_task_id(self):
        """Prompt must instruct Foreman to pass parent_task_id when dispatching review sub-tasks."""
        from foreman.prompt import FOREMAN_SYSTEM

        assert "parent_task_id" in FOREMAN_SYSTEM

    def test_devready_pickup_has_no_issue_root_step(self):
        """phase='issue' root tasks are retired — the pickup flow must not instruct
        the foreman to create one anywhere in the prompt."""
        from foreman.prompt import FOREMAN_SYSTEM

        assert "phase='issue'" not in FOREMAN_SYSTEM
        assert 'phase="issue"' not in FOREMAN_SYSTEM

    def test_devready_pickup_passes_issue_linkage(self):
        """Pickup must instruct create_task + assign_task with issue linkage on both
        calls — that linkage is what groups the tasks and routes their Discord
        notifications now that there is no issue-root anchor task."""
        from foreman.prompt import FOREMAN_SYSTEM

        section_start = FOREMAN_SYSTEM.index("Periodic ps:ready issue pickup")
        section = FOREMAN_SYSTEM[section_start:]
        assert "issue_repo on both calls" in section


# ---------------------------------------------------------------------------
# 1b. _fetch_online_workers (filters workers by state=='online')
# ---------------------------------------------------------------------------


def _insert_worker_with_state(db_url: str, guild_id: str, worker_id: str, state: str) -> None:
    insert_worker(db_url, guild_id, worker_id, state=state)


class TestFetchOnlineWorkers:
    @pytest.mark.asyncio
    async def test_excludes_offline_workers(self, db_session):
        from foreman.runner import _fetch_online_workers

        guild_id = "g-fetch1"
        insert_guild(db_session, guild_id)
        _insert_worker_with_state(db_session, guild_id, "w-online1", "online")
        _insert_worker_with_state(db_session, guild_id, "w-offline1", "offline")
        _insert_worker_with_state(db_session, guild_id, "w-idle1", "idle")

        async with database_module.AsyncSessionLocal() as db:
            rows = await _fetch_online_workers(db, guild_id)

        ids = {row["id"] for row in rows}
        assert ids == {"w-online1"}

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_online_workers(self, db_session):
        from foreman.runner import _fetch_online_workers

        guild_id = "g-fetch2"
        insert_guild(db_session, guild_id)
        _insert_worker_with_state(db_session, guild_id, "w-offline2", "offline")

        async with database_module.AsyncSessionLocal() as db:
            rows = await _fetch_online_workers(db, guild_id)

        assert rows == []

    @pytest.mark.asyncio
    async def test_scopes_to_guild(self, db_session):
        from foreman.runner import _fetch_online_workers

        guild_a = "g-fetch3a"
        guild_b = "g-fetch3b"
        insert_guild(db_session, guild_a)
        insert_guild(db_session, guild_b)
        _insert_worker_with_state(db_session, guild_a, "w-a", "online")
        _insert_worker_with_state(db_session, guild_b, "w-b", "online")

        async with database_module.AsyncSessionLocal() as db:
            rows = await _fetch_online_workers(db, guild_a)

        assert {row["id"] for row in rows} == {"w-a"}


# ---------------------------------------------------------------------------
# 2. _serialize_content (runner helper)
# ---------------------------------------------------------------------------


class TestSerializeContent:
    def test_string_input(self):
        result = _serialize_content("hello")
        assert json.loads(result) == "hello"

    def test_list_of_dicts(self):
        blocks = [{"type": "text", "text": "hi"}, {"type": "tool_use", "id": "x"}]
        result = _serialize_content(blocks)
        assert json.loads(result) == blocks

    def test_list_with_sdk_object_model_dump(self):
        obj = MagicMock()
        obj.model_dump.return_value = {"type": "text", "text": "sdk block"}
        result = _serialize_content([obj])
        parsed = json.loads(result)
        assert parsed == [{"type": "text", "text": "sdk block"}]

    def test_list_with_object_lacking_model_dump(self):
        obj = SimpleNamespace(type="tool_use")
        result = _serialize_content([obj])
        parsed = json.loads(result)
        assert parsed[0]["type"] == "tool_use"

    def test_non_string_non_list_falls_back_to_str(self):
        result = _serialize_content(42)
        assert json.loads(result) == "42"

    def test_empty_list(self):
        result = _serialize_content([])
        assert json.loads(result) == []


# ---------------------------------------------------------------------------
# 3. Tool dispatching — correct handler invoked, result format
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("db_session")
class TestExecToolsDispatching:
    """Each tool name must route to the correct handler and return a tool_result block."""

    async def test_create_task_returns_task_id(self, db_session):
        insert_guild(db_session, "g-create")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-create",
                [_fake_tool_use("create_task", {"name": "My Task", "description": "Do something"})],
            )
        assert len(results) == 1
        r = results[0]
        assert r["type"] == "tool_result"
        assert r["tool_use_id"] == "tool-abc123"
        assert "t-" in r["content"]
        assert "My Task" in r["content"]

    async def test_create_task_default_phase_is_execute(self, db_session):
        insert_guild(db_session, "g-phase")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-phase", [_fake_tool_use("create_task", {"name": "Task", "description": "Work"})]
            )
        # Task row should have phase=execute (not specified → default)
        task_id = _extract_task_id(results[0]["content"])

        with _sync_session(db_session) as session:
            phase = session.scalar(select(col(Task.phase)).where(col(Task.id) == task_id))
        assert phase == "execute"

    async def test_create_task_stamps_user_id(self, db_session):
        """Tasks created via the foreman remember which user initiated them so
        worker callbacks can later route the conversation back to the right
        user thread instead of always falling through to the guild owner."""
        insert_guild(db_session, "g-stamp")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-stamp",
                [_fake_tool_use("create_task", {"name": "Owned", "description": "task"})],
                user_id="gh-user-42",
            )
        task_id = _extract_task_id(results[0]["content"])

        with _sync_session(db_session) as session:
            user_id = session.scalar(select(col(Task.user_id)).where(col(Task.id) == task_id))
        assert user_id == "gh-user-42"

    async def test_assign_task_new_stamps_user_id(self, db_session):
        insert_guild(db_session, "g-stamp-assign")
        _insert_worker(db_session, "g-stamp-assign", "w-stamp1")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-stamp-assign",
                [
                    _fake_tool_use(
                        "assign_task",
                        {"worker_id": "w-stamp1", "description": "do it"},
                    )
                ],
                user_id="gh-user-99",
            )
        # exec_tools returns "Task t-XXXXXX queued for w-stamp1." — extract the id.
        content = results[0]["content"]
        task_id = next(tok for tok in content.split() if tok.startswith("t-"))

        with _sync_session(db_session) as session:
            user_id = session.scalar(select(col(Task.user_id)).where(col(Task.id) == task_id))
        assert user_id == "gh-user-99"

    async def test_create_task_stamps_conversation_id(self, db_session):
        """A task created on behalf of a human user is routed back to that
        user's active Conversation (#1167/#1299) — Task.conversation_id is
        stamped and the legacy Task.thread_id is no longer written."""
        insert_guild(db_session, "g-thread-stamp")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-thread-stamp",
                [_fake_tool_use("create_task", {"name": "Threaded", "description": "task"})],
                user_id="gh-user-thread",
            )
        task_id = _extract_task_id(results[0]["content"])

        with _sync_session(db_session) as session:
            task = session.get(Task, task_id)
            assert task.thread_id is None
            conversation_id = session.scalar(
                select(task_conversation_id()).where(col(Task.id) == task_id)
            )
            assert conversation_id is not None
            conversation = session.get(Conversation, conversation_id)
            assert conversation is not None
            assert conversation.status == "active"

    async def test_create_task_no_conversation_without_user_id(self, db_session):
        """System/webhook-triggered task creation carries no human user_id, so
        there is no conversation to route the task back to — conversation_id
        is left NULL."""
        insert_guild(db_session, "g-thread-nouser")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-thread-nouser",
                [_fake_tool_use("create_task", {"name": "Systemic", "description": "task"})],
            )
        task_id = _extract_task_id(results[0]["content"])

        with _sync_session(db_session) as session:
            task = session.get(Task, task_id)
            conversation_id = session.scalar(
                select(task_conversation_id()).where(col(Task.id) == task_id)
            )
        assert task.thread_id is None
        assert conversation_id is None

    async def test_assign_task_new_stamps_conversation_id(self, db_session):
        insert_guild(db_session, "g-thread-stamp-assign")
        _insert_worker(db_session, "g-thread-stamp-assign", "w-stamp2")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-thread-stamp-assign",
                [
                    _fake_tool_use(
                        "assign_task",
                        {"worker_id": "w-stamp2", "description": "do it"},
                    )
                ],
                user_id="gh-user-thread-2",
            )
        content = results[0]["content"]
        task_id = next(tok for tok in content.split() if tok.startswith("t-"))

        with _sync_session(db_session) as session:
            task = session.get(Task, task_id)
            assert task.thread_id is None
            conversation_id = session.scalar(
                select(task_conversation_id()).where(col(Task.id) == task_id)
            )
            assert conversation_id is not None
            assert session.get(Conversation, conversation_id) is not None

    async def test_create_task_custom_phase(self, db_session):
        insert_guild(db_session, "g-planphase")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-planphase",
                [
                    _fake_tool_use(
                        "create_task",
                        {"name": "Plan task", "description": "Plan it", "phase": "plan"},
                    )
                ],
            )
        task_id = _extract_task_id(results[0]["content"])

        with _sync_session(db_session) as session:
            phase = session.scalar(select(col(Task.phase)).where(col(Task.id) == task_id))
        assert phase == "plan"

    async def test_create_task_persists_issue_and_pr_linkage(self, db_session):
        """create_task must persist issue/PR linkage columns — they group the task
        under its issue in the sidebar and route its Discord notifications."""
        insert_guild(db_session, "g-issuephase")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-issuephase",
                [
                    _fake_tool_use(
                        "create_task",
                        {
                            "name": "Add foo",
                            "description": "Implement issue #123",
                            "issue_number": 123,
                            "issue_repo": "acme/widgets",
                            "pr_number": 456,
                            "pr_repo": "acme/widgets",
                        },
                    )
                ],
            )
        task_id = _extract_task_id(results[0]["content"])

        with _sync_session(db_session) as session:
            task = session.get(Task, task_id)
        assert task.issue_number == 123
        assert task.issue_repo == "acme/widgets"
        assert task.pr_number == 456
        assert task.pr_repo == "acme/widgets"
        assert task.worker_id is None

    async def test_assign_task_unknown_worker(self, db_session):
        insert_guild(db_session, "g-assign-bad")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-assign-bad",
                [
                    _fake_tool_use(
                        "assign_task", {"worker_id": "w-nosuch", "description": "Do work"}
                    )
                ],
            )
        assert "not found" in results[0]["content"].lower()

    async def test_assign_task_creates_new_task(self, db_session):
        insert_guild(db_session, "g-assign-new")
        _insert_worker(db_session, "g-assign-new", "w-worker1")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-assign-new",
                [
                    _fake_tool_use(
                        "assign_task",
                        {
                            "worker_id": "w-worker1",
                            "description": "Write tests",
                            "name": "Test task",
                        },
                    )
                ],
            )
        content = results[0]["content"]
        assert "queued" in content.lower()
        assert "does not support" not in content
        assert "w-worker1" in content

    async def test_assign_task_rejects_worker_with_no_free_agent_slots(self, db_session):
        insert_guild(db_session, "g-assign-full")
        insert_worker(db_session, "g-assign-full", "w-full", state="online")
        _insert_agent(db_session, "g-assign-full", "w-full", "a-full1", state="working")
        _insert_task(db_session, "t-full1", "g-assign-full", "w-full", state="working")

        with patch("foreman.tools.broadcast", new_callable=AsyncMock) as mock_broadcast:
            results = await exec_tools(
                "g-assign-full",
                [
                    _fake_tool_use(
                        "assign_task",
                        {"worker_id": "w-full", "description": "Do not queue this"},
                    )
                ],
            )

        content = results[0]["content"].lower()
        assert results[0].get("is_error")
        assert "cannot accept work" in content
        assert "task not assigned" in content
        mock_broadcast.assert_not_awaited()

    async def test_assign_task_with_existing_task_id(self, db_session):
        insert_guild(db_session, "g-assign-existing")
        _insert_worker(db_session, "g-assign-existing", "w-wkr2")
        _insert_task(db_session, "t-exist1", "g-assign-existing", "w-wkr2", state="pending")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-assign-existing",
                [
                    _fake_tool_use(
                        "assign_task",
                        {
                            "worker_id": "w-wkr2",
                            "description": "Updated description",
                            "task_id": "t-exist1",
                        },
                    )
                ],
            )
        assert "assigned" in results[0]["content"].lower()
        assert "t-exist1" in results[0]["content"]

    @pytest.mark.parametrize("created_phase", ["review", "plan", "execute"])
    @pytest.mark.parametrize("override_phase", [None, "review", "plan", "execute"])
    async def test_assign_task_preserves_or_overrides_phase(
        self, db_session, created_phase, override_phase
    ):
        insert_guild(db_session, "g-assign-phase")
        _insert_worker(db_session, "g-assign-phase", "w-phase")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock) as broadcast:
            results = await exec_tools(
                "g-assign-phase",
                [_fake_tool_use("create_task", {"name": "Phase test", "phase": created_phase})],
            )
            task_id = _extract_task_id(results[0]["content"])
            assignment = {"worker_id": "w-phase", "task_id": task_id, "description": "Do work"}
            if override_phase is not None:
                assignment["phase"] = override_phase
            broadcast.reset_mock()
            results = await exec_tools(
                "g-assign-phase", [_fake_tool_use("assign_task", assignment)]
            )

        assert not results[0].get("is_error"), results[0]["content"]
        expected_phase = override_phase or created_phase
        with _sync_session(db_session) as session:
            task = session.get(Task, task_id)
            assert task.phase == expected_phase
            from util.model_tiers import select_model_tier

            assert task.model_tier == select_model_tier(expected_phase)
        assigned = next(
            call.args[1]
            for call in broadcast.await_args_list
            if call.args[1].get("type") == "task-assigned"
        )
        assert assigned["phase"] == expected_phase

    async def test_assign_task_existing_task_inherits_github_linkage_for_repos(self, db_session):
        """If create_task has issue linkage, assign_task(task_id=...) must inherit it.

        Otherwise a pasted issue URL can create the correctly linked task row, but an
        assign_task call that omits issue_repo/repos falls back to the guild primary repo
        and dispatches the worker against the wrong repository.
        """
        insert_guild(db_session, "g-assign-inherit")
        _insert_worker(
            db_session,
            "g-assign-inherit",
            "w-inherit",
        )
        with _sync_session(db_session) as session:
            guild_pk = session.scalar(
                select(col(Guild.id)).where(col(Guild.slug) == "g-assign-inherit")
            )
            session.execute(
                update(Guild).where(col(Guild.id) == guild_pk).values(primary_repo="wrong/repo")
            )
            session.execute(
                update(Worker)
                .where(col(Worker.id) == "w-inherit")
                .values(repos=json.dumps(["right/repo", "wrong/repo"]))
            )
            session.commit()

        with patch("foreman.tools.broadcast", new_callable=AsyncMock) as mock_broadcast:
            create_results = await exec_tools(
                "g-assign-inherit",
                [
                    _fake_tool_use(
                        "create_task",
                        {
                            "name": "Fix issue",
                            "description": "Implement https://github.com/right/repo/issues/123",
                            "issue_number": 123,
                            "issue_repo": "right/repo",
                        },
                    )
                ],
            )
            task_id = _extract_task_id(create_results[0]["content"])

            results = await exec_tools(
                "g-assign-inherit",
                [
                    _fake_tool_use(
                        "assign_task",
                        {
                            "worker_id": "w-inherit",
                            "description": "Implement the linked issue",
                            "task_id": task_id,
                        },
                    )
                ],
            )

        assert "assigned" in results[0]["content"].lower()
        with _sync_session(db_session) as session:
            task = session.get(Task, task_id)
        assert task.issue_number == 123
        assert task.issue_repo == "right/repo"

        assigned_payloads = [
            call.args[1]
            for call in mock_broadcast.await_args_list
            if call.args[1].get("type") == "task-assigned"
        ]
        assert assigned_payloads
        assert assigned_payloads[-1]["issueRepo"] == "right/repo"
        assert assigned_payloads[-1]["issueNumber"] == 123
        assert assigned_payloads[-1]["repos"] == ["right/repo"]

    async def test_assign_task_update_path_persists_parent_task_id(self, db_session):
        """create_task -> assign_task(task_id=..., parent_task_id=...) must persist
        parent_task_id on the update path, not just on the create-new-row path (#830)."""
        insert_guild(db_session, "g-assign-parent")
        _insert_worker(db_session, "g-assign-parent", "w-wkr3")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            create_results = await exec_tools(
                "g-assign-parent",
                [_fake_tool_use("create_task", {"name": "Sub Task", "description": "Do part"})],
            )
            create_content = create_results[0]["content"]
            assert create_content.startswith("Task t-"), create_content
            assert "created" in create_content
            task_id = _extract_task_id(create_content)

            with _sync_session(db_session) as session:
                parent_task_id_before = session.scalar(
                    select(col(Task.parent_task_id)).where(col(Task.id) == task_id)
                )
            assert parent_task_id_before is None

            results = await exec_tools(
                "g-assign-parent",
                [
                    _fake_tool_use(
                        "assign_task",
                        {
                            "worker_id": "w-wkr3",
                            "description": "Updated description",
                            "task_id": task_id,
                            "parent_task_id": "t-parent1",
                        },
                    )
                ],
            )
        assert "assigned" in results[0]["content"].lower()

        with _sync_session(db_session) as session:
            parent_task_id = session.scalar(
                select(col(Task.parent_task_id)).where(col(Task.id) == task_id)
            )
        assert parent_task_id == "t-parent1"

    async def test_assign_task_unsupported_tool(self, db_session):
        insert_guild(db_session, "g-assign-toolcheck")
        insert_worker(db_session, "g-assign-toolcheck", "w-toolcheck", tools='["claude", "pi"]')
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-assign-toolcheck",
                [
                    _fake_tool_use(
                        "assign_task",
                        {"worker_id": "w-toolcheck", "description": "Run it", "tool": "codex"},
                    )
                ],
            )
        content = results[0]["content"]
        assert "does not support tool" in content
        assert "codex" in content
        assert "claude" in content
        assert "pi" in content

    async def test_assign_task_defaults_to_first_tool(self, db_session):
        insert_guild(db_session, "g-assign-tooldefault")
        insert_worker(db_session, "g-assign-tooldefault", "w-tooldefault", tools='["pi", "claude"]')
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-assign-tooldefault",
                [
                    _fake_tool_use(
                        "assign_task",
                        {"worker_id": "w-tooldefault", "description": "Do something"},
                    )
                ],
            )
        assert "queued" in results[0]["content"].lower()

        with _sync_session(db_session) as session:
            task_tool = session.scalar(
                select(col(Task.tool)).where(col(Task.worker_id) == "w-tooldefault")
            )
        assert task_tool == "pi"

    async def test_two_assign_task_calls_same_worker_in_one_batch(self, db_session):
        """Two assign_task calls to the same worker within a single foreman turn
        (i.e. one exec_tools batch, dispatched concurrently via asyncio.gather)
        must not both succeed.

        Each concurrent call opens its *own* AsyncSession (see exec_tools'
        docstring), so mutual exclusion can't come from an in-process
        asyncio.Lock — there isn't one shared between the two coroutines, and
        even if there were, holding it across the `await` points inside
        assign_task wouldn't be guaranteed reentrant-safe. Instead assign_task
        takes a **database-level** lock: LockService.acquire() INSERTs into the
        `locks` table under a partial unique index on (key) for active rows
        (`locks_key_active_unique`), and the loser gets an IntegrityError that
        is converted into `acquired = False`. That uniqueness constraint is
        enforced by Postgres itself, so exactly one of the two concurrent
        inserts can ever succeed regardless of how the event loop interleaves
        the two coroutines — this is what makes the test deterministic rather
        than a race that happens to usually work.

        Regression test for issue #555.
        """
        insert_guild(db_session, "g-assign-batch-race")
        _insert_worker(db_session, "g-assign-batch-race", "w-batchrace1")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-assign-batch-race",
                [
                    _fake_tool_use(
                        "assign_task",
                        {"worker_id": "w-batchrace1", "description": "Task A", "name": "Task A"},
                        tool_id="tid-a",
                    ),
                    _fake_tool_use(
                        "assign_task",
                        {"worker_id": "w-batchrace1", "description": "Task B", "name": "Task B"},
                        tool_id="tid-b",
                    ),
                ],
            )

        assert len(results) == 2
        # Result order must match tool_use order regardless of which finished first.
        assert results[0]["tool_use_id"] == "tid-a"
        assert results[1]["tool_use_id"] == "tid-b"

        successes = [r for r in results if not r.get("is_error")]
        errors = [r for r in results if r.get("is_error")]
        # Exactly one success and one error — not >=1 of each — so the test
        # fails loudly if the DB lock ever stops serializing the two calls
        # (e.g. both succeed, or both get locked out).
        assert len(successes) == 1
        assert len(errors) == 1
        assert "queued" in successes[0]["content"].lower()
        assert "already being assigned" in errors[0]["content"].lower()

        # Exactly one task should have actually been persisted for this worker.
        # assign_task commits its own AsyncSession before exec_tools returns
        # (see the `await db.commit()` right after the lock acquire/recheck in
        # foreman/tools.py), so a fresh session from the same AsyncSessionLocal
        # used by the app — the same factory the db_session fixture points at
        # database_module.AsyncSessionLocal — is guaranteed to observe the
        # committed row(s), unlike a session opened before the commit lands.
        async with database_module.AsyncSessionLocal() as db:
            count = await db.scalar(
                select(func.count()).select_from(Task).where(col(Task.worker_id) == "w-batchrace1")
            )
        assert count == 1

    async def test_mixed_tool_types_in_one_batch(self, db_session):
        """A single foreman turn mixing create_task, assign_task, and
        message_worker must dispatch all of them concurrently and return
        correctly matched, correctly ordered results for each."""
        insert_guild(db_session, "g-mixed-batch")
        _insert_worker(db_session, "g-mixed-batch", "w-mixed1")
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools.emit_terminal_line", new=AsyncMock()),
            patch("foreman.tools.broadcast_msg", new=AsyncMock()),
        ):
            results = await exec_tools(
                "g-mixed-batch",
                [
                    _fake_tool_use(
                        "create_task",
                        {"name": "Standalone task", "description": "desc"},
                        tool_id="tid-create",
                    ),
                    _fake_tool_use(
                        "assign_task",
                        {"worker_id": "w-mixed1", "description": "Do work", "name": "Do it"},
                        tool_id="tid-assign",
                    ),
                    _fake_tool_use(
                        "message_worker",
                        {"worker_id": "w-mixed1", "message": "hello"},
                        tool_id="tid-message",
                    ),
                ],
            )

        assert [r["tool_use_id"] for r in results] == ["tid-create", "tid-assign", "tid-message"]
        assert not any(r.get("is_error") for r in results)
        # Match the full "t-<6 lowercase alnum>" task id format (see the id
        # generator in foreman/tools.py) rather than a bare "t-" substring,
        # which would also match unrelated error text.
        assert re.search(r"\bt-[a-z0-9]{6}\b", results[0]["content"])
        assert "queued" in results[1]["content"].lower()
        assert "sent" in results[2]["content"].lower()

    async def test_send_followup_defaults_to_first_worker_tool(self, db_session):
        insert_guild(db_session, "g-followup-tooldefault")
        insert_worker(
            db_session, "g-followup-tooldefault", "w-flwup-tool", tools='["pi", "claude"]'
        )
        _insert_agent(db_session, "g-followup-tooldefault", "w-flwup-tool", "a-flwup-tool")
        # Insert task with empty tool so the falsy fallback triggers
        insert_task(
            db_session,
            "g-followup-tooldefault",
            "t-flwup-tool",
            worker_id="w-flwup-tool",
            tool="",
            branch="claude/test-tool-branch",
        )
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            results = await exec_tools(
                "g-followup-tooldefault",
                [
                    _fake_tool_use(
                        "send_followup",
                        {"task_id": "t-flwup-tool", "instructions": "Continue work"},
                    )
                ],
            )
        assert "t-flwup-tool" in results[0]["content"]
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1
        assert followup_msgs[0]["tool"] == "pi"

    @pytest.mark.parametrize("phase", ["execute", "review"])
    async def test_send_followup_preserves_tool_model_when_omitted(self, db_session, phase):
        """Backward compatibility: omitting tool/model/provider keeps the task's
        existing values unchanged (#838)."""
        insert_guild(db_session, "g-followup-preserve")
        insert_worker(db_session, "g-followup-preserve", "w-preserve", tools='["claude", "codex"]')
        _insert_agent(db_session, "g-followup-preserve", "w-preserve", "a-preserve")
        insert_task(
            db_session,
            "g-followup-preserve",
            "t-preserve1",
            worker_id="w-preserve",
            tool="claude",
            model="claude-opus-4-8",
            branch="claude/test-branch-preserve",
            phase=phase,
            pr_repo="owner/repo",
            pr_number=42,
        )
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            await exec_tools(
                "g-followup-preserve",
                [
                    _fake_tool_use(
                        "send_followup",
                        {"task_id": "t-preserve1", "instructions": "Fix CI"},
                    )
                ],
            )
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1
        assert followup_msgs[0]["tool"] == "claude"
        assert followup_msgs[0]["model"] == "claude-opus-4-8"
        expected_phase = "review" if phase == "review" else "followup"
        assert followup_msgs[0]["phase"] == expected_phase
        assert followup_msgs[0]["prRepo"] == "owner/repo"
        assert followup_msgs[0]["prNumber"] == 42

        with _sync_session(db_session) as session:
            task = session.execute(select(Task).where(col(Task.id) == "t-preserve1")).scalar_one()
        assert task.tool == "claude"
        assert task.model == "claude-opus-4-8"
        assert task.phase == expected_phase

    async def test_send_followup_tool_override_switches_agent(self, db_session):
        """Passing tool= on send_followup switches the coding agent and drops
        the stale model (which belonged to the previous tool) (#838)."""
        insert_guild(db_session, "g-followup-toolswitch")
        insert_worker(
            db_session, "g-followup-toolswitch", "w-toolswitch", tools='["claude", "codex"]'
        )
        _insert_agent(db_session, "g-followup-toolswitch", "w-toolswitch", "a-toolswitch")
        insert_task(
            db_session,
            "g-followup-toolswitch",
            "t-toolswitch1",
            worker_id="w-toolswitch",
            tool="claude",
            model="claude-opus-4-8",
            branch="claude/test-branch-toolswitch",
        )
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            results = await exec_tools(
                "g-followup-toolswitch",
                [
                    _fake_tool_use(
                        "send_followup",
                        {
                            "task_id": "t-toolswitch1",
                            "instructions": "Retry with codex",
                            "tool": "codex",
                        },
                    )
                ],
            )
        assert "does not support" not in results[0]["content"]
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1
        assert followup_msgs[0]["tool"] == "codex"
        assert "model" not in followup_msgs[0]

        with _sync_session(db_session) as session:
            task = session.execute(select(Task).where(col(Task.id) == "t-toolswitch1")).scalar_one()
        assert task.tool == "codex"
        assert task.model is None

    async def test_send_followup_tool_override_to_pi_drops_stale_provider_model(self, db_session):
        insert_guild(db_session, "g-followup-piswitch")
        insert_worker(
            db_session,
            "g-followup-piswitch",
            "w-piswitch",
            tools='["codex", "pi"]',
            provider="bedrock",
        )
        _insert_agent(db_session, "g-followup-piswitch", "w-piswitch", "a-piswitch")
        insert_task(
            db_session,
            "g-followup-piswitch",
            "t-piswitch1",
            worker_id="w-piswitch",
            tool="claude",
            model="claude-sonnet-4-6",
            provider="bedrock",
            branch="claude/test-branch-piswitch",
        )
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            results = await exec_tools(
                "g-followup-piswitch",
                [
                    _fake_tool_use(
                        "send_followup",
                        {
                            "task_id": "t-piswitch1",
                            "instructions": "Retry with pi",
                            "tool": "pi",
                            "tier": "cheap",
                        },
                    )
                ],
            )
        assert not results[0].get("is_error"), results[0]["content"]
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1
        assert followup_msgs[0]["tool"] == "pi"
        assert "model" not in followup_msgs[0]
        assert "provider" not in followup_msgs[0]

        with _sync_session(db_session) as session:
            task = session.execute(select(Task).where(col(Task.id) == "t-piswitch1")).scalar_one()
        assert task.tool == "pi"
        assert task.model is None
        assert task.provider is None

    async def test_send_followup_unsupported_tool_override_errors(self, db_session):
        insert_guild(db_session, "g-followup-badtool")
        insert_worker(db_session, "g-followup-badtool", "w-badtool", tools='["claude"]')
        _insert_agent(db_session, "g-followup-badtool", "w-badtool", "a-badtool")
        insert_task(
            db_session,
            "g-followup-badtool",
            "t-badtool1",
            worker_id="w-badtool",
            tool="claude",
            branch="claude/test-branch-badtool",
        )
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            results = await exec_tools(
                "g-followup-badtool",
                [
                    _fake_tool_use(
                        "send_followup",
                        {
                            "task_id": "t-badtool1",
                            "instructions": "Retry with codex",
                            "tool": "codex",
                        },
                    )
                ],
            )
        content = results[0]["content"]
        assert "does not support tool" in content
        assert "codex" in content
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 0, "No dispatch should occur for an unsupported tool override"

        with _sync_session(db_session) as session:
            task = session.execute(select(Task).where(col(Task.id) == "t-badtool1")).scalar_one()
        assert task.tool == "claude", "Task tool must be unchanged after a rejected override"

    async def test_send_followup_model_input_is_ignored(self, db_session):
        """model= in send_followup input is not in the schema and is ignored.

        The refactor (issue #1235) removed inp.get("model") from send_followup so
        that the schema (which exposes tier, not model) is the single source of truth.
        Passing model= has no effect; the follow-up dispatches successfully.
        """
        insert_guild(db_session, "g-followup-badmodel")
        insert_worker(
            db_session,
            "g-followup-badmodel",
            "w-badmodel",
            tools='["claude"]',
            provider="anthropic",
        )
        _insert_agent(db_session, "g-followup-badmodel", "w-badmodel", "a-badmodel")
        insert_task(
            db_session,
            "g-followup-badmodel",
            "t-badmodel1",
            worker_id="w-badmodel",
            tool="claude",
            branch="claude/test-branch-badmodel",
        )
        await _seed_catalog("anthropic", ["claude-sonnet-4-6"])
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            results = await exec_tools(
                "g-followup-badmodel",
                [
                    _fake_tool_use(
                        "send_followup",
                        {
                            "task_id": "t-badmodel1",
                            "instructions": "Retry",
                            # model= is not in the schema; it is ignored by the handler.
                            "model": "not-a-real-model",
                            "tier": "standard",
                        },
                    )
                ],
            )
        # model= input is ignored; follow-up succeeds
        assert not results[0].get("is_error"), f"Unexpected error: {results[0]['content']}"
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1

    async def test_send_followup_provider_override_persists(self, db_session):
        insert_guild(db_session, "g-followup-provider")
        insert_worker(db_session, "g-followup-provider", "w-provider", tools='["pi"]')
        _insert_agent(db_session, "g-followup-provider", "w-provider", "a-provider")
        insert_task(
            db_session,
            "g-followup-provider",
            "t-provider1",
            worker_id="w-provider",
            tool="pi",
            provider="anthropic",
            branch="claude/test-branch-provider",
        )
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            await exec_tools(
                "g-followup-provider",
                [
                    _fake_tool_use(
                        "send_followup",
                        {
                            "task_id": "t-provider1",
                            "instructions": "Retry with openai",
                            "provider": "openai",
                        },
                    )
                ],
            )
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1
        assert followup_msgs[0]["provider"] == "openai"

        with _sync_session(db_session) as session:
            task = session.execute(select(Task).where(col(Task.id) == "t-provider1")).scalar_one()
        assert task.provider == "openai"

    async def test_send_followup_task_not_found(self, db_session):
        insert_guild(db_session, "g-followup-missing")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-followup-missing",
                [
                    _fake_tool_use(
                        "send_followup", {"task_id": "t-nosuch", "instructions": "Fix it"}
                    )
                ],
            )
        assert "not found" in results[0]["content"].lower()

    async def test_send_followup_broadcasts_and_returns_message(self, db_session):
        insert_guild(db_session, "g-followup-ok")
        _insert_worker(db_session, "g-followup-ok", "w-flwup")
        _insert_agent(db_session, "g-followup-ok", "w-flwup", "a-flwup1")
        _insert_task(db_session, "t-flwup1", "g-followup-ok", "w-flwup")
        broadcast_calls = []

        async def capture_broadcast(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture_broadcast):
            results = await exec_tools(
                "g-followup-ok",
                [
                    _fake_tool_use(
                        "send_followup", {"task_id": "t-flwup1", "instructions": "Add more tests"}
                    )
                ],
            )
        assert "t-flwup1" in results[0]["content"]
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1
        assert followup_msgs[0]["instructions"] == "Add more tests"
        assert followup_msgs[0]["branch"] == "claude/test-branch-abc123"
        assert followup_msgs[0]["workerId"] == "w-flwup"

    async def test_send_followup_falls_back_to_any_idle_worker(self, db_session):
        """When the original worker has no idle agent, send_followup picks
        any other idle worker in the guild (and updates task.worker_id)."""
        insert_guild(db_session, "g-followup-fallback")
        _insert_worker(db_session, "g-followup-fallback", "w-orig")
        _insert_worker(db_session, "g-followup-fallback", "w-other")
        # Original worker has only a busy agent; the fallback worker is idle.
        _insert_agent(db_session, "g-followup-fallback", "w-orig", "a-orig", state="working")
        _insert_agent(db_session, "g-followup-fallback", "w-other", "a-other", state="idle")
        _insert_task(db_session, "t-flwup-fb", "g-followup-fallback", "w-orig")
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            results = await exec_tools(
                "g-followup-fallback",
                [
                    _fake_tool_use(
                        "send_followup",
                        {"task_id": "t-flwup-fb", "instructions": "Continue"},
                    )
                ],
            )
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1
        assert followup_msgs[0]["workerId"] == "w-other"
        assert "reassigned" in results[0]["content"].lower()

        with _sync_session(db_session) as session:
            wid = session.scalar(select(col(Task.worker_id)).where(col(Task.id) == "t-flwup-fb"))
        assert wid == "w-other"

    async def test_send_followup_errors_when_no_idle_worker(self, db_session):
        insert_guild(db_session, "g-followup-noidle")
        _insert_worker(db_session, "g-followup-noidle", "w-busy")
        _insert_agent(db_session, "g-followup-noidle", "w-busy", "a-busy", state="working")
        _insert_task(db_session, "t-noidle", "g-followup-noidle", "w-busy")
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            results = await exec_tools(
                "g-followup-noidle",
                [
                    _fake_tool_use(
                        "send_followup",
                        {"task_id": "t-noidle", "instructions": "go"},
                    )
                ],
            )
        assert "no idle worker" in results[0]["content"].lower()
        assert results[0].get("is_error") is True
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 0

    async def test_finalize_task_not_found(self, db_session):
        insert_guild(db_session, "g-finalize-missing")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-finalize-missing", [_fake_tool_use("finalize_task", {"task_id": "t-nosuch"})]
            )
        assert "not found" in results[0]["content"].lower()

    async def test_finalize_task_marks_done(self, db_session):
        insert_guild(db_session, "g-finalize-ok")
        _insert_worker(db_session, "g-finalize-ok", "w-fin")
        _insert_task(db_session, "t-fin1", "g-finalize-ok", "w-fin")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-finalize-ok", [_fake_tool_use("finalize_task", {"task_id": "t-fin1"})]
            )
        assert "finalized" in results[0]["content"].lower()

        with _sync_session(db_session) as session:
            state = session.scalar(select(col(Task.state)).where(col(Task.id) == "t-fin1"))
        assert state == "done"

    async def test_finalize_task_marks_failed_with_outcome(self, db_session):
        """finalize_task with outcome='failed' sets task state to 'failed', not 'done'."""
        insert_guild(db_session, "g-finalize-fail")
        _insert_worker(db_session, "g-finalize-fail", "w-fin-fail")
        _insert_task(db_session, "t-fin-fail", "g-finalize-fail", "w-fin-fail")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-finalize-fail",
                [_fake_tool_use("finalize_task", {"task_id": "t-fin-fail", "outcome": "failed"})],
            )
        assert "finalized" in results[0]["content"].lower()
        assert "failed" in results[0]["content"].lower()

        with _sync_session(db_session) as session:
            state = session.scalar(select(col(Task.state)).where(col(Task.id) == "t-fin-fail"))
        assert state == "failed"

    async def test_finalize_task_failed_notifies_discord(self, db_session):
        """finalize_task(outcome='failed') must fire a Discord notification (#920) —
        unlike a successful finalize, a failed one has no other notification path."""
        insert_guild(db_session, "g-finalize-fail-notify")
        _insert_worker(db_session, "g-finalize-fail-notify", "w-fin-fail-notify")
        _insert_task(db_session, "t-fin-fail-notify", "g-finalize-fail-notify", "w-fin-fail-notify")
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch(
                "foreman.tools.notify_discord_task_finalized", new_callable=AsyncMock
            ) as notify_mock,
        ):
            await exec_tools(
                "g-finalize-fail-notify",
                [
                    _fake_tool_use(
                        "finalize_task", {"task_id": "t-fin-fail-notify", "outcome": "failed"}
                    )
                ],
            )
        notify_mock.assert_called_once()
        assert notify_mock.call_args[0][2:] == ("t-fin-fail-notify", "failed")

    async def test_finalize_task_done_does_not_notify_discord(self, db_session):
        """A successful finalize must not duplicate the task-complete notification."""
        insert_guild(db_session, "g-finalize-done-notify")
        _insert_worker(db_session, "g-finalize-done-notify", "w-fin-done-notify")
        _insert_task(db_session, "t-fin-done-notify", "g-finalize-done-notify", "w-fin-done-notify")
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch(
                "foreman.tools.notify_discord_task_finalized", new_callable=AsyncMock
            ) as notify_mock,
        ):
            await exec_tools(
                "g-finalize-done-notify",
                [_fake_tool_use("finalize_task", {"task_id": "t-fin-done-notify"})],
            )
        notify_mock.assert_not_called()

    async def test_finalize_task_invalid_outcome_defaults_to_done(self, db_session):
        """An unrecognised outcome value must not break finalize_task — it falls back to 'done'."""
        insert_guild(db_session, "g-finalize-inv")
        _insert_worker(db_session, "g-finalize-inv", "w-fin-inv")
        _insert_task(db_session, "t-fin-inv", "g-finalize-inv", "w-fin-inv")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-finalize-inv",
                [_fake_tool_use("finalize_task", {"task_id": "t-fin-inv", "outcome": "bogus"})],
            )
        assert not results[0].get("is_error")

        with _sync_session(db_session) as session:
            state = session.scalar(select(col(Task.state)).where(col(Task.id) == "t-fin-inv"))
        assert state == "done"

    async def test_finalize_task_cascades_to_terminal_children_only(self, db_session):
        """Finalizing a phase='issue' root must stamp finished_at on already-terminal
        descendants but leave in-progress/pending ones alone for a human to decide."""
        insert_guild(db_session, "g-cascade")
        _insert_worker(db_session, "g-cascade", "w-cascade")
        insert_task(
            db_session,
            "g-cascade",
            "t-root",
            worker_id="w-cascade",
            state="working",
            phase="issue",
            issue_repo="o/r",
            issue_number=99,
        )
        insert_task(
            db_session,
            "g-cascade",
            "t-child-done",
            worker_id="w-cascade",
            state="done",
            phase="execute",
            parent_task_id="t-root",
        )
        insert_task(
            db_session,
            "g-cascade",
            "t-child-failed",
            worker_id="w-cascade",
            state="failed",
            phase="execute",
            parent_task_id="t-root",
        )
        insert_task(
            db_session,
            "g-cascade",
            "t-child-working",
            worker_id="w-cascade",
            state="working",
            phase="execute",
            parent_task_id="t-root",
        )
        insert_task(
            db_session,
            "g-cascade",
            "t-grandchild-done",
            worker_id="w-cascade",
            state="done",
            phase="review",
            parent_task_id="t-child-working",
        )
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=None),
        ):
            results = await exec_tools(
                "g-cascade", [_fake_tool_use("finalize_task", {"task_id": "t-root"})]
            )
        assert "finalized" in results[0]["content"].lower()

        with _sync_session(db_session) as session:
            rows = {
                row[0]: (row[1], row[2])
                for row in session.execute(
                    select(col(Task.id), col(Task.state), col(Task.finished_at)).where(
                        col(Task.id).in_(
                            [
                                "t-root",
                                "t-child-done",
                                "t-child-failed",
                                "t-child-working",
                                "t-grandchild-done",
                            ]
                        )
                    )
                ).all()
            }
        assert rows["t-root"][1] is not None
        assert rows["t-child-done"][1] is not None
        assert rows["t-child-failed"][1] is not None
        # In-progress child (and anything beneath it) must not be force-closed
        assert rows["t-child-working"][0] == "working"
        assert rows["t-child-working"][1] is None
        assert rows["t-grandchild-done"][1] is not None

    async def test_finalize_task_posts_pre_close_summary_comment(self, db_session):
        """Finalizing a phase='issue' root must post a GitHub comment summarising
        child-PR merge status before/around closing the issue."""
        insert_guild(db_session, "g-precomment")
        _insert_worker(db_session, "g-precomment", "w-precomment")
        insert_task(
            db_session,
            "g-precomment",
            "t-root2",
            worker_id="w-precomment",
            state="working",
            phase="issue",
            issue_repo="o/r",
            issue_number=123,
        )
        insert_task(
            db_session,
            "g-precomment",
            "t-child-merged",
            worker_id="w-precomment",
            state="done",
            phase="execute",
            parent_task_id="t-root2",
            pr_url="https://github.com/o/r/pull/1",
            pr_number=1,
            pr_repo="o/r",
        )
        insert_task(
            db_session,
            "g-precomment",
            "t-child-unmerged",
            worker_id="w-precomment",
            state="done",
            phase="execute",
            parent_task_id="t-root2",
            pr_url="https://github.com/o/r/pull/2",
            pr_number=2,
            pr_repo="o/r",
        )

        async def fake_fetch_pr_status(repo, pr_number, token):
            return {"merged": pr_number == 1}

        gh_post_calls = []

        def fake_gh_api_post(path, token, payload, method="POST"):
            gh_post_calls.append((path, payload))
            return {}

        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools.fetch_pr_status", side_effect=fake_fetch_pr_status),
            patch("foreman.tools._gh_api_post", side_effect=fake_gh_api_post),
        ):
            results = await exec_tools(
                "g-precomment", [_fake_tool_use("finalize_task", {"task_id": "t-root2"})]
            )
        assert "finalized" in results[0]["content"].lower()

        assert len(gh_post_calls) == 1
        path, payload = gh_post_calls[0]
        assert path == "/repos/o/r/issues/123/comments"
        assert "1 of 2" in payload["body"]
        assert "pull/1" in payload["body"]
        assert "pull/2" in payload["body"]

    async def test_message_worker_dispatches(self, db_session):
        insert_guild(db_session, "g-msgwkr")
        _insert_worker(db_session, "g-msgwkr", "w-msgwkr")
        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with (
            patch("foreman.tools.broadcast_msg", side_effect=capture),
            patch("foreman.tools.emit_terminal_line", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-msgwkr",
                [
                    _fake_tool_use(
                        "message_worker", {"worker_id": "w-msgwkr", "message": "Hello worker"}
                    )
                ],
            )
        # "sent", not "delivered": whether it lands is the worker's call — it
        # only injects when it can identify the agent the message is meant for.
        assert "sent" in results[0]["content"].lower()
        worker_msgs = [m for m in broadcast_calls if m.type == "worker-message"]
        assert len(worker_msgs) == 1
        assert worker_msgs[0].message == "Hello worker"
        assert worker_msgs[0].taskId is None

    async def test_message_worker_forwards_the_target_task_id(self, db_session):
        """A worker runs several agents at once, so the task id has to travel with
        the message or the worker cannot tell which agent it is for."""
        insert_guild(db_session, "g-msgwkr-task")
        broadcast_calls: list = []

        async def fake_broadcast_msg(guild_id, msg):
            broadcast_calls.append(msg)

        with (
            patch("foreman.tools.broadcast_msg", new=fake_broadcast_msg),
            patch("foreman.tools.emit_terminal_line", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-msgwkr-task",
                [
                    _fake_tool_use(
                        "message_worker",
                        {
                            "worker_id": "w-msgwkr",
                            "message": "check the migration",
                            "task_id": "t-abc123",
                        },
                    )
                ],
            )
        assert not results[0].get("is_error")
        assert "t-abc123" in results[0]["content"]
        worker_msgs = [m for m in broadcast_calls if m.type == "worker-message"]
        assert len(worker_msgs) == 1
        assert worker_msgs[0].taskId == "t-abc123"

    async def test_redirect_task_not_found(self, db_session):
        insert_guild(db_session, "g-redirect-missing")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-redirect-missing",
                [
                    _fake_tool_use(
                        "redirect_task", {"task_id": "t-nosuch", "instructions": "Go different way"}
                    )
                ],
            )
        assert "not found" in results[0]["content"].lower()

    async def test_redirect_task_already_done(self, db_session):
        insert_guild(db_session, "g-redirect-done")
        _insert_worker(db_session, "g-redirect-done", "w-redir")
        _insert_task(db_session, "t-done1", "g-redirect-done", "w-redir", state="done")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-redirect-done",
                [
                    _fake_tool_use(
                        "redirect_task", {"task_id": "t-done1", "instructions": "Try again"}
                    )
                ],
            )
        assert "cannot redirect" in results[0]["content"].lower()

    async def test_redirect_task_working(self, db_session):
        insert_guild(db_session, "g-redirect-ok")
        _insert_worker(db_session, "g-redirect-ok", "w-redir2")
        _insert_task(db_session, "t-wk1", "g-redirect-ok", "w-redir2", state="working")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-redirect-ok",
                [
                    _fake_tool_use(
                        "redirect_task", {"task_id": "t-wk1", "instructions": "New direction"}
                    )
                ],
            )
        assert "redirect" in results[0]["content"].lower()

    async def test_cancel_task_not_found(self, db_session):
        insert_guild(db_session, "g-cancel-missing")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-cancel-missing", [_fake_tool_use("cancel_task", {"task_id": "t-nosuch"})]
            )
        assert "not found" in results[0]["content"].lower()

    async def test_cancel_task_already_done(self, db_session):
        insert_guild(db_session, "g-cancel-done")
        _insert_worker(db_session, "g-cancel-done", "w-cancel")
        _insert_task(db_session, "t-cdone", "g-cancel-done", "w-cancel", state="done")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-cancel-done", [_fake_tool_use("cancel_task", {"task_id": "t-cdone"})]
            )
        assert "already" in results[0]["content"].lower()

    async def test_cancel_task_pending(self, db_session):
        insert_guild(db_session, "g-cancel-ok")
        _insert_worker(db_session, "g-cancel-ok", "w-cancel2")
        _insert_task(db_session, "t-cpend", "g-cancel-ok", "w-cancel2", state="pending")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-cancel-ok",
                [
                    _fake_tool_use(
                        "cancel_task", {"task_id": "t-cpend", "reason": "No longer needed"}
                    )
                ],
            )
        assert "cancelled" in results[0]["content"].lower()
        assert "No longer needed" in results[0]["content"]

    async def test_cancel_task_notifies_discord(self, db_session):
        """cancel_task must fire a Discord notification — cancelling a task closed
        it out silently before, with no notification anywhere (#920)."""
        insert_guild(db_session, "g-cancel-notify")
        _insert_worker(db_session, "g-cancel-notify", "w-cancel-notify")
        _insert_task(db_session, "t-cnotify", "g-cancel-notify", "w-cancel-notify", state="pending")
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch(
                "foreman.tools.notify_discord_task_finalized", new_callable=AsyncMock
            ) as notify_mock,
        ):
            await exec_tools(
                "g-cancel-notify",
                [_fake_tool_use("cancel_task", {"task_id": "t-cnotify", "reason": "stale"})],
            )
        notify_mock.assert_called_once()
        assert notify_mock.call_args[0][2:] == ("t-cnotify", "cancelled")
        assert notify_mock.call_args.kwargs.get("reason") == "stale"

        with _sync_session(db_session) as session:
            state = session.scalar(select(col(Task.state)).where(col(Task.id) == "t-cnotify"))
        assert state == "cancelled"

    async def test_shutdown_worker_not_found(self, db_session):
        insert_guild(db_session, "g-sd-missing")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-sd-missing",
                [_fake_tool_use("shutdown_worker", {"worker_id": "w-nosuch"})],
            )
        assert "not found" in results[0]["content"].lower()

    async def test_shutdown_worker_broadcasts_signal(self, db_session):
        insert_guild(db_session, "g-sd-ok")
        _insert_worker(db_session, "g-sd-ok", "w-sd")
        with patch("foreman.tools.broadcast_msg", new_callable=AsyncMock) as mock_bcast:
            results = await exec_tools(
                "g-sd-ok",
                [
                    _fake_tool_use(
                        "shutdown_worker",
                        {"worker_id": "w-sd", "reason": "winding down"},
                    )
                ],
            )
        assert "shutdown signal sent" in results[0]["content"].lower()
        assert "winding down" in results[0]["content"]
        # The handler must broadcast a worker-shutdown message targeting the worker.
        shutdown_calls = [
            c for c in mock_bcast.await_args_list if c.args[1].type == "worker-shutdown"
        ]
        assert len(shutdown_calls) == 1
        payload = shutdown_calls[0].args[1]
        assert payload.workerId == "w-sd"
        assert payload.reason == "winding down"

    async def test_shutdown_worker_omits_reason_when_blank(self, db_session):
        insert_guild(db_session, "g-sd-noreason")
        _insert_worker(db_session, "g-sd-noreason", "w-sd2")
        with patch("foreman.tools.broadcast_msg", new_callable=AsyncMock) as mock_bcast:
            await exec_tools(
                "g-sd-noreason",
                [_fake_tool_use("shutdown_worker", {"worker_id": "w-sd2"})],
            )
        shutdown_calls = [
            c for c in mock_bcast.await_args_list if c.args[1].type == "worker-shutdown"
        ]
        assert len(shutdown_calls) == 1
        assert shutdown_calls[0].args[1].reason is None

    async def test_shutdown_worker_marks_worker_disabled(self, db_session):
        """shutdown_worker must set disabled=True so the worker is not re-spawned on restart."""
        insert_guild(db_session, "g-sd-disabled")
        _insert_worker(db_session, "g-sd-disabled", "w-sd-dis")
        with patch("foreman.tools.broadcast_msg", new_callable=AsyncMock):
            results = await exec_tools(
                "g-sd-disabled",
                [_fake_tool_use("shutdown_worker", {"worker_id": "w-sd-dis"})],
            )
        assert "shutdown signal sent" in results[0]["content"].lower()
        # Verify the DB row was marked disabled.
        with _sync_session(db_session) as session:
            disabled = session.scalar(
                select(col(Worker.disabled)).where(col(Worker.id) == "w-sd-dis")
            )
        assert disabled is True

    async def test_get_task_status_not_found(self, db_session):
        insert_guild(db_session, "g-status-missing")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-status-missing", [_fake_tool_use("get_task_status", {"task_id": "t-nosuch"})]
            )
        assert "not found" in results[0]["content"].lower()

    async def test_get_task_status_returns_json(self, db_session):
        insert_guild(db_session, "g-status-ok")
        _insert_worker(db_session, "g-status-ok", "w-status")
        _insert_task(db_session, "t-stat1", "g-status-ok", "w-status", state="working")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-status-ok", [_fake_tool_use("get_task_status", {"task_id": "t-stat1"})]
            )
        data = json.loads(results[0]["content"])
        assert data["id"] == "t-stat1"
        assert data["state"] == "working"
        assert "recent_logs" in data

    async def test_get_task_status_includes_log_data(self, db_session):
        insert_guild(db_session, "g-status-data")
        _insert_worker(db_session, "g-status-data", "w-status-data")
        _insert_task(db_session, "t-stat2", "g-status-data", "w-status-data", state="working")
        now = datetime.now(UTC)
        detail = {"tool": "Read", "input": {"file_path": "/tmp/foo.py"}, "output": "full contents"}
        with _sync_session(db_session) as session:
            session.add(
                TaskLog(
                    task_id="t-stat2",
                    timestamp=now,
                    line="Read /tmp/foo.py",
                    worker_id="w-status-data",
                    data=json.dumps(detail),
                )
            )
            session.add(
                TaskLog(
                    task_id="t-stat2",
                    timestamp=now,
                    line="plain log line",
                    worker_id="w-status-data",
                )
            )
            session.commit()
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-status-data", [_fake_tool_use("get_task_status", {"task_id": "t-stat2"})]
            )
        data = json.loads(results[0]["content"])
        logs = data["recent_logs"]
        assert logs[0]["line"] == "Read /tmp/foo.py"
        assert logs[0]["data"] == "full contents"
        assert logs[1]["line"] == "plain log line"
        assert "data" not in logs[1]

    async def test_unknown_tool_name_returns_empty_result(self, db_session):
        """An unknown tool name should not raise; result content may be empty."""
        insert_guild(db_session, "g-unknown")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-unknown", [_fake_tool_use("totally_unknown_tool", {"foo": "bar"})]
            )
        assert len(results) == 1
        assert results[0]["type"] == "tool_result"

    async def test_tool_result_structure(self, db_session):
        """Every result block must have type, tool_use_id, and content keys."""
        insert_guild(db_session, "g-struct")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-struct",
                [_fake_tool_use("finalize_task", {"task_id": "t-nosuch"}, tool_id="tid-99")],
            )
        r = results[0]
        assert r["type"] == "tool_result"
        assert r["tool_use_id"] == "tid-99"
        assert "content" in r

    async def test_multiple_tools_in_one_call(self, db_session):
        """Multiple tool uses are all executed and all results returned."""
        insert_guild(db_session, "g-multi")
        _insert_worker(db_session, "g-multi", "w-multi")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-multi",
                [
                    _fake_tool_use("create_task", {"name": "A", "description": "Work A"}, "id-1"),
                    _fake_tool_use("create_task", {"name": "B", "description": "Work B"}, "id-2"),
                ],
            )
        assert len(results) == 2
        assert results[0]["tool_use_id"] == "id-1"
        assert results[1]["tool_use_id"] == "id-2"

    async def test_tool_input_args_passed_through(self, db_session):
        """Worker ID, description, and phase from inputs must appear in the DB row."""
        insert_guild(db_session, "g-inputs")
        _insert_worker(db_session, "g-inputs", "w-inputcheck")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            await exec_tools(
                "g-inputs",
                [
                    _fake_tool_use(
                        "assign_task",
                        {
                            "worker_id": "w-inputcheck",
                            "description": "Specific description text",
                            "name": "Specific name",
                            "phase": "review",
                            "tool": "codex",
                        },
                    )
                ],
            )

        with _sync_session(db_session) as session:
            row = session.execute(
                select(Task).where(col(Task.worker_id) == "w-inputcheck")
            ).scalar_one_or_none()
        assert row is not None
        assert row.description == "Specific description text"
        assert row.name == "Specific name"
        assert row.phase == "review"
        assert row.tool == "codex"

    # -----------------------------------------------------------------------
    # Task locking — prevent concurrent follow-up races
    # -----------------------------------------------------------------------

    async def test_send_followup_acquires_lock(self, db_session):
        """Successful send_followup creates a row in the locks table for the task."""
        insert_guild(db_session, "g-lock-set")
        _insert_worker(db_session, "g-lock-set", "w-lock1")
        _insert_agent(db_session, "g-lock-set", "w-lock1", "a-lock1")
        _insert_task(db_session, "t-lock1", "g-lock-set", "w-lock1")

        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-lock-set",
                [
                    _fake_tool_use(
                        "send_followup", {"task_id": "t-lock1", "instructions": "Fix tests"}
                    )
                ],
            )
        assert "t-lock1" in results[0]["content"]

        with _sync_session(db_session) as session:
            lock = session.execute(
                select(Lock).where(col(Lock.key) == "task:t-lock1")
            ).scalar_one_or_none()
        assert lock is not None, "A lock row should exist in the locks table after dispatch"
        assert lock.owner is not None, "Lock owner should be set after dispatch"

    async def test_send_followup_while_locked_queues_event(self, db_session):
        """A second send_followup on a locked task queues the instructions instead of dispatching."""
        insert_guild(db_session, "g-lock-queue")
        _insert_worker(db_session, "g-lock-queue", "w-lq1")
        _insert_agent(db_session, "g-lock-queue", "w-lq1", "a-lq1")
        # Pre-lock the task to simulate a concurrent dispatch already in flight.
        _insert_task(db_session, "t-lq1", "g-lock-queue", "w-lq1")

        now_dt = datetime.now(UTC)
        expires_dt = datetime.now(UTC) + timedelta(minutes=30)
        with _sync_session(db_session) as session:
            session.add(
                Lock(
                    key="task:t-lq1",
                    owner="existing-holder",
                    acquired_at=now_dt,
                    expires_at=expires_dt,
                )
            )
            session.commit()

        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            results = await exec_tools(
                "g-lock-queue",
                [
                    _fake_tool_use(
                        "send_followup",
                        {"task_id": "t-lq1", "instructions": "Add integration tests"},
                    )
                ],
            )

        # No task-followup broadcast — we didn't dispatch
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 0
        # The result should mention queued / locked
        assert (
            "queued" in results[0]["content"].lower() or "locked" in results[0]["content"].lower()
        )
        # A task_event row should exist

        with _sync_session(db_session) as session:
            ev = session.execute(
                select(TaskEvent).where(col(TaskEvent.task_id) == "t-lq1")
            ).scalar_one_or_none()
        assert ev is not None, "A task_event row should have been inserted"
        assert ev.event_type == "pending-followup"
        payload = json.loads(ev.payload_json)
        assert payload["instructions"] == "Add integration tests"

    async def test_two_concurrent_followups_only_one_dispatched(self, db_session):
        """Simulate two simultaneous send_followup calls — exactly one dispatches, one queues."""
        insert_guild(db_session, "g-race")
        _insert_worker(db_session, "g-race", "w-race1")
        _insert_agent(db_session, "g-race", "w-race1", "a-race1")
        _insert_task(db_session, "t-race1", "g-race", "w-race1")

        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            # Fire both concurrently, matching what two async foreman runs would do.
            results = await asyncio.gather(
                exec_tools(
                    "g-race",
                    [
                        _fake_tool_use(
                            "send_followup",
                            {"task_id": "t-race1", "instructions": "Fix lint"},
                            "tid-1",
                        )
                    ],
                ),
                exec_tools(
                    "g-race",
                    [
                        _fake_tool_use(
                            "send_followup",
                            {"task_id": "t-race1", "instructions": "Fix tests"},
                            "tid-2",
                        )
                    ],
                ),
            )

        all_results = results[0] + results[1]
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        # Exactly one task-followup must have been broadcast
        assert len(followup_msgs) == 1

        # Exactly one result should indicate queued/locked; the other is success
        queued = [
            r
            for r in all_results
            if "queued" in r["content"].lower() or "locked" in r["content"].lower()
        ]
        dispatched = [
            r
            for r in all_results
            if "follow-up sent" in r["content"].lower() or "reassigned" in r["content"].lower()
        ]
        assert len(queued) == 1, f"Expected 1 queued, got: {[r['content'] for r in queued]}"
        assert len(dispatched) == 1, (
            f"Expected 1 dispatched, got: {[r['content'] for r in dispatched]}"
        )

        # One task_event row should exist with the queued instructions

        with _sync_session(db_session) as session:
            rows = (
                session.execute(select(TaskEvent).where(col(TaskEvent.task_id) == "t-race1"))
                .scalars()
                .all()
            )
        assert len(rows) == 1

    async def test_finalize_task_clears_lock_and_queued_events(self, db_session):
        """finalize_task releases the lock and discards any queued task_events."""
        insert_guild(db_session, "g-fin-lock")
        _insert_worker(db_session, "g-fin-lock", "w-fin-lk")
        _insert_task(db_session, "t-fin-lk", "g-fin-lock", "w-fin-lk")

        now_dt = datetime.now(UTC)
        expires_dt = datetime.now(UTC) + timedelta(minutes=30)
        now_iso = now_dt.isoformat()
        with _sync_session(db_session) as session:
            session.add(
                Lock(
                    key="task:t-fin-lk",
                    owner="h1",
                    acquired_at=now_dt,
                    expires_at=expires_dt,
                )
            )
            session.add(
                TaskEvent(
                    task_id="t-fin-lk",
                    event_type="pending-followup",
                    payload_json='{"instructions": "stale"}',
                    created_at=now_iso,
                )
            )
            session.commit()

        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-fin-lock", [_fake_tool_use("finalize_task", {"task_id": "t-fin-lk"})]
            )
        assert "finalized" in results[0]["content"].lower()

        with _sync_session(db_session) as session:
            task_state = session.scalar(select(col(Task.state)).where(col(Task.id) == "t-fin-lk"))
            event_count = session.scalar(
                select(func.count())
                .select_from(TaskEvent)
                .where(col(TaskEvent.task_id) == "t-fin-lk")
            )
            lock_key = session.scalar(select(col(Lock.key)).where(col(Lock.key) == "task:t-fin-lk"))
        assert task_state == "done"
        assert lock_key is None, "Lock should be released on finalize"
        assert event_count == 0, "Queued events should be deleted on finalize"

    async def test_stale_lock_overridden(self, db_session):
        """An expired lock (past its TTL) is evicted on the next acquire attempt."""
        insert_guild(db_session, "g-stale-lock")
        _insert_worker(db_session, "g-stale-lock", "w-stale")
        _insert_agent(db_session, "g-stale-lock", "w-stale", "a-stale")
        _insert_task(db_session, "t-stale", "g-stale-lock", "w-stale")
        # Insert a lock with an already-expired TTL (2 hours ago).

        stale_dt = datetime.now(UTC) - timedelta(hours=2)
        with _sync_session(db_session) as session:
            session.add(
                Lock(
                    key="task:t-stale",
                    owner="old-holder",
                    acquired_at=stale_dt,
                    expires_at=stale_dt,
                )
            )
            session.commit()

        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            await exec_tools(
                "g-stale-lock",
                [_fake_tool_use("send_followup", {"task_id": "t-stale", "instructions": "Retry"})],
            )
        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1, "Stale lock should be overridden and follow-up dispatched"

        with _sync_session(db_session) as session:
            lock = session.execute(
                select(Lock).where(col(Lock.key) == "task:t-stale")
            ).scalar_one_or_none()
        assert lock is not None, "A new lock should have been acquired"
        assert lock.owner != "old-holder", "Lock owner should have been replaced"

    async def test_send_followup_after_error_state_dispatches(self, db_session):
        """send_followup on a task in 'error' state dispatches (not silently dropped).

        When a task transitions to error, the lock is released.  A subsequent
        send_followup must be able to acquire the lock and dispatch the
        follow-up — previously the lock was never released so this call would
        queue a pending-followup event that was never drained.
        """
        insert_guild(db_session, "g-err-fu")
        _insert_worker(db_session, "g-err-fu", "w-err1")
        _insert_agent(db_session, "g-err-fu", "w-err1", "a-err1")
        _insert_task(db_session, "t-err1", "g-err-fu", "w-err1", state="error")

        # No lock row — mirrors what happens after handle_task_update releases
        # the lock on the error transition (the fix we're testing).

        broadcast_calls = []

        async def capture(gid, msg):
            broadcast_calls.append(msg)

        with patch("foreman.tools.broadcast", side_effect=capture):
            results = await exec_tools(
                "g-err-fu",
                [
                    _fake_tool_use(
                        "send_followup",
                        {"task_id": "t-err1", "instructions": "Retry the failing step"},
                    )
                ],
            )

        followup_msgs = [m for m in broadcast_calls if m.get("type") == "task-followup"]
        assert len(followup_msgs) == 1, (
            "send_followup after error state should dispatch, not silently queue"
        )
        assert "t-err1" in results[0]["content"]

        with _sync_session(db_session) as session:
            ev = session.execute(
                select(TaskEvent).where(TaskEvent.task_id == "t-err1")
            ).scalar_one_or_none()
        assert ev is None, "No pending-followup event should be queued — follow-up was dispatched"


class TestDiscordTaskAssignedNotification:
    """A standalone task (no issue_number/issue_repo, no GitHub issue behind it —
    e.g. assigned directly from Discord chat) must still get a Discord
    notification/thread (jmelloy/pioneer-square#996). Previously
    ``_spawn_discord_task_assigned`` silently skipped calling anything at all
    for this case; it now always fires, and ``notify_discord_task_assigned``
    falls back to the task's own ``task_stream`` thread instead of the
    issue-only ``notify_event`` path.
    """

    async def test_spawn_discord_task_assigned_fires_for_standalone_task(self):
        """No issue linkage at all must still schedule a notification."""
        with patch("foreman.tools.spawn") as mock_spawn:
            _spawn_discord_task_assigned("g-1", {}, "t-standalone", "Standalone task")

        mock_spawn.assert_called_once()
        # First positional arg is the notify_discord_task_assigned(...) coroutine —
        # close it to avoid an "was never awaited" warning since we never run it.
        mock_spawn.call_args[0][0].close()

    async def test_spawn_discord_task_assigned_fires_with_issue_linkage(self):
        """Existing issue-linked routing keeps working unchanged."""
        with patch("foreman.tools.spawn") as mock_spawn:
            _spawn_discord_task_assigned(
                "g-1",
                {"issue_number": 42, "issue_repo": "acme/widgets"},
                "t-issue",
                "Issue task",
            )

        mock_spawn.assert_called_once()
        mock_spawn.call_args[0][0].close()

    async def test_notify_discord_task_assigned_uses_task_stream_when_no_issue(self):
        """No issue_repo/issue_number → falls back to the task-stream thread, not notify_event."""
        with (
            patch("discord_notifier.is_configured", return_value=True),
            patch.object(discord_notifier, "notify_event", new_callable=AsyncMock) as mock_event,
            patch.object(
                discord_notifier, "notify_task_stream_event", new_callable=AsyncMock
            ) as mock_stream,
        ):
            await notify_discord_task_assigned("g-1", "t-standalone", "Standalone task")

        mock_event.assert_not_called()
        mock_stream.assert_called_once()
        args, kwargs = mock_stream.call_args
        assert args[0] == "g-1"
        assert args[1] == "t-standalone"
        assert kwargs["title"] == "Task assigned: t-standalone"
        assert "t-standalone" in kwargs["description"]

    async def test_notify_discord_task_assigned_uses_issue_thread_when_linked(self):
        """issue_repo/issue_number present → still routes through notify_event, unchanged."""
        with (
            patch("discord_notifier.is_configured", return_value=True),
            patch.object(discord_notifier, "notify_event", new_callable=AsyncMock) as mock_event,
            patch.object(
                discord_notifier, "notify_task_stream_event", new_callable=AsyncMock
            ) as mock_stream,
            patch("foreman.tools._resolve_issue_title", new_callable=AsyncMock) as mock_title,
        ):
            mock_title.return_value = "Fix the bug"
            await notify_discord_task_assigned(
                "g-1",
                "t-issue",
                "Fallback title",
                issue_repo="acme/widgets",
                issue_number=42,
            )

        mock_stream.assert_not_called()
        mock_event.assert_called_once()
        assert mock_event.call_args.kwargs["issue_number"] == 42
        assert mock_event.call_args.kwargs["issue_repo"] == "acme/widgets"

    async def test_notify_discord_task_assigned_noop_when_not_configured(self):
        """Discord not configured at all → neither path fires."""
        with (
            patch("discord_notifier.is_configured", return_value=False),
            patch.object(discord_notifier, "notify_event", new_callable=AsyncMock) as mock_event,
            patch.object(
                discord_notifier, "notify_task_stream_event", new_callable=AsyncMock
            ) as mock_stream,
        ):
            await notify_discord_task_assigned("g-1", "t-standalone", "Standalone task")

        mock_event.assert_not_called()
        mock_stream.assert_not_called()


class TestFinalizeClosedIssueAtomicity:
    """finalize_closed_issue (backend/task_lifecycle.py) guards against a lost-update
    race (jmelloy/pioneer-square#851, PR #848 review) by making the terminal-state
    check and the state='done' write on legacy phase='issue' rows a single
    conditional UPDATE...RETURNING instead of a SELECT followed by an UPDATE. A
    prior SELECT would let two concurrent callers (the issues webhook and the
    periodic closed-issue sweep) both observe the non-terminal state, then both
    write — double-finalizing the task and racing on which worker_id gets
    broadcast. With the atomic UPDATE, Postgres serializes the two writers on the
    row and only the first to commit can win."""

    async def test_concurrent_finalize_only_one_caller_wins(self, db_session):
        from task_lifecycle import finalize_closed_issue

        insert_guild(db_session, "g-race")
        _insert_worker(db_session, "g-race", "w-race")
        insert_task(
            db_session,
            "g-race",
            "t-race-root",
            worker_id="w-race",
            state="working",
            phase="issue",
            issue_repo="o/r",
            issue_number=42,
        )

        db_a = await get_db()
        db_b = await get_db()
        try:
            guild_pk = await get_guild_pk(db_a, "g-race")
            with patch("foreman.tools._guild_github_token", return_value=None):
                results = await asyncio.gather(
                    finalize_closed_issue(db_a, guild_pk, "g-race", "o/r", 42),
                    finalize_closed_issue(db_b, guild_pk, "g-race", "o/r", 42),
                )
        finally:
            await db_a.close()
            await db_b.close()

        # Exactly one of the two concurrent callers must win the conditional
        # UPDATE and finalize the legacy root — a lost-update bug would let
        # both return it.
        winners = sorted(results, key=len)
        assert winners[0] == []
        assert winners[1] == ["t-race-root"]

        with _sync_session(db_session) as session:
            state, finished_at = session.execute(
                select(col(Task.state), col(Task.finished_at)).where(col(Task.id) == "t-race-root")
            ).one()
        assert state == "done"
        assert finished_at is not None


class TestSpawnWorker:
    """spawn_worker() is invoked by the foreman tool executor and the Discord
    /worker-spawn command. Container start goes through the worker_runtime
    abstraction (Docker socket locally, ECS RunTask on Fargate). Parameters
    omitted from a call fall back to the guild's last-successful-spawn
    defaults (guild_spawn_defaults), which every successful spawn refreshes.
    """

    async def test_spawn_worker_starts_container(self, db_session):
        insert_guild(db_session, "g-spawn")

        fake_container = SimpleNamespace(id="abcdef0123456789")
        fake_docker_client = MagicMock()
        fake_docker_client.containers.get.side_effect = Exception("not found")
        fake_docker_client.containers.run.return_value = fake_container

        with (
            patch("worker_runtime._get_docker_client", AsyncMock(return_value=fake_docker_client)),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-spawn",
                [_fake_tool_use("spawn_worker", {"repos": ["acme/widgets"]})],
            )

        assert len(results) == 1
        r = results[0]
        assert r.get("is_error") is not True, f"spawn_worker failed: {r['content']}"
        assert "abcdef012345" in r["content"]
        fake_docker_client.containers.run.assert_called_once()

    async def test_spawn_worker_uses_ecs_when_configured(self, db_session, monkeypatch):
        insert_guild(db_session, "g-spawn-ecs")

        monkeypatch.setenv("ECS_CLUSTER_NAME", "ps-test-cluster")
        monkeypatch.setenv("ECS_WORKER_TASK_DEFINITION", "ps-test-worker")
        monkeypatch.setenv("ECS_WORKER_CAPACITY_PROVIDER", "ps-test-asg")
        monkeypatch.setenv("ECS_WORKER_SUBNETS", "subnet-aaa, subnet-bbb")
        monkeypatch.setenv("ECS_WORKER_SECURITY_GROUPS", "sg-ccc")

        task_arn = (
            "arn:aws:ecs:us-east-1:123456789012:task/ps-test-cluster/"
            "0123456789abcdef0123456789abcdef"
        )
        fake_ecs = MagicMock()
        fake_ecs.run_task.return_value = {"tasks": [{"taskArn": task_arn}], "failures": []}

        with (
            patch("worker_runtime._get_ecs_client", return_value=fake_ecs),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-spawn-ecs",
                [_fake_tool_use("spawn_worker", {"repos": ["acme/widgets"]})],
            )

        r = results[0]
        assert r.get("is_error") is not True, f"spawn_worker failed: {r['content']}"
        assert "0123456789ab" in r["content"]
        fake_ecs.run_task.assert_called_once()
        kwargs = fake_ecs.run_task.call_args.kwargs
        assert kwargs["cluster"] == "ps-test-cluster"
        assert kwargs["taskDefinition"] == "ps-test-worker"
        assert kwargs["capacityProviderStrategy"] == [
            {"capacityProvider": "ps-test-asg", "weight": 1}
        ]
        assert kwargs["placementStrategy"] == [{"type": "binpack", "field": "memory"}]
        assert "launchType" not in kwargs
        net = kwargs["networkConfiguration"]["awsvpcConfiguration"]
        assert net["subnets"] == ["subnet-aaa", "subnet-bbb"]
        assert net["securityGroups"] == ["sg-ccc"]
        assert net["assignPublicIp"] == "DISABLED"
        env_override = kwargs["overrides"]["containerOverrides"][0]
        assert env_override["name"] == "worker"
        env_map = {e["name"]: e["value"] for e in env_override["environment"]}
        assert env_map["PIONEER_GUILD_ID"] == "g-spawn-ecs"
        assert env_map["PIONEER_REPOS"] == "acme/widgets"

        # The worker row records the full task ARN so the lifecycle module can
        # StopTask it later.
        from models import Worker as WorkerModel  # noqa: PLC0415

        with _sync_session(db_session) as session:
            container_ids = session.execute(select(col(WorkerModel.container_id))).scalars().all()
        assert task_arn in container_ids

    async def test_spawn_worker_records_guild_defaults(self, db_session):
        """A successful spawn only persists non-explicit params to guild defaults (#1021)."""
        from models import GuildSpawnDefaults  # noqa: PLC0415

        insert_guild(db_session, "g-spawn-rec")

        fake_container = SimpleNamespace(id="abcdef0123456789")
        fake_docker_client = MagicMock()
        fake_docker_client.containers.get.side_effect = Exception("not found")
        fake_docker_client.containers.run.return_value = fake_container

        # Spawn with explicit tools and agent_count — these must NOT be
        # persisted to guild_spawn_defaults (they are one-off overrides).
        with (
            patch("worker_runtime._get_docker_client", AsyncMock(return_value=fake_docker_client)),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-spawn-rec",
                [
                    _fake_tool_use(
                        "spawn_worker",
                        {"repos": ["acme/widgets"], "tools": ["claude", "codex"], "agent_count": 2},
                    )
                ],
            )
        assert results[0].get("is_error") is not True, results[0]["content"]

        # repos is NOT persisted either because it was explicitly provided.
        # No guild_spawn_defaults row should exist since all params were explicit.
        with _sync_session(db_session) as session:
            row = session.execute(select(GuildSpawnDefaults)).scalars().one_or_none()
        assert row is None

    async def test_spawn_worker_resolves_defaulted_params_from_baseline(self, db_session):
        """Params omitted from the call resolve from the guild baseline; explicit
        ones override. Spawning does not rewrite the baseline row."""
        from models import SpawnSettings  # noqa: PLC0415

        insert_guild(db_session, "g-spawn-rec2")
        with _sync_session(db_session) as session:
            guild_pk = session.execute(
                select(col(Guild.id)).where(col(Guild.slug) == "g-spawn-rec2")
            ).scalar_one()
            session.add(
                SpawnSettings(
                    guild_id=guild_pk,
                    user_id=None,
                    repos='["acme/widgets"]',
                    tools='["claude", "pi"]',
                    agent_count=3,
                    updated_at=datetime.now(UTC),
                )
            )
            session.commit()

        fake_container = SimpleNamespace(id="abcdef0123456789")
        fake_docker_client = MagicMock()
        fake_docker_client.containers.get.side_effect = Exception("not found")
        fake_docker_client.containers.run.return_value = fake_container

        # Explicit tools override; repos + agent_count come from the baseline.
        with (
            patch("worker_runtime._get_docker_client", AsyncMock(return_value=fake_docker_client)),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-spawn-rec2",
                [_fake_tool_use("spawn_worker", {"tools": ["claude", "codex"]})],
            )
        assert results[0].get("is_error") is not True, results[0]["content"]

        env = fake_docker_client.containers.run.call_args.kwargs["environment"]
        assert env["PIONEER_TOOLS"] == "claude,codex"  # call override wins
        assert env["PIONEER_REPOS"] == "acme/widgets"  # from baseline
        assert env["PIONEER_MAX_AGENTS"] == "3"  # from baseline

        # Spawning does not rewrite the baseline row.
        with _sync_session(db_session) as session:
            row = session.execute(select(SpawnSettings)).scalars().one()
        assert json.loads(row.tools) == ["claude", "pi"]
        assert json.loads(row.repos) == ["acme/widgets"]
        assert row.agent_count == 3

    async def test_spawn_worker_falls_back_to_guild_defaults(self, db_session):
        """spawn_worker with no repos uses the guild baseline spawn_settings row."""
        from models import SpawnSettings  # noqa: PLC0415

        insert_guild(db_session, "g-spawn-def")
        with _sync_session(db_session) as session:
            guild_pk = session.execute(
                select(col(Guild.id)).where(col(Guild.slug) == "g-spawn-def")
            ).scalar_one()
            session.add(
                SpawnSettings(
                    guild_id=guild_pk,
                    user_id=None,
                    repos='["acme/widgets"]',
                    tools='["claude"]',
                    agent_count=3,
                    updated_at=datetime.now(UTC),
                )
            )
            session.commit()

        fake_container = SimpleNamespace(id="abcdef0123456789")
        fake_docker_client = MagicMock()
        fake_docker_client.containers.get.side_effect = Exception("not found")
        fake_docker_client.containers.run.return_value = fake_container

        with (
            patch("worker_runtime._get_docker_client", AsyncMock(return_value=fake_docker_client)),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools("g-spawn-def", [_fake_tool_use("spawn_worker", {})])

        r = results[0]
        assert r.get("is_error") is not True, f"spawn_worker failed: {r['content']}"
        assert "acme/widgets" in r["content"]
        env = fake_docker_client.containers.run.call_args.kwargs["environment"]
        assert env["PIONEER_REPOS"] == "acme/widgets"
        assert env["PIONEER_MAX_AGENTS"] == "3"

    async def test_spawn_worker_ignores_the_chatting_users_settings(self, db_session):
        """A foreman-initiated spawn takes the guild baseline, not the personal
        spawn settings of whoever is talking to the foreman.

        The worker serves the guild's queue, so a member's own launch-form state
        — their repo subset, their tools, their env overrides — must not leak
        into it. The worker row stays unattributed for the same reason: it is
        what /foreman/env-vars resolves the worker's startup env against, so
        attributing it would re-introduce that member's env layer by the back
        door.
        """
        from models import SpawnSettings  # noqa: PLC0415

        insert_guild(db_session, "g-spawn-user")
        insert_member(db_session, "g-spawn-user", "gh-spawner")
        with _sync_session(db_session) as session:
            guild_pk = session.execute(
                select(col(Guild.id)).where(col(Guild.slug) == "g-spawn-user")
            ).scalar_one()
            session.add(
                SpawnSettings(
                    guild_id=guild_pk,
                    user_id=None,
                    repos='["acme/baseline"]',
                    tools='["claude"]',
                    agent_count=3,
                    env_vars={"SHARED": "guild"},
                    updated_at=datetime.now(UTC),
                )
            )
            session.add(
                SpawnSettings(
                    guild_id=guild_pk,
                    user_id="gh-spawner",
                    repos='["acme/mine"]',
                    tools='["pi"]',
                    env_vars={"SHARED": "user", "USER_ONLY": "u"},
                    updated_at=datetime.now(UTC),
                )
            )
            session.commit()

        fake_container = SimpleNamespace(id="abcdef0123456789")
        fake_docker_client = MagicMock()
        fake_docker_client.containers.get.side_effect = Exception("not found")
        fake_docker_client.containers.run.return_value = fake_container

        with (
            patch("worker_runtime._get_docker_client", AsyncMock(return_value=fake_docker_client)),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-spawn-user",
                [_fake_tool_use("spawn_worker", {})],
                user_id="gh-spawner",
            )
        assert results[0].get("is_error") is not True, results[0]["content"]

        env = fake_docker_client.containers.run.call_args.kwargs["environment"]
        assert env["PIONEER_REPOS"] == "acme/baseline"
        assert env["PIONEER_TOOLS"] == "claude"
        assert env["PIONEER_MAX_AGENTS"] == "3"
        assert env["SHARED"] == "guild"
        assert "USER_ONLY" not in env

        with _sync_session(db_session) as session:
            owner = session.execute(
                select(col(Worker.user_id)).where(col(Worker.guild_id) == guild_pk)
            ).scalar_one()
        assert owner is None

    async def test_spawn_worker_call_args_still_override_the_guild_baseline(self, db_session):
        """Explicit arguments are how a foreman spawn departs from the baseline —
        the escape hatch that makes the baseline-only default workable."""
        from models import SpawnSettings  # noqa: PLC0415

        insert_guild(db_session, "g-spawn-explicit")
        with _sync_session(db_session) as session:
            guild_pk = session.execute(
                select(col(Guild.id)).where(col(Guild.slug) == "g-spawn-explicit")
            ).scalar_one()
            session.add(
                SpawnSettings(
                    guild_id=guild_pk,
                    user_id=None,
                    repos='["acme/baseline"]',
                    tools='["claude"]',
                    agent_count=3,
                    updated_at=datetime.now(UTC),
                )
            )
            session.commit()

        fake_container = SimpleNamespace(id="abcdef0123456789")
        fake_docker_client = MagicMock()
        fake_docker_client.containers.get.side_effect = Exception("not found")
        fake_docker_client.containers.run.return_value = fake_container

        with (
            patch("worker_runtime._get_docker_client", AsyncMock(return_value=fake_docker_client)),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-spawn-explicit",
                [_fake_tool_use("spawn_worker", {"repos": ["acme/urgent"], "agent_count": 2})],
                user_id="gh-spawner",
            )
        assert results[0].get("is_error") is not True, results[0]["content"]

        env = fake_docker_client.containers.run.call_args.kwargs["environment"]
        assert env["PIONEER_REPOS"] == "acme/urgent"  # explicit arg wins
        assert env["PIONEER_MAX_AGENTS"] == "2"
        assert env["PIONEER_TOOLS"] == "claude"  # omitted -> baseline

    async def test_spawn_worker_errors_without_repos_or_defaults(self, db_session):
        """No repos in the call and no recorded defaults → clear error, no container."""
        insert_guild(db_session, "g-spawn-none")

        fake_docker_client = MagicMock()
        with (
            patch("worker_runtime._get_docker_client", AsyncMock(return_value=fake_docker_client)),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools("g-spawn-none", [_fake_tool_use("spawn_worker", {})])

        r = results[0]
        assert r.get("is_error") is True
        assert "no recorded spawn defaults" in r["content"]
        fake_docker_client.containers.run.assert_not_called()

    async def test_spawn_worker_rejects_when_guild_in_cooldown(self, db_session):
        """A guild that spawned a worker within the cooldown window is refused, no container started."""
        insert_guild(db_session, "g-spawn-cooldown")
        with _sync_session(db_session) as session:
            guild_pk = session.execute(
                select(col(Guild.id)).where(col(Guild.slug) == "g-spawn-cooldown")
            ).scalar_one()
            session.add(
                Worker(
                    id="w-cooldown-prior",
                    guild_id=guild_pk,
                    created_at=datetime.now(UTC) - timedelta(minutes=1),
                    started_at=datetime.now(UTC) - timedelta(minutes=1),
                )
            )
            session.commit()

        fake_docker_client = MagicMock()
        with (
            patch("worker_runtime._get_docker_client", AsyncMock(return_value=fake_docker_client)),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-spawn-cooldown",
                [_fake_tool_use("spawn_worker", {"repos": ["acme/widgets"]})],
            )

        r = results[0]
        assert r.get("is_error") is True
        assert "cooldown" in r["content"].lower()
        assert "4 minute" in r["content"]
        fake_docker_client.containers.run.assert_not_called()

    async def test_spawn_worker_allowed_after_cooldown_expires(self, db_session):
        """A guild whose last spawn is older than the cooldown window may spawn again."""
        insert_guild(db_session, "g-spawn-cooldown-ok")
        with _sync_session(db_session) as session:
            guild_pk = session.execute(
                select(col(Guild.id)).where(col(Guild.slug) == "g-spawn-cooldown-ok")
            ).scalar_one()
            session.add(
                Worker(
                    id="w-cooldown-ok-prior",
                    guild_id=guild_pk,
                    created_at=datetime.now(UTC) - timedelta(minutes=10),
                    started_at=datetime.now(UTC) - timedelta(minutes=10),
                )
            )
            session.commit()

        fake_container = SimpleNamespace(id="abcdef0123456789")
        fake_docker_client = MagicMock()
        fake_docker_client.containers.get.side_effect = Exception("not found")
        fake_docker_client.containers.run.return_value = fake_container
        with (
            patch("worker_runtime._get_docker_client", AsyncMock(return_value=fake_docker_client)),
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
        ):
            results = await exec_tools(
                "g-spawn-cooldown-ok",
                [_fake_tool_use("spawn_worker", {"repos": ["acme/widgets"]})],
            )

        r = results[0]
        assert r.get("is_error") is not True, f"spawn_worker failed: {r['content']}"
        fake_docker_client.containers.run.assert_called_once()


# ---------------------------------------------------------------------------
# 4. Tool result handling — serialisation, error capture, edge cases
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("db_session")
class TestExecToolsResultHandling:
    async def test_result_is_string(self, db_session):
        insert_guild(db_session, "g-res-str")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-res-str", [_fake_tool_use("create_task", {"name": "X", "description": "Y"})]
            )
        assert isinstance(results[0]["content"], str)

    async def test_github_no_token_returns_error_string(self, db_session):
        """GitHub tools must return a user-visible error when no token is available."""
        insert_guild(db_session, "g-gh-notoken")
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=None),
        ):
            results = await exec_tools(
                "g-gh-notoken", [_fake_tool_use("list_github_issues", {"repo": "org/repo"})]
            )
        assert "No GitHub token" in results[0]["content"]

    async def test_github_http_error_caught(self, db_session):
        """HTTP errors from GitHub API must be caught and returned as text, not raised."""
        import urllib.error

        insert_guild(db_session, "g-gh-httperr")
        http_err = urllib.error.HTTPError(
            url="https://api.github.com/repos/x/y/issues",
            code=404,
            msg="Not Found",
            hdrs=None,  # type: ignore[arg-type]
            fp=None,
        )
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._gh_api", side_effect=http_err),
        ):
            results = await exec_tools(
                "g-gh-httperr", [_fake_tool_use("list_github_issues", {"repo": "x/y"})]
            )
        assert "404" in results[0]["content"]
        assert "GitHub API error" in results[0]["content"]

    async def test_github_generic_exception_caught(self, db_session):
        """Unexpected exceptions from GitHub calls must be caught, not propagated."""
        insert_guild(db_session, "g-gh-exc")
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._gh_api", side_effect=RuntimeError("network down")),
        ):
            results = await exec_tools(
                "g-gh-exc", [_fake_tool_use("list_github_issues", {"repo": "x/y"})]
            )
        assert "GitHub error" in results[0]["content"]
        assert "network down" in results[0]["content"]

    async def test_list_github_issues_returns_json(self, db_session):
        insert_guild(db_session, "g-gh-issues")
        fake_issues = [
            {
                "number": 1,
                "title": "Bug A",
                "state": "open",
                "labels": [{"name": "bug"}],
                "assignees": [],
                "created_at": "2026-01-01T00:00:00Z",
            }
        ]
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._gh_api", return_value=fake_issues),
        ):
            results = await exec_tools(
                "g-gh-issues", [_fake_tool_use("list_github_issues", {"repo": "org/repo"})]
            )
        parsed = json.loads(results[0]["content"])
        assert len(parsed) == 1
        assert parsed[0]["number"] == 1
        assert parsed[0]["title"] == "Bug A"

    async def test_list_github_issues_filters_prs(self, db_session):
        """Issues with a pull_request key must be excluded from the result."""
        insert_guild(db_session, "g-gh-pr-filter")
        fake_issues = [
            {
                "number": 1,
                "title": "Issue",
                "state": "open",
                "labels": [],
                "assignees": [],
                "created_at": "2026-01-01T00:00:00Z",
            },
            {
                "number": 2,
                "title": "PR",
                "state": "open",
                "pull_request": {},
                "labels": [],
                "assignees": [],
                "created_at": "2026-01-01T00:00:00Z",
            },
        ]
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._gh_api", return_value=fake_issues),
        ):
            results = await exec_tools(
                "g-gh-pr-filter", [_fake_tool_use("list_github_issues", {"repo": "org/repo"})]
            )
        parsed = json.loads(results[0]["content"])
        assert len(parsed) == 1
        assert parsed[0]["number"] == 1

    async def test_get_github_issue_returns_body_and_comments(self, db_session):
        insert_guild(db_session, "g-gh-issue-detail")
        fake_issue = {
            "number": 42,
            "title": "The bug",
            "state": "open",
            "body": "It breaks",
            "labels": [{"name": "critical"}],
        }
        fake_comments = [{"user": {"login": "alice"}, "body": "I see it too"}]
        fake_sub_issues = [
            {"number": 43, "title": "Child A", "state": "open", "assignees": []},
        ]
        api_responses = iter([fake_issue, fake_comments, fake_sub_issues])
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._gh_api", side_effect=lambda *a, **kw: next(api_responses)),
        ):
            results = await exec_tools(
                "g-gh-issue-detail",
                [_fake_tool_use("get_github_issue", {"repo": "org/repo", "issue_number": 42})],
            )
        parsed = json.loads(results[0]["content"])
        assert parsed["number"] == 42
        assert parsed["body"] == "It breaks"
        assert parsed["comments"][0]["author"] == "alice"
        assert parsed["sub_issues"][0]["number"] == 43

    async def test_list_github_prs(self, db_session):
        insert_guild(db_session, "g-gh-prs")
        fake_prs = [
            {
                "number": 7,
                "title": "feat: add X",
                "state": "open",
                "head": {"ref": "feat/add-x"},
                "draft": False,
            }
        ]
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._gh_api", return_value=fake_prs),
        ):
            results = await exec_tools(
                "g-gh-prs", [_fake_tool_use("list_github_prs", {"repo": "org/repo"})]
            )
        parsed = json.loads(results[0]["content"])
        assert parsed[0]["number"] == 7
        assert parsed[0]["head"] == "feat/add-x"

    async def test_claim_github_issue(self, db_session):
        """Claim assigns, then swaps ps:ready + legacy devReady for ps:working (#1491)."""
        insert_guild(db_session, "g-gh-claim")
        issue = {"labels": [{"name": "devReady"}, {"name": "ps:ready"}, {"name": "bug"}]}
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "octouser")),
            patch("foreman.tools._gh_api", return_value=issue),
            patch("foreman.tools._gh_api_post", return_value={}) as post,
        ):
            results = await exec_tools(
                "g-gh-claim",
                [_fake_tool_use("claim_github_issue", {"repo": "org/repo", "issue_number": 99})],
            )
        assert "99" in results[0]["content"]
        assert "octouser" in results[0]["content"]
        calls = [
            (c.args[0], c.args[2], c.kwargs.get("method", "POST")) for c in post.call_args_list
        ]
        assert ("/repos/org/repo/issues/99/assignees", {"assignees": ["octouser"]}, "POST") in calls
        deleted = {path for path, _, method in calls if method == "DELETE"}
        assert deleted == {
            "/repos/org/repo/issues/99/labels/devReady",
            "/repos/org/repo/issues/99/labels/ps%3Aready",
        }
        assert ("/repos/org/repo/issues/99/labels", {"labels": ["ps:working"]}, "POST") in calls
        created = {body["name"] for path, body, _ in calls if path == "/repos/org/repo/labels"}
        assert "ps:ready" in created and "ps:reviewComplete" in created

    async def test_create_github_issue_returns_number_and_url(self, db_session):
        insert_guild(db_session, "g-gh-createissue")
        fake_response = {
            "number": 55,
            "html_url": "https://github.com/org/repo/issues/55",
            "title": "New issue",
        }
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._gh_api_post", return_value=fake_response),
        ):
            results = await exec_tools(
                "g-gh-createissue",
                [
                    _fake_tool_use(
                        "create_github_issue",
                        {"repo": "org/repo", "title": "New issue", "body": "Details here"},
                    )
                ],
            )
        parsed = json.loads(results[0]["content"])
        assert parsed["number"] == 55
        assert parsed["url"] == "https://github.com/org/repo/issues/55"

    async def test_search_github_issues_returns_items(self, db_session):
        insert_guild(db_session, "g-gh-search")
        fake_search = {
            "items": [
                {
                    "number": 3,
                    "title": "Match",
                    "state": "open",
                    "html_url": "https://github.com/org/repo/issues/3",
                    "labels": [],
                }
            ]
        }
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._gh_api", return_value=fake_search),
        ):
            results = await exec_tools(
                "g-gh-search",
                [
                    _fake_tool_use(
                        "search_github_issues", {"repo": "org/repo", "query": "match keyword"}
                    )
                ],
            )
        parsed = json.loads(results[0]["content"])
        assert parsed[0]["number"] == 3

    async def test_create_pr_returns_number_and_url(self, db_session):
        insert_guild(db_session, "g-gh-createpr")
        fake_pr = {
            "number": 88,
            "html_url": "https://github.com/org/repo/pull/88",
        }
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._create_pr_api", return_value=fake_pr) as mock_create,
        ):
            results = await exec_tools(
                "g-gh-createpr",
                [
                    _fake_tool_use(
                        "create_pr",
                        {
                            "repo": "org/repo",
                            "branch": "feature/x",
                            "title": "Add X",
                            "body": "Details",
                        },
                    )
                ],
            )
        parsed = json.loads(results[0]["content"])
        assert parsed["number"] == 88
        assert parsed["url"] == "https://github.com/org/repo/pull/88"
        assert parsed["base"] == "main"
        payload = mock_create.call_args[0][2]
        assert payload == {
            "title": "Add X",
            "body": "Details",
            "head": "feature/x",
            "base": "main",
        }

    async def test_create_pr_honors_explicit_base(self, db_session):
        insert_guild(db_session, "g-gh-createpr-base")
        fake_pr = {"number": 5, "html_url": "https://github.com/org/repo/pull/5"}
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._create_pr_api", return_value=fake_pr) as mock_create,
        ):
            await exec_tools(
                "g-gh-createpr-base",
                [
                    _fake_tool_use(
                        "create_pr",
                        {
                            "repo": "org/repo",
                            "branch": "feature/y",
                            "title": "Add Y",
                            "body": "Details",
                            "base": "develop",
                        },
                    )
                ],
            )
        payload = mock_create.call_args[0][2]
        assert payload["base"] == "develop"

    async def test_create_pr_friendly_error_propagates(self, db_session):
        """A RuntimeError raised by _create_pr_api (friendly message) surfaces as the tool error."""
        insert_guild(db_session, "g-gh-createpr-err")
        with (
            patch("foreman.tools.broadcast", new_callable=AsyncMock),
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch(
                "foreman.tools._create_pr_api",
                side_effect=RuntimeError(
                    "Branch 'feature/z' not found in org/repo — push the branch before calling "
                    "create_pr."
                ),
            ),
        ):
            results = await exec_tools(
                "g-gh-createpr-err",
                [
                    _fake_tool_use(
                        "create_pr",
                        {
                            "repo": "org/repo",
                            "branch": "feature/z",
                            "title": "Add Z",
                            "body": "Details",
                        },
                    )
                ],
            )
        assert results[0].get("is_error") is True
        assert "not found in org/repo" in results[0]["content"]

    async def test_fetch_devready_dedups_labels_and_filters_linked(self, db_session):
        """Pre-fetch merges label variants (dedup by number) and drops already-linked issues."""
        from foreman.runner import _fetch_devready_issues

        insert_guild(db_session, "g-devready")
        with _sync_session(db_session) as session:
            guild_pk = session.scalar(select(col(Guild.id)).where(col(Guild.slug) == "g-devready"))
            session.execute(
                update(Guild).where(col(Guild.id) == guild_pk).values(primary_repo="org/repo")
            )
            session.commit()

        def fake_gh_api(url, token):
            # Issue 3 carries both devReady and dev-ready; 4 is only under dev-ready;
            # 5 is already linked to an active task and must be filtered out.
            def issue(n, labels):
                return {
                    "number": n,
                    "title": f"Issue {n}",
                    "html_url": f"https://github.com/org/repo/issues/{n}",
                    "labels": [{"name": lbl} for lbl in labels],
                }

            if "ps%3Aready" in url:
                return {"items": [issue(6, ["ps:ready"])]}
            if "ps%3AneedsPlan" in url:
                return {"items": [issue(7, ["ps:needsPlan"])]}
            if "ps%3AneedsReview" in url:
                return {"items": [issue(8, ["ps:needsReview"])]}
            if "devReady" in url:
                return {"items": [issue(3, ["devReady"]), issue(5, ["devReady"])]}
            if "dev-ready" in url:
                return {"items": [issue(3, ["dev-ready"]), issue(4, ["dev-ready"])]}
            return {"items": []}

        with (
            patch("foreman.tools._guild_github_token", return_value=("tok", "user")),
            patch("foreman.tools._gh_api", side_effect=fake_gh_api),
            patch("foreman.tools._gh_api_post", return_value={}),
        ):
            lines = await _fetch_devready_issues("g-devready", {("org/repo", 5)})

        joined = "\n".join(lines)
        assert len(lines) == 5
        for number in (3, 4, 6, 7, 8):
            assert f"org/repo#{number}" in joined
        assert "#5" not in joined

    async def test_unknown_tool_returns_helpful_error(self, db_session):
        """An unknown tool name returns an is_error result listing available tools.

        The ForemanTool registry (issue #1235) replaced the old dispatch chain.
        Unrecognised tool names now produce a descriptive error instead of silently
        returning empty content.
        """
        insert_guild(db_session, "g-empty-res")
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools("g-empty-res", [_fake_tool_use("unknown_tool_xyz", {})])
        r = results[0]
        assert r.get("is_error"), "Unknown tool must produce an error result"
        assert "unknown_tool_xyz" in r["content"]
        assert "available" in r["content"].lower()

    async def test_large_result_is_a_string(self, db_session):
        """Even a large JSON result from get_task_status must be a plain string."""
        insert_guild(db_session, "g-large-res")
        _insert_worker(db_session, "g-large-res", "w-large")
        _insert_task(db_session, "t-large1", "g-large-res", "w-large")
        # Insert many log lines

        now = datetime.now(UTC)
        with _sync_session(db_session) as session:
            for _i in range(50):
                session.add(
                    TaskLog(
                        task_id="t-large1",
                        timestamp=now,
                        line="x" * 200,
                        worker_id="w-large",
                    )
                )
            session.commit()
        with patch("foreman.tools.broadcast", new_callable=AsyncMock):
            results = await exec_tools(
                "g-large-res",
                [_fake_tool_use("get_task_status", {"task_id": "t-large1", "log_lines": 50})],
            )
        assert isinstance(results[0]["content"], str)
        parsed = json.loads(results[0]["content"])
        assert len(parsed["recent_logs"]) == 50


class TestCreatePrApi:
    """_create_pr_api translates GitHub's generic 422 bodies into specific,
    foreman-facing error messages for the common create_pr failure modes."""

    @staticmethod
    def _http_error(code, body_dict, reason="Unprocessable Entity"):
        import io
        import urllib.error

        body = json.dumps(body_dict).encode() if body_dict is not None else b""
        return urllib.error.HTTPError(
            url="https://api.github.com/repos/org/repo/pulls",
            code=code,
            msg=reason,
            hdrs=None,
            fp=io.BytesIO(body),
        )

    def test_success_returns_parsed_json(self):
        from foreman.tools import _create_pr_api

        fake_pr = {"number": 1, "html_url": "https://github.com/org/repo/pull/1"}
        fake_resp = MagicMock()
        fake_resp.read.return_value = json.dumps(fake_pr).encode()
        fake_resp.status = 201
        fake_resp.headers = {}
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False
        with patch("urllib.request.urlopen", return_value=fake_resp):
            result = _create_pr_api(
                "org/repo", "tok", {"title": "t", "body": "b", "head": "feat", "base": "main"}
            )
        assert result == fake_pr

    def test_branch_not_found(self):
        from foreman.tools import _create_pr_api

        err = self._http_error(
            422,
            {
                "message": "Validation Failed",
                "errors": [{"resource": "PullRequest", "field": "head", "code": "invalid"}],
            },
        )
        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RuntimeError, match="not found in org/repo"):
                _create_pr_api(
                    "org/repo",
                    "tok",
                    {"title": "t", "body": "b", "head": "no-such-branch", "base": "main"},
                )

    def test_base_branch_not_found(self):
        from foreman.tools import _create_pr_api

        err = self._http_error(
            422,
            {
                "message": "Validation Failed",
                "errors": [{"resource": "PullRequest", "field": "base", "code": "invalid"}],
            },
        )
        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RuntimeError, match="Base branch"):
                _create_pr_api(
                    "org/repo",
                    "tok",
                    {"title": "t", "body": "b", "head": "feat", "base": "no-such-base"},
                )

    def test_no_commits_between_branches(self):
        from foreman.tools import _create_pr_api

        err = self._http_error(
            422,
            {
                "message": "Validation Failed",
                "errors": [
                    {
                        "resource": "PullRequest",
                        "code": "custom",
                        "message": "No commits between main and feat",
                    }
                ],
            },
        )
        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RuntimeError, match="No changes between"):
                _create_pr_api(
                    "org/repo", "tok", {"title": "t", "body": "b", "head": "feat", "base": "main"}
                )

    def test_pr_already_exists(self):
        from foreman.tools import _create_pr_api

        err = self._http_error(
            422,
            {
                "message": "A pull request already exists for org:feat.",
                "errors": [],
            },
        )
        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RuntimeError, match="already exists"):
                _create_pr_api(
                    "org/repo", "tok", {"title": "t", "body": "b", "head": "feat", "base": "main"}
                )

    def test_repo_not_found(self):
        from foreman.tools import _create_pr_api

        err = self._http_error(404, {"message": "Not Found"}, reason="Not Found")
        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RuntimeError, match="not found, or token lacks access"):
                _create_pr_api(
                    "org/repo", "tok", {"title": "t", "body": "b", "head": "feat", "base": "main"}
                )

    def test_generic_422_falls_back_to_message(self):
        from foreman.tools import _create_pr_api

        err = self._http_error(422, {"message": "Something else went wrong", "errors": []})
        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RuntimeError, match="Something else went wrong"):
                _create_pr_api(
                    "org/repo", "tok", {"title": "t", "body": "b", "head": "feat", "base": "main"}
                )


# ---------------------------------------------------------------------------
# 5. Foreman history (_load_history and _save_turn)
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("db_session")
class TestForemanHistory:
    async def test_load_history_empty(self, db_session):
        insert_guild(db_session, "g-hist-empty")
        msgs = await _load_history("g-hist-empty", "u-1")
        assert msgs == []

    async def test_save_and_load_single_user_turn(self, db_session):
        insert_guild(db_session, "g-hist-one")
        await _save_turn("g-hist-one", "u-1", "user", "Hello foreman")
        msgs = await _load_history("g-hist-one", "u-1")
        assert len(msgs) == 1
        assert msgs[0]["role"] == "user"
        assert msgs[0]["content"] == "Hello foreman"

    async def test_history_starts_with_user_role(self, db_session):
        """Loaded messages must always begin with a user turn."""
        insert_guild(db_session, "g-hist-start")
        await _save_turn("g-hist-start", "u-1", "assistant", "Hi")
        await _save_turn("g-hist-start", "u-1", "user", "Hello")
        msgs = await _load_history("g-hist-start", "u-1")
        assert msgs[0]["role"] == "user"

    async def test_sliding_window_keeps_last_5_human_turns(self, db_session):
        """History window keeps the last 5 non-tool-response user turns."""
        insert_guild(db_session, "g-hist-window")
        for i in range(7):
            await _save_turn("g-hist-window", "u-1", "user", f"Message {i}")
            await _save_turn("g-hist-window", "u-1", "assistant", f"Reply {i}")
        msgs = await _load_history("g-hist-window", "u-1")
        user_turns = [m for m in msgs if m["role"] == "user"]
        assert len(user_turns) <= 5

    async def test_tool_response_turns_included_with_parent(self, db_session):
        """Tool-result user turns must be included alongside the assistant turn that requested them."""
        insert_guild(db_session, "g-hist-tool")
        await _save_turn("g-hist-tool", "u-1", "user", "Do something")
        asst_id = await _save_turn(
            "g-hist-tool",
            "u-1",
            "assistant",
            [{"type": "tool_use", "id": "tu-1", "name": "create_task"}],
        )
        await _save_turn(
            "g-hist-tool",
            "u-1",
            "user",
            [{"type": "tool_result", "tool_use_id": "tu-1", "content": "ok"}],
            is_tool_response=True,
            parent_id=asst_id,
        )
        msgs = await _load_history("g-hist-tool", "u-1")
        roles = [m["role"] for m in msgs]
        assert "user" in roles
        assert "assistant" in roles

    async def test_history_isolated_per_user(self, db_session):
        """Turns from different user_ids must not bleed into each other."""
        insert_guild(db_session, "g-hist-iso")
        await _save_turn("g-hist-iso", "u-alice", "user", "Alice message")
        await _save_turn("g-hist-iso", "u-bob", "user", "Bob message")
        alice_msgs = await _load_history("g-hist-iso", "u-alice")
        bob_msgs = await _load_history("g-hist-iso", "u-bob")
        assert all("Alice" in json.dumps(m) for m in alice_msgs)
        assert all("Bob" in json.dumps(m) for m in bob_msgs)
        assert not any("Bob" in json.dumps(m) for m in alice_msgs)
        assert not any("Alice" in json.dumps(m) for m in bob_msgs)

    async def test_system_turns_excluded_from_load_history(self, db_session):
        """System turns must be saved to the DB but never appear in messages returned
        by _load_history — the Anthropic API requires system as a separate top-level
        parameter, not a message in the conversation array."""
        insert_guild(db_session, "g-hist-sys")
        await _save_turn("g-hist-sys", "u-1", "system", "You are the Foreman AI.")
        await _save_turn("g-hist-sys", "u-1", "user", "Hello foreman")
        msgs = await _load_history("g-hist-sys", "u-1")
        assert all(m["role"] != "system" for m in msgs)
        assert len(msgs) == 1
        assert msgs[0]["role"] == "user"
        assert msgs[0]["content"] == "Hello foreman"

    async def test_system_turns_visible_in_get_foreman_history(self, db_session):
        """System turns excluded from the API messages list must still be retrievable
        via get_foreman_history for auditing and debugging."""
        from foreman.runner import get_foreman_history

        insert_guild(db_session, "g-hist-sys2")
        await _save_turn("g-hist-sys2", "u-1", "system", "System prompt content")
        await _save_turn("g-hist-sys2", "u-1", "user", "Human message")
        history = await get_foreman_history("g-hist-sys2", "u-1")
        # System turn is surfaced via the dedicated "system" key, not in messages[]
        assert history["system"] == "System prompt content"
        roles = [t["role"] for t in history["messages"]]
        assert "user" in roles
        assert "system" not in roles
        assert len(history["messages"]) == 1

    async def test_system_turns_not_counted_in_sliding_window(self, db_session):
        """System turns interspersed with human turns must not affect the 5-turn
        sliding window — only non-tool-response user turns count."""
        insert_guild(db_session, "g-hist-sys3")
        for i in range(7):
            await _save_turn("g-hist-sys3", "u-1", "system", f"System prompt {i}")
            await _save_turn("g-hist-sys3", "u-1", "user", f"Human message {i}")
            await _save_turn("g-hist-sys3", "u-1", "assistant", f"Reply {i}")
        msgs = await _load_history("g-hist-sys3", "u-1")
        user_turns = [m for m in msgs if m["role"] == "user"]
        assert len(user_turns) <= 5
        assert all(m["role"] != "system" for m in msgs)

    async def test_system_turn_only_returns_empty_history(self, db_session):
        """If the only saved turn is a system turn, _load_history must return []."""
        insert_guild(db_session, "g-hist-sys4")
        await _save_turn("g-hist-sys4", "u-1", "system", "Orphaned system prompt")
        msgs = await _load_history("g-hist-sys4", "u-1")
        assert msgs == []

    async def test_tool_use_and_tool_result_saved_and_loaded(self, db_session):
        """Full tool-use / tool-result round-trip: assistant turn containing a
        tool_use block paired with a user tool_result turn must survive a DB
        round-trip and come back with the correct roles and content types."""
        insert_guild(db_session, "g-hist-toolrt")
        await _save_turn("g-hist-toolrt", "u-1", "user", "Please create a task")
        asst_id = await _save_turn(
            "g-hist-toolrt",
            "u-1",
            "assistant",
            [
                {"type": "text", "text": "Sure, creating task now."},
                {"type": "tool_use", "id": "tu-42", "name": "create_task", "input": {"name": "T"}},
            ],
        )
        await _save_turn(
            "g-hist-toolrt",
            "u-1",
            "user",
            [{"type": "tool_result", "tool_use_id": "tu-42", "content": "Created t-xyz"}],
            is_tool_response=True,
            parent_id=asst_id,
        )
        msgs = await _load_history("g-hist-toolrt", "u-1")
        assert len(msgs) == 3
        assert msgs[0]["role"] == "user"
        assert msgs[1]["role"] == "assistant"
        asst_content = msgs[1]["content"]
        tool_uses = [b for b in asst_content if isinstance(b, dict) and b.get("type") == "tool_use"]
        assert len(tool_uses) == 1
        assert tool_uses[0]["id"] == "tu-42"
        assert msgs[2]["role"] == "user"
        tool_results = [
            b for b in msgs[2]["content"] if isinstance(b, dict) and b.get("type") == "tool_result"
        ]
        assert len(tool_results) == 1
        assert tool_results[0]["tool_use_id"] == "tu-42"
        assert tool_results[0]["content"] == "Created t-xyz"

    async def test_save_turn_persists_task_id(self, db_session):
        """task_id passed to _save_turn must be stored on the ForemanTurn row."""
        insert_guild(db_session, "g-hist-taskid")
        insert_task(db_session, "g-hist-taskid", "t-taskid1")
        await _save_turn("g-hist-taskid", "u-1", "user", "Hello", task_id="t-taskid1")
        with _sync_session(db_session) as session:
            turn = session.scalar(select(ForemanTurn).order_by(col(ForemanTurn.id).desc()).limit(1))
        assert turn is not None
        assert turn.task_id == "t-taskid1"

    async def test_save_turn_task_id_none_by_default(self, db_session):
        """When task_id is not provided, ForemanTurn.task_id must be NULL."""
        insert_guild(db_session, "g-hist-taskid-null")
        await _save_turn("g-hist-taskid-null", "u-1", "user", "Hello")
        with _sync_session(db_session) as session:
            turn = session.scalar(select(ForemanTurn).order_by(col(ForemanTurn.id).desc()).limit(1))
        assert turn is not None
        assert turn.task_id is None


# ---------------------------------------------------------------------------
# 6. _summarize_task — issue #95
# ---------------------------------------------------------------------------


class TestSummarizeTask:
    """Terminal tasks are summarised/excluded; non-terminal tasks are kept in full."""

    _24H = 86_400
    # finished_at is now stamped at finalize time (== finish instant), so there is
    # no window to subtract: `self._iso(self._TTL - N)` resolves to `now - N`.
    _TTL = 0

    def _now_ts(self):
        return datetime.now(UTC).timestamp()

    def _cutoff_ts(self):
        """The cutoff used in production: now minus 24 h."""
        return self._now_ts() - self._24H

    def _iso(self, delta_secs: float) -> str:
        """Return an ISO timestamp offset by *delta_secs* from now."""
        from datetime import timedelta

        dt = datetime.now(UTC) + timedelta(seconds=delta_secs)
        return dt.isoformat()

    def test_non_terminal_task_returned_unchanged(self):
        task = {"id": "t-1", "state": "working", "description": "Do work", "branch": "main"}
        result = _summarize_task(task, self._cutoff_ts())
        assert result == task

    def test_pending_task_returned_unchanged(self):
        task = {"id": "t-2", "state": "pending", "description": "Pending work"}
        result = _summarize_task(task, self._cutoff_ts())
        assert result == task

    def test_awaiting_review_task_returned_unchanged(self):
        task = {"id": "t-3", "state": "awaiting-review", "description": "Review me"}
        result = _summarize_task(task, self._cutoff_ts())
        assert result == task

    def test_done_task_within_24h_strips_description(self):
        task = {
            "id": "t-4",
            "state": "done",
            "description": "Implement OAuth",
            "branch": "claude/feat",
            "pr_url": "https://github.com/x/y/pull/42",
            # finished 1 hour ago → finished_at = now + (TTL - 3600)
            "finished_at": self._iso(self._TTL - 3600),
        }
        result = _summarize_task(task, self._cutoff_ts())
        assert result is not None
        assert "description" not in result
        assert result["id"] == "t-4"
        assert result["state"] == "done"
        assert result["branch"] == "claude/feat"

    def test_failed_task_within_24h_strips_description(self):
        task = {
            "id": "t-5",
            "state": "failed",
            "description": "Big description text",
            # finished 30 min ago → finished_at = now + (TTL - 1800)
            "finished_at": self._iso(self._TTL - 1800),
        }
        result = _summarize_task(task, self._cutoff_ts())
        assert result is not None
        assert "description" not in result

    def test_cancelled_task_within_24h_strips_description(self):
        task = {
            "id": "t-6",
            "state": "cancelled",
            "description": "Cancelled work",
            # finished 2 hours ago → finished_at = now + (TTL - 7200)
            "finished_at": self._iso(self._TTL - 7200),
        }
        result = _summarize_task(task, self._cutoff_ts())
        assert result is not None
        assert "description" not in result

    def test_done_task_older_than_24h_excluded(self):
        task = {
            "id": "t-7",
            "state": "done",
            "description": "Old work",
            # finished 25 hours ago → finished_at = now + (TTL - 24H - 3600)
            "finished_at": self._iso(self._TTL - self._24H - 3600),
        }
        result = _summarize_task(task, self._cutoff_ts())
        assert result is None

    def test_failed_task_older_than_24h_excluded(self):
        task = {
            "id": "t-8",
            "state": "failed",
            "description": "Old fail",
            # finished 48 hours ago → finished_at = now + (TTL - 2*24H)
            "finished_at": self._iso(self._TTL - self._24H * 2),
        }
        result = _summarize_task(task, self._cutoff_ts())
        assert result is None

    def test_terminal_task_no_finished_at_included(self):
        """Terminal task with no finished_at cannot be aged out — include it."""
        task = {"id": "t-9", "state": "done", "description": "Unknown age", "finished_at": None}
        result = _summarize_task(task, self._cutoff_ts())
        assert result is not None
        assert "description" not in result

    def test_terminal_task_invalid_finished_at_included(self):
        """Malformed finished_at should not cause exclusion."""
        task = {"id": "t-10", "state": "done", "description": "Bad ts", "finished_at": "not-a-date"}
        result = _summarize_task(task, self._cutoff_ts())
        assert result is not None
        assert "description" not in result

    def test_exactly_24h_plus_1s_boundary_excluded(self):
        """Tasks finished exactly 24h + 1s ago should be excluded."""
        task = {
            "id": "t-11",
            "state": "done",
            "description": "Boundary",
            # finished 24h+1s ago → finished_at = now + (TTL - 24H - 1)
            "finished_at": self._iso(self._TTL - self._24H - 1),
        }
        result = _summarize_task(task, self._cutoff_ts())
        assert result is None

    def test_non_terminal_task_keeps_description(self):
        task = {"id": "t-12", "state": "working", "description": "Active work"}
        result = _summarize_task(task, self._cutoff_ts())
        assert result["description"] == "Active work"


# ---------------------------------------------------------------------------
# 7. truncate_tool_result — issue #96
# ---------------------------------------------------------------------------


class TestTruncateToolResult:
    def test_short_content_unchanged(self):
        content = "x" * 100
        assert truncate_tool_result(content) == content

    def test_content_at_limit_unchanged(self):
        content = "x" * MAX_TOOL_RESULT_CHARS
        assert truncate_tool_result(content) == content

    def test_content_over_limit_truncated(self):
        content = "x" * (MAX_TOOL_RESULT_CHARS + 500)
        result = truncate_tool_result(content)
        assert len(result) > MAX_TOOL_RESULT_CHARS  # includes the suffix
        assert result.startswith("x" * MAX_TOOL_RESULT_CHARS)
        assert "[TRUNCATED" in result
        assert "500 chars omitted" in result

    def test_truncation_marker_format(self):
        content = "a" * (MAX_TOOL_RESULT_CHARS + 1)
        result = truncate_tool_result(content)
        assert result.endswith("\n\n[TRUNCATED — 1 chars omitted]")

    def test_empty_string_unchanged(self):
        assert truncate_tool_result("") == ""

    def test_custom_max_chars(self):
        content = "y" * 200
        result = truncate_tool_result(content, max_chars=100)
        assert result == "y" * 100 + "\n\n[TRUNCATED — 100 chars omitted]"

    def test_just_under_limit_unchanged(self):
        content = "z" * (MAX_TOOL_RESULT_CHARS - 1)
        assert truncate_tool_result(content) == content

    def test_truncated_result_ends_with_correct_marker(self):
        """Issue #780: truncated results must end with a marker stating exactly
        how many characters were omitted, so the Foreman AI knows the data is partial."""
        extra = 1234
        content = "q" * (MAX_TOOL_RESULT_CHARS + extra)
        result = truncate_tool_result(content)
        assert result.endswith(f"[TRUNCATED — {extra} chars omitted]")


# ---------------------------------------------------------------------------
# 8. prune_history — issue #98
# ---------------------------------------------------------------------------


class TestPruneHistory:
    def _make_messages(self, n: int) -> list[dict]:
        """Return n alternating user/assistant messages, starting with user."""
        msgs = []
        for i in range(n):
            role = "user" if i % 2 == 0 else "assistant"
            msgs.append({"role": role, "content": f"message {i}"})
        return msgs

    def test_short_history_unchanged(self):
        msgs = self._make_messages(10)
        result = prune_history(msgs)
        assert result == msgs

    def test_exactly_max_unchanged(self):
        msgs = self._make_messages(MAX_HISTORY_MESSAGES)
        result = prune_history(msgs)
        assert result == msgs

    def test_over_limit_drops_oldest(self):
        msgs = self._make_messages(MAX_HISTORY_MESSAGES + 4)
        result = prune_history(msgs)
        assert len(result) <= MAX_HISTORY_MESSAGES

    def test_over_limit_keeps_newest(self):
        msgs = self._make_messages(MAX_HISTORY_MESSAGES + 2)
        result = prune_history(msgs)
        # Last message should be the last of the original list (or shifted by role fix)
        original_last = msgs[-1]["content"]
        assert any(m["content"] == original_last for m in result)

    def test_result_starts_with_user_turn(self):
        # Build list where pruning to last N would start with assistant
        msgs = []
        for i in range(MAX_HISTORY_MESSAGES + 3):
            msgs.append({"role": "user", "content": f"u{i}"})
            msgs.append({"role": "assistant", "content": f"a{i}"})
        # After pruning to MAX_HISTORY_MESSAGES, the first entry might be assistant
        result = prune_history(msgs)
        assert result[0]["role"] == "user"

    def test_empty_list_unchanged(self):
        assert prune_history([]) == []

    def test_single_user_message_unchanged(self):
        msgs = [{"role": "user", "content": "hello"}]
        assert prune_history(msgs) == msgs

    def test_custom_max_messages(self):
        msgs = self._make_messages(10)
        result = prune_history(msgs, max_messages=4)
        assert len(result) <= 4
        assert result[0]["role"] == "user"

    def test_system_prompt_effectively_preserved(self):
        """Messages within the window are all kept; oldest beyond window are dropped.

        The system prompt is passed as a separate ``system=`` parameter in the
        Anthropic API call and is never part of the messages list, so it is
        automatically unaffected by pruning.
        """
        msgs = self._make_messages(MAX_HISTORY_MESSAGES + 5)
        result = prune_history(msgs)
        # First message in result must be user (API requirement)
        assert result[0]["role"] == "user"
        # We kept at most MAX_HISTORY_MESSAGES entries
        assert len(result) <= MAX_HISTORY_MESSAGES
