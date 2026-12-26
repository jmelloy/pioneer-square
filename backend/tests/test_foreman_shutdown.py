"""Graceful shutdown waits for active turns, not queued or newly arriving work."""

import asyncio
import multiprocessing
import os
import signal
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import main
import pytest
from foreman import runner
from foreman.execution_scope import ExecutionScope


@pytest.fixture(autouse=True)
def reset_foreman_shutdown(monkeypatch):
    monkeypatch.delenv("FOREMAN_SCOPE_ROUTING_ENABLED", raising=False)
    runner.start_foreman_runs()
    yield
    runner.start_foreman_runs()
    assert not runner._active_foreman_runs
    assert not runner._guild_locks
    assert not runner._human_queues


@pytest.mark.parametrize("scoped", [False, True])
async def test_shutdown_finishes_active_tool_exchange_without_starting_queued_work(
    monkeypatch, scoped
):
    if scoped:
        monkeypatch.setenv("FOREMAN_SCOPE_ROUTING_ENABLED", "true")
    resolve = AsyncMock(return_value=ExecutionScope("guild", 1))
    monkeypatch.setattr(runner, "resolve_execution_scope", resolve)
    entered = asyncio.Event()
    release = asyncio.Event()
    completed = []

    async def execute(*args, **kwargs):
        entered.set()
        await release.wait()
        completed.append("tool result persisted")

    execute_mock = AsyncMock(side_effect=execute)
    monkeypatch.setattr(runner, "_run_foreman_ai", execute_mock)
    active = asyncio.create_task(runner.run_foreman_ai("guild", "active"))
    await entered.wait()
    await runner.run_foreman_ai("guild", "queued", is_human=True)
    assert runner._human_queues

    shutdown = asyncio.create_task(runner.shutdown_foreman_runs(timeout=1))
    await asyncio.sleep(0)
    assert not shutdown.done()
    await runner.run_foreman_ai("guild", "new human", is_human=True)
    await runner.run_foreman_ai("other-guild", "new automated", trigger="periodic-check")
    release.set()
    await shutdown
    await active

    assert completed == ["tool result persisted"]
    assert execute_mock.await_count == 1
    assert resolve.await_count == (2 if scoped else 0)


@pytest.mark.parametrize("cancel_run", [False, True])
async def test_shutdown_waits_for_invocation_not_long_lived_caller(monkeypatch, cancel_run):
    entered = asyncio.Event()
    release_run = asyncio.Event()
    release_caller = asyncio.Event()
    caller_cancelled = False

    async def execute(*args, **kwargs):
        entered.set()
        await release_run.wait()

    async def caller():
        nonlocal caller_cancelled
        try:
            await runner.run_foreman_ai("guild", "active")
        except asyncio.CancelledError:
            caller_cancelled = True
        await release_caller.wait()

    monkeypatch.setattr(runner, "_run_foreman_ai", execute)
    owner = asyncio.create_task(caller())
    await entered.wait()
    shutdown = asyncio.create_task(
        runner.shutdown_foreman_runs(timeout=0 if cancel_run else 1, cancellation_timeout=1)
    )
    try:
        await asyncio.sleep(0)
        assert not shutdown.done()
        if not cancel_run:
            release_run.set()
        await asyncio.wait_for(shutdown, timeout=0.5)
        assert caller_cancelled is cancel_run
        assert not owner.done()
    finally:
        release_run.set()
        release_caller.set()
        await asyncio.gather(owner, shutdown, return_exceptions=True)


async def test_shutdown_stops_a_queue_snapshot_between_turns(monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    messages = []

    async def execute(guild_id, message, *args, **kwargs):
        messages.append(message)
        entered.set()
        await release.wait()

    monkeypatch.setattr(runner, "_run_foreman_ai", execute)
    active = asyncio.create_task(runner.run_foreman_ai("guild", "initial"))
    await entered.wait()
    for message in ("queued one", "queued two"):
        await runner.run_foreman_ai("guild", message, is_human=True)
    entered.clear()
    queued_release = asyncio.Event()

    async def hold_queued(guild_id, message, *args, **kwargs):
        messages.append(message)
        entered.set()
        await queued_release.wait()

    monkeypatch.setattr(runner, "_run_foreman_ai", hold_queued)
    release.set()
    await entered.wait()
    # The successor now lives in the drain's local snapshot, not _human_queues.
    shutdown = asyncio.create_task(runner.shutdown_foreman_runs(timeout=1))
    await asyncio.sleep(0)
    assert not shutdown.done()
    queued_release.set()
    await shutdown
    await active
    assert len(messages) == 2
    assert "queued one" in messages[1]


async def test_shutdown_cancels_only_after_grace_period(monkeypatch):
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def execute(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(runner, "_run_foreman_ai", execute)
    active = asyncio.create_task(runner.run_foreman_ai("guild", "active"))
    await entered.wait()
    shutdown = asyncio.create_task(
        runner.shutdown_foreman_runs(timeout=0.02, cancellation_timeout=1)
    )
    await asyncio.sleep(0)
    assert not cancelled.is_set()
    await shutdown
    assert cancelled.is_set()
    with pytest.raises(asyncio.CancelledError):
        await active


async def test_shutdown_is_bounded_when_cancellation_cleanup_stalls(monkeypatch, caplog):
    # Alembic fileConfig disables loggers imported before schema setup.
    monkeypatch.setattr(runner.logger, "disabled", False)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def execute(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()

    monkeypatch.setattr(runner, "_run_foreman_ai", execute)
    active = asyncio.create_task(runner.run_foreman_ai("guild", "active"))
    await entered.wait()
    try:
        await asyncio.wait_for(
            runner.shutdown_foreman_runs(timeout=0, cancellation_timeout=0.01), timeout=1
        )
        assert not active.done()
        assert "did not stop" in caplog.text
    finally:
        release.set()
        await active


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_active_tracking_cleans_up_on_error_or_cancellation(monkeypatch, failure):
    monkeypatch.setattr(runner, "_run_foreman_ai", AsyncMock(side_effect=failure))
    with pytest.raises(failure):
        await runner.run_foreman_ai("guild", "active")
    assert not runner._active_foreman_runs
    await runner.shutdown_foreman_runs(timeout=0)


async def test_scope_resolution_finishing_after_shutdown_cannot_admit_work(monkeypatch):
    monkeypatch.setenv("FOREMAN_SCOPE_ROUTING_ENABLED", "true")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def resolve(*args, **kwargs):
        entered.set()
        await release.wait()
        return ExecutionScope("guild", 1)

    monkeypatch.setattr(runner, "resolve_execution_scope", resolve)
    execute = AsyncMock()
    monkeypatch.setattr(runner, "_run_foreman_ai", execute)
    resolving = asyncio.create_task(runner.run_foreman_ai("guild", "not admitted yet"))
    await entered.wait()
    await runner.shutdown_foreman_runs(timeout=0)
    release.set()
    await resolving
    execute.assert_not_awaited()


def _stub_lifespan(monkeypatch):
    monkeypatch.setattr(main, "reset_connection_state", AsyncMock())
    monkeypatch.setattr(main, "AsyncSessionLocal", MagicMock())
    monkeypatch.setattr(main, "_shutdown_webhook_debouncer", AsyncMock())
    monkeypatch.setattr("foreman.dnsid_identity.get_dnsid_runtime", lambda: None)
    monkeypatch.setattr(
        "util.models_dev.refresh_model_catalog_if_stale", AsyncMock(return_value=False)
    )
    monkeypatch.setattr("discord.command_sync.sync_slash_commands_on_startup", AsyncMock())
    monkeypatch.setattr("discord.gateway.start_gateway", lambda: None)
    monkeypatch.setattr("discord.router.start_router", lambda: None)

    async def idle():
        await asyncio.Event().wait()

    for path in (
        "main._stale_worker_sweeper",
        "main.idle_worker_reaper",
        "github_projects.project_sync_sweeper",
        "github_sync.repository_sync_sweeper",
        "github_reconciliation.graphql_reconciliation_sweeper",
        "github_app_refresh.installation_refresh_sweeper",
        "foreman.conversation_maintenance.conversation_maintenance_sweeper",
        "foreman.runner._poll_loop",
        "foreman.runner._check_in_loop",
    ):
        monkeypatch.setattr(path, idle)


@pytest.fixture
def stub_lifespan(monkeypatch):
    _stub_lifespan(monkeypatch)


async def test_lifespan_drains_runs_and_resets_admission_on_restart(monkeypatch, stub_lifespan):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def execute(*args, **kwargs):
        entered.set()
        await release.wait()

    execute_mock = AsyncMock(side_effect=execute)
    monkeypatch.setattr(runner, "_run_foreman_ai", execute_mock)
    for _ in range(2):
        entered.clear()
        release.clear()
        context = main.lifespan(main.app)
        await context.__aenter__()
        active = asyncio.create_task(runner.run_foreman_ai("guild", "active"))
        await entered.wait()
        shutdown = asyncio.create_task(context.__aexit__(None, None, None))
        while not runner._foreman_shutting_down:
            await asyncio.sleep(0)
        assert not shutdown.done()
        release.set()
        await shutdown
        await active
    assert execute_mock.await_count == 2


def _serve_shutdown_probe(sender):
    import uvicorn
    from fastapi import FastAPI

    async def execute(*args, **kwargs):
        sender.send("tool started")
        await asyncio.sleep(0.3)
        sender.send("result persisted")

    @asynccontextmanager
    async def lifespan(app):
        async with main.lifespan(app):
            asyncio.create_task(runner.run_foreman_ai("signal-test", "active"))
            yield
        sender.send("shutdown complete")

    with pytest.MonkeyPatch.context() as monkeypatch:
        _stub_lifespan(monkeypatch)
        monkeypatch.setattr(runner, "_run_foreman_ai", execute)
        uvicorn.run(FastAPI(lifespan=lifespan), host="127.0.0.1", port=0, log_config=None)


@pytest.mark.skipif(os.name == "nt", reason="Requires POSIX SIGTERM")
def test_sigterm_finishes_active_exchange_before_process_exits():
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_serve_shutdown_probe, args=(sender,))
    process.start()
    try:
        assert receiver.poll(5), "Server did not start the tool exchange"
        assert receiver.recv() == "tool started"
        os.kill(process.pid, signal.SIGTERM)
        assert receiver.poll(5), "SIGTERM interrupted the tool exchange"
        assert receiver.recv() == "result persisted"
        assert receiver.poll(5), "Server did not complete graceful shutdown"
        assert receiver.recv() == "shutdown complete"
        process.join(5)
        # Uvicorn re-raises the captured signal after completing its lifespan.
        assert process.exitcode in (0, -signal.SIGTERM)
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        receiver.close()
        sender.close()


async def test_lifespan_bounds_webhook_debouncer_cleanup(monkeypatch, stub_lifespan):
    entered = asyncio.Event()
    release = asyncio.Event()
    cleanup_done = asyncio.Event()

    async def stalled_debouncer():
        entered.set()
        try:
            await release.wait()
        finally:
            cleanup_done.set()

    monkeypatch.setattr(main, "_shutdown_webhook_debouncer", stalled_debouncer)
    context = main.lifespan(main.app)
    await context.__aenter__()
    try:
        await asyncio.wait_for(context.__aexit__(None, None, None), timeout=6)
        assert entered.is_set()
    finally:
        release.set()
        await cleanup_done.wait()
