"""Worker shutdown pauses interactive sessions instead of ending them (#1686)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pioneer_worker.config import Config
from pioneer_worker.runner_types import RunResult, StopReason
from pioneer_worker.task_worktree import AcquireResult, WorktreeEntry
from pioneer_worker.worker import Worker


def _worker(tmp_path) -> Worker:
    worker = Worker(
        Config(
            backend_url="ws://localhost:8000",
            guild_id="g",
            worker_id="w-test01",
            repos=["owner/repo"],
            work_dir=str(tmp_path),
        )
    )
    worker._send = AsyncMock()
    worker._task_update = AsyncMock()
    worker._task_github_token = AsyncMock(return_value=None)
    worker._runners["pi"] = SimpleNamespace(
        run=AsyncMock(return_value=RunResult(True, StopReason.SUCCESS, session_id="s-1"))
    )
    worker.worktrees.acquire = AsyncMock(
        return_value=AcquireResult(
            [WorktreeEntry("owner/repo", str(tmp_path), str(tmp_path))], str(tmp_path), []
        )
    )
    return worker


def _finishing_updates(worker: Worker) -> list:
    return [
        c
        for c in worker._task_update.call_args_list
        if "finishedAt" in c.kwargs or c.kwargs.get("state") in {"cancelled", "failed", "done"}
    ]


@pytest.fixture(autouse=True)
def _patches(tmp_path):
    with (
        patch(
            "pioneer_worker.worker.git_ops.ensure_repo", new=AsyncMock(return_value=str(tmp_path))
        ),
        patch("pioneer_worker.worker.publish.check_access", new=AsyncMock()),
    ):
        yield


_TASK = {"id": "t-inter1", "description": "hi", "tool": "pi", "task_type": "interactive"}


async def test_shutdown_while_waiting_pauses_interactive_task(tmp_path):
    worker = _worker(tmp_path)
    agent = worker.agents[0]
    run = asyncio.create_task(worker._execute_task(dict(_TASK), agent))
    for _ in range(100):
        if "t-inter1" in worker._interactive_queues and worker._task_update.await_count:
            break
        await asyncio.sleep(0.01)
    assert "t-inter1" in worker._interactive_queues

    await worker._initiate_shutdown("test")
    await asyncio.wait_for(run, timeout=2)

    assert _finishing_updates(worker) == [], "worker exit must not finish the task"
    assert "t-inter1" not in worker._interactive_queues
    assert agent.state == "idle"


async def test_shutdown_during_run_pauses_interactive_task(tmp_path):
    worker = _worker(tmp_path)

    async def run(_request):
        await worker._initiate_shutdown("test")
        return RunResult(True, StopReason.SUCCESS)

    worker._runners["pi"].run = AsyncMock(side_effect=run)
    await asyncio.wait_for(worker._execute_task(dict(_TASK), worker.agents[0]), timeout=2)

    assert _finishing_updates(worker) == []
    assert worker._runners["pi"].run.await_count == 1


async def test_human_cancel_still_closes_interactive_task(tmp_path):
    from pioneer_worker.worker import _CANCEL_SENTINEL

    worker = _worker(tmp_path)
    run = asyncio.create_task(worker._execute_task(dict(_TASK), worker.agents[0]))
    for _ in range(100):
        if "t-inter1" in worker._interactive_queues and worker._task_update.await_count:
            break
        await asyncio.sleep(0.01)
    await worker._interactive_queues["t-inter1"].put(_CANCEL_SENTINEL)
    await asyncio.wait_for(run, timeout=2)

    states = [c.kwargs.get("state") for c in worker._task_update.call_args_list]
    assert states[-1] == "cancelled"
