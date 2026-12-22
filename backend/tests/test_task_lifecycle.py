"""Tests for backend/task_lifecycle.py — the one finalize implementation.

Five call sites used to have their own copy (foreman finalize_task tool, the
closed-issue sweep, the PR-merged and PR-closed webhooks, and the UI button) and
they had drifted apart. These tests pin the behaviour they now all share: lock
release, queued-event purge, TOCTOU safety, and the phase='issue' cascade.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import database as database_module  # noqa: E402
from _test_config import TEST_DATABASE_URL  # noqa: E402
from auth_deps import get_guild_pk  # noqa: E402
from database import get_db  # noqa: E402
from helpers import (  # noqa: E402
    _sync_session,
    create_db,
    insert_guild,
    insert_task,
    insert_worker,
)
from models import Lock, Task, TaskEvent  # noqa: E402
from sqlalchemy import insert, select  # noqa: E402
from sqlmodel import col  # noqa: E402
from task_lifecycle import TERMINAL_STATES, finalize_closed_issue, finalize_task  # noqa: E402


@pytest.fixture()
def db_url(monkeypatch):
    """Fresh PostgreSQL test database, same shape as test_foreman.db_session."""
    from helpers import truncate_all

    create_db(TEST_DATABASE_URL)
    truncate_all(TEST_DATABASE_URL)
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    engine = create_async_engine(TEST_DATABASE_URL, echo=False, poolclass=NullPool)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(database_module, "AsyncSessionLocal", session_factory)
    yield TEST_DATABASE_URL


def _seed(db_url: str, guild: str, task_id: str, **task_kwargs) -> None:
    insert_guild(db_url, guild)
    insert_worker(db_url, guild, "w-1", state="idle")
    insert_task(db_url, guild, task_id, worker_id="w-1", state="working", **task_kwargs)


def _hold_lock(db_url: str, task_id: str) -> None:
    with _sync_session(db_url) as session:
        session.execute(
            insert(Lock).values(key=f"task:{task_id}", owner=task_id, acquired_at=datetime.now(UTC))
        )
        session.commit()


def _queue_event(db_url: str, task_id: str) -> None:
    with _sync_session(db_url) as session:
        session.execute(
            insert(TaskEvent).values(
                task_id=task_id,
                event_type="pending-followup",
                payload_json=json.dumps({"instructions": "later"}),
                created_at=datetime.now(UTC),
            )
        )
        session.commit()


def _read(db_url: str, task_id: str) -> tuple[str, datetime | None]:
    with _sync_session(db_url) as session:
        return session.execute(
            select(col(Task.state), col(Task.finished_at)).where(col(Task.id) == task_id)
        ).one()


def _counts(db_url: str, task_id: str) -> tuple[int, int]:
    """(lock rows, queued event rows) for *task_id*."""
    with _sync_session(db_url) as session:
        locks = session.execute(
            select(col(Lock.id)).where(col(Lock.key) == f"task:{task_id}")
        ).all()
        events = session.execute(
            select(col(TaskEvent.id)).where(col(TaskEvent.task_id) == task_id)
        ).all()
    return len(locks), len(events)


async def _finalize(db_url: str, guild: str, task_id: str, outcome: str = "done"):
    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, guild)
        return await finalize_task(
            db, guild_pk=guild_pk, guild_id=guild, task_id=task_id, outcome=outcome
        )
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Terminal-state vocabulary
# ---------------------------------------------------------------------------


def test_terminal_states_include_error():
    """Three of the old inline copies were ("done", "failed", "cancelled") — a task
    a worker reported as 'error' looked non-terminal to them."""
    assert TERMINAL_STATES == frozenset({"done", "failed", "cancelled", "error"})


def test_terminal_state_vocabulary_is_not_respelled():
    """No module may re-spell the tuple inline; import TERMINAL_STATES instead."""
    import pathlib

    backend = pathlib.Path(__file__).resolve().parent.parent
    offenders = [
        str(p.relative_to(backend))
        for p in backend.rglob("*.py")
        if "tests" not in p.parts
        and p.name != "task_lifecycle.py"  # the one definition lives here
        and '"done", "failed", "cancelled"' in p.read_text()
    ]
    assert offenders == []


# ---------------------------------------------------------------------------
# Worker task-update
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "issue_number", "archived"),
    [
        ("failed", 42, True),
        ("error", 42, True),
        ("cancelled", 42, True),
        ("done", None, True),
        ("done", 42, False),
        ("working", None, False),
    ],
)
async def test_worker_update_applies_archival_policy(
    db_url, monkeypatch, state, issue_number, archived
):
    from unittest.mock import AsyncMock, Mock

    import ws_handlers
    from ws_types import TaskUpdateMsg

    _seed(db_url, "g-worker-archive", "t-worker-archive", issue_number=issue_number)
    _hold_lock(db_url, "t-worker-archive")
    _queue_event(db_url, "t-worker-archive")
    monkeypatch.setattr(ws_handlers, "broadcast_msg", AsyncMock())
    monkeypatch.setattr(ws_handlers, "ensure_poll_loop", Mock())
    monkeypatch.setattr(ws_handlers.triggers, "trigger_foreman", AsyncMock())
    monkeypatch.setattr(ws_handlers, "spawn", lambda coro, **kwargs: coro.close())

    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, "g-worker-archive")
        ctx = ws_handlers.WSContext(
            websocket=Mock(), guild_id="g-worker-archive", guild_pk=guild_pk, db=db
        )
        await ws_handlers.handle_task_update(
            ctx, TaskUpdateMsg(taskId="t-worker-archive", workerId="w-1", state=state)
        )
    finally:
        await db.close()

    saved_state, finished_at = _read(db_url, "t-worker-archive")
    assert saved_state == state
    assert (finished_at is not None) == archived
    assert _counts(db_url, "t-worker-archive") == ((1, 1) if state == "working" else (0, 0))
    update = ws_handlers.broadcast_msg.call_args.args[1]
    assert update.finishedAt == (finished_at.isoformat() if finished_at else None)
    if state == "error":
        message = ws_handlers.triggers.trigger_foreman.call_args.args[2]
        assert "later" in message


@pytest.mark.parametrize("outcome", sorted(TERMINAL_STATES))
@pytest.mark.parametrize("progress_state", ["working", "pending", "awaiting-review", None])
async def test_late_worker_progress_preserves_terminal_task(
    db_url, monkeypatch, outcome, progress_state
):
    from unittest.mock import AsyncMock, Mock

    import ws_handlers
    from ws_types import TaskUpdateMsg

    task_id = "t-late-progress"
    guild = "g-late-progress"
    _seed(db_url, guild, task_id)
    _hold_lock(db_url, task_id)
    _queue_event(db_url, task_id)
    await _finalize(db_url, guild, task_id, outcome)
    original = _read(db_url, task_id)
    assert original[0] == outcome
    assert original[1] is not None
    assert _counts(db_url, task_id) == (0, 0)

    monkeypatch.setattr(ws_handlers, "broadcast_msg", AsyncMock())
    monkeypatch.setattr(ws_handlers, "ensure_poll_loop", Mock())
    monkeypatch.setattr(ws_handlers.triggers, "trigger_foreman", AsyncMock())
    monkeypatch.setattr(ws_handlers, "spawn", lambda coro, **kwargs: coro.close())
    payload = {"taskId": task_id, "branch": "late-branch", "worktreePath": "/tmp/late"}
    if progress_state is not None:
        payload["state"] = progress_state
    db = await get_db()
    try:
        ctx = ws_handlers.WSContext(
            websocket=Mock(), guild_id=guild, guild_pk=await get_guild_pk(db, guild), db=db
        )
        await ws_handlers.handle_task_update(ctx, TaskUpdateMsg(**payload))
    finally:
        await db.close()

    assert _read(db_url, task_id) == original
    assert _counts(db_url, task_id) == (0, 0)
    with _sync_session(db_url) as session:
        saved = session.execute(
            select(Task.branch, Task.worktree_path).where(col(Task.id) == task_id)
        ).one()
    assert saved == ("late-branch", "/tmp/late")
    broadcast = ws_handlers.broadcast_msg.call_args.args[1]
    if progress_state is not None:
        assert broadcast.state == outcome
        assert broadcast.finishedAt == original[1].isoformat()
    else:
        assert "state" not in broadcast.model_fields_set
    ws_handlers.triggers.trigger_foreman.assert_not_awaited()


# ---------------------------------------------------------------------------
# finalize_task
# ---------------------------------------------------------------------------


class TestFinalizeTask:
    @pytest.mark.parametrize("reason", ["pr_merged", "pr_closed_unmerged"])
    @pytest.mark.parametrize("issue_open", [True, False])
    async def test_pr_completion_reason_is_atomic_and_broadcast(
        self, db_url, monkeypatch, reason, issue_open
    ):
        from unittest.mock import AsyncMock

        import task_lifecycle

        _seed(
            db_url,
            "g-reason",
            "t-reason",
            issue_number=7 if issue_open else None,
            issue_state="open" if issue_open else None,
        )
        _hold_lock(db_url, "t-reason")
        _queue_event(db_url, "t-reason")
        broadcast = AsyncMock()
        monkeypatch.setattr(task_lifecycle, "broadcast_msg", broadcast)
        db = await get_db()
        try:
            pk = await get_guild_pk(db, "g-reason")
            result = await finalize_task(
                db,
                guild_pk=pk,
                guild_id="g-reason",
                task_id="t-reason",
                completion_reason=reason,
            )
            assert result.finalized
            duplicate = await finalize_task(
                db, guild_pk=pk, guild_id="g-reason", task_id="t-reason", outcome="failed"
            )
            assert duplicate.status == "already_terminal"
        finally:
            await db.close()
        with _sync_session(db_url) as session:
            task = session.get(Task, "t-reason")
            assert task.state == "done"
            assert task.completion_reason == reason
            assert (task.finished_at is None) == issue_open
        assert _counts(db_url, "t-reason") == (0, 0)
        assert broadcast.await_count == 2
        update = broadcast.call_args_list[1].args[1]
        assert update.state == "done"
        assert update.completionReason == reason

    @pytest.mark.parametrize("state", ["done", "failed", "cancelled", "error"])
    async def test_late_pr_outcomes_only_update_metadata(self, db_url, monkeypatch, state):
        from unittest.mock import AsyncMock

        import task_lifecycle

        _seed(db_url, "g-late", "t-late")
        await _finalize(db_url, "g-late", "t-late", outcome=state)
        original = _read(db_url, "t-late")
        broadcast = AsyncMock()
        labels = AsyncMock()
        monkeypatch.setattr(task_lifecycle, "broadcast_msg", broadcast)
        monkeypatch.setattr(task_lifecycle, "finalize_issue_phase", labels)
        db = await get_db()
        try:
            pk = await get_guild_pk(db, "g-late")
            for reason in ("pr_closed_unmerged", "pr_merged", "pr_merged", "pr_closed_unmerged"):
                result = await finalize_task(
                    db,
                    guild_pk=pk,
                    guild_id="g-late",
                    task_id="t-late",
                    completion_reason=reason,
                )
                assert result.status == "already_terminal"
                assert _read(db_url, "t-late") == original
                with _sync_session(db_url) as session:
                    expected = "pr_closed_unmerged" if broadcast.await_count == 1 else "pr_merged"
                    assert session.get(Task, "t-late").completion_reason == expected
        finally:
            await db.close()
        with _sync_session(db_url) as session:
            assert session.get(Task, "t-late").completion_reason == "pr_merged"
        labels.assert_not_awaited()
        assert broadcast.await_count == 2
        for call in broadcast.call_args_list:
            assert call.args[1].model_fields_set == {"taskId", "completionReason"}

    @pytest.mark.parametrize("via_agent", [False, True])
    async def test_ui_cancellation_syncs_phase_labels(self, db_url, monkeypatch, via_agent):
        from unittest.mock import AsyncMock

        from helpers import insert_agent
        from models import Agent
        from routes import agents, tasks
        from sqlalchemy import update

        _seed(db_url, "g-cancel-labels", "t-cancel-labels", issue_repo="org/repo", issue_number=1)
        labels = AsyncMock()
        module = agents if via_agent else tasks
        monkeypatch.setattr(module, "finalize_issue_phase", labels)
        monkeypatch.setattr(module, "broadcast_msg", AsyncMock())
        if via_agent:
            insert_agent(db_url, "g-cancel-labels", "a-cancel", worker_id="w-1")
            with _sync_session(db_url) as session:
                session.execute(
                    update(Agent)
                    .where(Agent.id == "a-cancel")
                    .values(current_task_id="t-cancel-labels")
                )
                session.commit()
        db = await get_db()
        try:
            if via_agent:
                await agents.stop_agent_run("g-cancel-labels", "a-cancel", "user", db)
            else:
                await tasks.cancel_task_endpoint("g-cancel-labels", "t-cancel-labels", "user", db)
        finally:
            await db.close()
        assert _read(db_url, "t-cancel-labels")[0] == "cancelled"
        labels.assert_awaited_once_with("g-cancel-labels", "org/repo", 1, "execute", "cancelled")

    @pytest.mark.parametrize("outcome", ["done", "cancelled", "failed"])
    @pytest.mark.parametrize("phase", ["plan", "execute", "review"])
    async def test_finalization_syncs_labels_only_once(self, db_url, monkeypatch, outcome, phase):
        from unittest.mock import AsyncMock

        import task_lifecycle

        _seed(db_url, "g-labels", "t-labels", phase=phase, issue_repo="org/repo", issue_number=1)
        sync = AsyncMock()
        monkeypatch.setattr(task_lifecycle, "finalize_issue_phase", sync)
        monkeypatch.setattr(task_lifecycle, "sync_task_links", AsyncMock())
        first = await _finalize(db_url, "g-labels", "t-labels", outcome)
        second = await _finalize(db_url, "g-labels", "t-labels", outcome)
        assert first.finalized
        assert second.status == "already_terminal"
        sync.assert_awaited_once_with("g-labels", "org/repo", 1, phase, outcome)

    @pytest.mark.parametrize("outcome", ["done", "failed"])
    async def test_broadcast_includes_cleanup_outcome_and_branch(
        self, db_url, monkeypatch, outcome
    ):
        from unittest.mock import AsyncMock

        import task_lifecycle

        _seed(db_url, "g-tl-message", "t-message", branch="feature/task")
        broadcast = AsyncMock()
        monkeypatch.setattr(task_lifecycle, "broadcast_msg", broadcast)
        await _finalize(db_url, "g-tl-message", "t-message", outcome=outcome)
        message = broadcast.call_args_list[0].args[1]
        assert message.type == "task-finalize"
        assert message.workerId == "w-1"
        assert message.taskId == "t-message"
        assert message.outcome == outcome
        assert message.branch == "feature/task"

    async def test_missing_task_is_not_found(self, db_url):
        insert_guild(db_url, "g-tl-missing")
        res = await _finalize(db_url, "g-tl-missing", "t-nope")
        assert res.status == "not_found"
        assert not res.finalized

    async def test_other_guilds_task_is_not_found(self, db_url):
        _seed(db_url, "g-tl-owner", "t-owned")
        insert_guild(db_url, "g-tl-other")
        res = await _finalize(db_url, "g-tl-other", "t-owned")
        assert res.status == "not_found"
        assert _read(db_url, "t-owned")[0] == "working"

    async def test_releases_lock_and_purges_queued_events(self, db_url):
        """The UI finalize used to skip both of these, leaving a stuck task lock
        and a queued follow-up that would fire against a closed task."""
        _seed(db_url, "g-tl-clean", "t-clean")
        _hold_lock(db_url, "t-clean")
        _queue_event(db_url, "t-clean")
        assert _counts(db_url, "t-clean") == (1, 1)

        res = await _finalize(db_url, "g-tl-clean", "t-clean")

        assert res.finalized
        assert _counts(db_url, "t-clean") == (0, 0)
        state, finished_at = _read(db_url, "t-clean")
        assert state == "done"
        assert finished_at is not None

    async def test_failed_outcome_stamps_immediately(self, db_url):
        _seed(
            db_url,
            "g-tl-failed",
            "t-failed",
            issue_repo="o/r",
            issue_number=7,
            issue_state="open",
        )
        res = await _finalize(db_url, "g-tl-failed", "t-failed", outcome="failed")
        assert res.finalized
        assert _read(db_url, "t-failed") == ("failed", res.finished_at)
        assert res.finished_at is not None

    async def test_done_with_open_issue_stays_live(self, db_url):
        _seed(db_url, "g-tl-open", "t-open", issue_repo="o/r", issue_number=9, issue_state="open")
        res = await _finalize(db_url, "g-tl-open", "t-open")
        assert res.finalized
        assert res.finished_at is None
        assert _read(db_url, "t-open") == ("done", None)

    @pytest.mark.parametrize("prior", sorted(TERMINAL_STATES))
    async def test_already_terminal_is_not_overwritten(self, db_url, prior):
        guild = f"g-tl-{prior}"
        insert_guild(db_url, guild)
        insert_worker(db_url, guild, "w-1", state="idle")
        insert_task(db_url, guild, "t-term", worker_id="w-1", state=prior)

        res = await _finalize(db_url, guild, "t-term", outcome="failed")

        assert res.status == "already_terminal"
        assert not res.finalized
        assert _read(db_url, "t-term")[0] == prior

    async def test_concurrent_finalize_only_one_wins(self, db_url):
        """TOCTOU: the terminal-state guard lives in the UPDATE's WHERE clause, so
        two callers racing on the same task cannot both report a transition (the
        bug routes/tasks.py had — read state, then write unconditionally)."""
        _seed(db_url, "g-tl-race", "t-race")

        db_a, db_b = await get_db(), await get_db()
        try:
            guild_pk = await get_guild_pk(db_a, "g-tl-race")
            results = await asyncio.gather(
                finalize_task(
                    db_a, guild_pk=guild_pk, guild_id="g-tl-race", task_id="t-race", outcome="done"
                ),
                finalize_task(
                    db_b,
                    guild_pk=guild_pk,
                    guild_id="g-tl-race",
                    task_id="t-race",
                    outcome="failed",
                ),
            )
        finally:
            await db_a.close()
            await db_b.close()

        assert sorted(r.status for r in results) == ["already_terminal", "finalized"]
        state, finished_at = _read(db_url, "t-race")
        assert state in TERMINAL_STATES
        assert finished_at is not None

    async def test_issue_root_cascades_to_terminal_descendants_only(self, db_url):
        """A phase='issue' root owns the whole issue: stamp its finished children,
        never force-close the ones still running."""
        insert_guild(db_url, "g-tl-cascade")
        insert_worker(db_url, "g-tl-cascade", "w-1", state="idle")
        insert_task(
            db_url,
            "g-tl-cascade",
            "t-root",
            worker_id="w-1",
            state="working",
            phase="issue",
            issue_repo="o/r",
            issue_number=1,
            issue_state="open",
        )
        insert_task(
            db_url,
            "g-tl-cascade",
            "t-child-done",
            worker_id="w-1",
            state="done",
            parent_task_id="t-root",
        )
        insert_task(
            db_url,
            "g-tl-cascade",
            "t-child-error",
            worker_id="w-1",
            state="error",
            parent_task_id="t-child-done",  # grandchild — the walk is recursive
        )
        insert_task(
            db_url,
            "g-tl-cascade",
            "t-child-working",
            worker_id="w-1",
            state="working",
            parent_task_id="t-root",
        )

        res = await _finalize(db_url, "g-tl-cascade", "t-root")

        assert res.finalized
        # The issue root itself is the issue proxy — stamped now even though the
        # issue is still open.
        assert res.finished_at is not None
        assert {t.id for t in res.descendants} == {
            "t-child-done",
            "t-child-error",
            "t-child-working",
        }
        assert _read(db_url, "t-child-done")[1] is not None
        assert _read(db_url, "t-child-error")[1] is not None
        assert _read(db_url, "t-child-working") == ("working", None)

    async def test_non_issue_task_does_not_cascade(self, db_url):
        insert_guild(db_url, "g-tl-nocascade")
        insert_worker(db_url, "g-tl-nocascade", "w-1", state="idle")
        insert_task(db_url, "g-tl-nocascade", "t-parent", worker_id="w-1", state="working")
        insert_task(
            db_url,
            "g-tl-nocascade",
            "t-kid",
            worker_id="w-1",
            state="done",
            parent_task_id="t-parent",
        )

        res = await _finalize(db_url, "g-tl-nocascade", "t-parent")

        assert res.finalized
        assert res.descendants == []
        assert _read(db_url, "t-kid")[1] is None


async def test_closed_issue_sweep_does_not_comment(db_url, monkeypatch):
    """A GitHub-closed issue only validates/cleans Pioneer tasks; don't add noise."""
    import foreman.tools as foreman_tools

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("closed issue sweep should not post a GitHub comment")

    monkeypatch.setattr(foreman_tools, "post_issue_close_summary_comment", fail_if_called)
    insert_guild(db_url, "g-tl-closed-quiet")
    insert_worker(db_url, "g-tl-closed-quiet", "w-1", state="idle")
    insert_task(
        db_url,
        "g-tl-closed-quiet",
        "t-root",
        worker_id="w-1",
        state="working",
        phase="issue",
        issue_repo="o/r",
        issue_number=1,
    )

    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, "g-tl-closed-quiet")
        finalized = await finalize_closed_issue(db, guild_pk, "g-tl-closed-quiet", "o/r", 1)
    finally:
        await db.close()

    assert finalized == ["t-root"]


# ---------------------------------------------------------------------------
# Call-site parity — the UI button must be as safe as the foreman tool
# ---------------------------------------------------------------------------


def test_ui_finalize_releases_lock_and_purges_events(client):
    """routes/tasks.py used to do a bare UPDATE: no lock release, no event purge."""
    from helpers import make_auth_token

    test_client, url = client
    insert_guild(url, "g-ui-fin")
    insert_worker(url, "g-ui-fin", "w-ui", state="idle")
    insert_task(url, "g-ui-fin", "t-ui", worker_id="w-ui", state="working")
    _hold_lock(url, "t-ui")
    _queue_event(url, "t-ui")

    headers = {"Authorization": f"Bearer {make_auth_token(url)}"}
    resp = test_client.post("/guilds/g-ui-fin/tasks/t-ui/finalize", headers=headers)

    assert resp.status_code == 200, resp.text
    assert _counts(url, "t-ui") == (0, 0)
    assert _read(url, "t-ui")[0] == "done"

    # Second click loses the conditional UPDATE instead of re-finalizing.
    again = test_client.post("/guilds/g-ui-fin/tasks/t-ui/finalize", headers=headers)
    assert again.status_code == 409
