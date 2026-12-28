"""Tests for task-redirect message handling.

The follow-up window inside ``_execute_task`` is gone — workers return to the
idle pool right after pushing a branch. The redirect handler now has two
clean cases:

  Active subprocess: SIGTERM the runner and queue the new instructions in
    the in-flight redirect_q so the redirect loop picks them up before
    returning the slot to idle.

  No active subprocess: the task is parked in awaiting-review (or fully
    closed) and the worker is idle. Re-queue the task into the worker's
    task_queue with a ``followup_instructions`` field so it gets picked up
    like a fresh assignment.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest
from pioneer_worker.config import Config
from pioneer_worker.worker import Worker


def _make_cfg(**kwargs) -> Config:
    return Config(
        backend_url="ws://localhost:8000",
        guild_id="test-guild",
        worker_id="w-test01",
        max_agents=1,
        pull_interval=3600.0,
        **kwargs,
    )


def _redirect_msg(
    task_id: str,
    instructions: str,
    worker_id: str = "w-test01",
    branch: str = "claude/test-branch",
) -> dict:
    return {
        "type": "task-redirect",
        "workerId": worker_id,
        "taskId": task_id,
        "instructions": instructions,
        "branch": branch,
        "description": "original task",
    }


async def _pump_one_message(worker: Worker, msg: dict) -> None:
    """Drive _listen() with a single message then stop."""

    async def one_shot():
        yield msg

    worker.ws.messages = one_shot
    await worker._listen()


async def test_redirect_buffered_in_redirect_queue_when_subprocess_just_exited():
    """Subprocess done, redirect_q still alive (the redirect loop hasn't
    drained yet). The redirect must land in redirect_q so the loop sees it.
    """
    worker = Worker(_make_cfg())
    worker._joined = True
    worker._send = AsyncMock()

    task_id = "t-window1"
    slot = worker.agents[0]
    slot.current_task_id = task_id
    slot.current_claude = None

    redirect_q: asyncio.Queue = asyncio.Queue()
    worker._redirect_queues[task_id] = redirect_q

    await _pump_one_message(worker, _redirect_msg(task_id, "please add tests", branch=""))

    assert not redirect_q.empty(), "redirect must be buffered for in-flight redirect loop"
    assert redirect_q.get_nowait() == "please add tests"


async def test_active_redirect_does_not_require_branch_metadata():
    worker = Worker(_make_cfg())
    worker._joined = True
    worker._send = AsyncMock()
    task_id = "t-active-redirect"
    slot = worker.agents[0]
    slot.current_task_id = task_id
    slot.current_claude = AsyncMock()
    redirect_q: asyncio.Queue = asyncio.Queue()
    worker._redirect_queues[task_id] = redirect_q

    await _pump_one_message(worker, _redirect_msg(task_id, "New instructions", branch=""))

    slot.current_claude.terminate.assert_awaited_once()
    assert redirect_q.get_nowait() == "New instructions"
    assert worker.task_queue.empty()


async def test_redirect_re_queues_when_task_no_longer_running(caplog: pytest.LogCaptureFixture):
    """Task isn't on this worker anymore (no redirect_q). The handler must
    treat the redirect like a follow-up: enqueue a fresh task entry into
    task_queue so the agent loop picks it up. Nothing should be dropped.
    """
    worker = Worker(_make_cfg())
    worker._joined = True
    worker._send = AsyncMock()

    task_id = "t-window2"

    with caplog.at_level(logging.INFO, logger="pioneer_worker.worker"):
        await _pump_one_message(worker, _redirect_msg(task_id, "one more thing"))

    assert worker.task_queue.qsize() == 1
    queued = worker.task_queue.get_nowait()
    assert queued["id"] == task_id
    assert queued["followup_instructions"] == "one more thing"
    assert queued["followup_branch"] == "claude/test-branch"


async def test_inactive_redirect_preserves_original_task_context():
    worker = Worker(_make_cfg())
    worker._joined = True
    worker._send = AsyncMock()
    message = {
        **_redirect_msg("t-pge7qu", "Stop researching and implement the endpoint now"),
        "branch": "4031/add-delete-org-endpoint-t-pge7qu",
        "name": "Add DELETE /org",
        "description": "Add DELETE /org endpoint",
        "tool": "pi",
        "model": "test-model",
        "provider": "test-provider",
        "phase": "followup",
        "issueNumber": 4031,
        "issueRepo": "Identity-Digital/dnsid",
        "prNumber": 4032,
        "prRepo": "Identity-Digital/dnsid",
        "sessionId": "existing-session",
        "taskType": "interactive",
    }
    await _pump_one_message(worker, message)
    queued = worker.task_queue.get_nowait()
    assert queued["followup_branch"] == message["branch"]
    assert queued["name"] == message["name"]
    assert queued["description"] == message["description"]
    assert queued["tool"] == "pi"
    assert queued["model"] == "test-model"
    assert queued["provider"] == "test-provider"
    assert queued["phase"] == "followup"
    assert queued["issue_number"] == 4031
    assert queued["issue_repo"] == "Identity-Digital/dnsid"
    assert queued["pr_number"] == 4032
    assert queued["pr_repo"] == "Identity-Digital/dnsid"
    assert queued["session_id"] == "existing-session"
    assert queued["task_type"] == "interactive"


@pytest.mark.parametrize("branch", [None, ""])
async def test_inactive_redirect_without_branch_is_rejected(branch):
    worker = Worker(_make_cfg())
    worker._joined = True
    worker._send = AsyncMock()
    worker._reject_assignment = AsyncMock()
    message = _redirect_msg("t-missing-branch", "New instructions")
    message["branch"] = branch
    await _pump_one_message(worker, message)
    assert worker.task_queue.empty()
    worker._reject_assignment.assert_awaited_once()
    assert "branch" in worker._reject_assignment.call_args.args[1]


async def test_redirect_ignored_for_different_worker():
    """Redirects targeted at another worker must not affect our queues."""
    worker = Worker(_make_cfg())
    worker._joined = True
    worker._send = AsyncMock()

    task_id = "t-other"
    redirect_q: asyncio.Queue = asyncio.Queue()
    worker._redirect_queues[task_id] = redirect_q

    await _pump_one_message(worker, _redirect_msg(task_id, "do something", worker_id="w-other99"))

    assert redirect_q.empty(), "redirect for another worker must not touch our queues"
    assert worker.task_queue.empty(), "redirect for another worker must not enqueue a task"


async def test_followup_message_enqueues_task_for_idle_worker():
    """A task-followup arriving at an idle worker should land in the task
    queue with branch + instructions so _execute_task can attach a worktree
    to the existing branch and resume work.
    """
    worker = Worker(_make_cfg())
    worker._joined = True
    worker._send = AsyncMock()

    task_id = "t-followup1"
    msg = {
        "type": "task-followup",
        "workerId": "w-test01",
        "taskId": task_id,
        "name": "Add docs",
        "description": "original task description",
        "branch": "claude/add-docs-abc123",
        "instructions": "also add screenshots",
        "tool": "claude",
    }

    await _pump_one_message(worker, msg)

    assert worker.task_queue.qsize() == 1
    queued = worker.task_queue.get_nowait()
    assert queued["id"] == task_id
    assert queued["followup_instructions"] == "also add screenshots"
    assert queued["followup_branch"] == "claude/add-docs-abc123"
    assert queued["description"] == "original task description"


async def test_finalize_message_retains_worktrees_for_task():
    """Finalization must not discard work that has not been published."""
    worker = Worker(_make_cfg())
    worker._joined = True
    worker._send = AsyncMock()

    task_id = "t-finalize1"

    worker.worktrees.release = AsyncMock()  # type: ignore[method-assign]

    msg = {"type": "task-finalize", "workerId": "w-test01", "taskId": task_id}
    await _pump_one_message(worker, msg)

    worker.worktrees.release.assert_not_called()


@pytest.mark.parametrize("redirected", [False, True])
async def test_execute_task_reports_usage_invocation_boundaries(tmp_path, redirected):
    worker = Worker(_make_cfg(work_dir=str(tmp_path), repos=["owner/repo"]))
    worker._send = AsyncMock()
    worker._report_usage = AsyncMock()
    task_id = "t-usage-boundaries"
    task = {
        "id": task_id,
        "description": "Review PR",
        "phase": "review",
        "tool": "claude",
        "pr_number": 42,
        "pr_repo": "owner/repo",
    }
    invocation = 0

    async def fake_run(*args, **kwargs):
        nonlocal invocation
        invocation += 1
        await kwargs["on_usage"]({"kind": "api_call", "input_tokens": invocation})
        if redirected and invocation == 1:
            # Interrupted invocation has usage but no result; the next marker must delimit it.
            await worker._redirect_queues[task_id].put("Review again")
            return False, "interrupted", "", "same-session"
        await kwargs["on_usage"]({"kind": "result", "cost_usd": 0.2})
        return True, "success", "done", "same-session"

    with (
        patch.object(worker, "_task_github_token", AsyncMock(return_value="test-token")),
        patch.object(worker, "_task_commit_identity", AsyncMock(return_value=(None, None))),
        patch("pioneer_worker.worker.git_ops.ensure_repo", return_value=str(tmp_path)),
        patch("pioneer_worker.worker.git_ops.get_pr_head_branch", return_value="pr-42"),
        patch("pioneer_worker.worker.git_ops.checkout_pr_worktree", return_value=True),
        patch("pioneer_worker.worker.claude_runner.run_claude_auto", side_effect=fake_run),
    ):
        await worker._execute_task(task, worker.agents[0])

    worker._report_usage.assert_awaited_once()
    records = worker._report_usage.call_args.kwargs["records"]
    expected = ["run_start", "api_call"] * (2 if redirected else 1) + ["result"]
    assert [record["kind"] for record in records] == expected
    assert [record["call_index"] for record in records if record["kind"] == "api_call"] == (
        [0, 1] if redirected else [0]
    )
