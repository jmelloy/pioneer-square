"""Broadcast delivery and cleanup with stalled or disconnected peers."""

import asyncio
import json

import events
import pytest
from fastapi import WebSocketDisconnect


class Peer:
    def __init__(self, *, stall_send=False, stall_close=False, error=None):
        self.send_started = asyncio.Event()
        self.send_release = asyncio.Event()
        self.close_started = asyncio.Event()
        self.close_release = asyncio.Event()
        if not stall_send:
            self.send_release.set()
        if not stall_close:
            self.close_release.set()
        self.error = error
        self.messages = []
        self.send_count = 0

    async def send_text(self, data):
        self.send_count += 1
        self.send_started.set()
        await self.send_release.wait()
        if self.error:
            raise self.error
        self.messages.append(json.loads(data))

    async def close(self):
        self.close_started.set()
        await self.close_release.wait()


@pytest.fixture
def peers(monkeypatch):
    registered = []
    monkeypatch.setattr(events, "connections", {"guild": registered})
    monkeypatch.setattr(events, "_BROADCAST_SEND_TIMEOUT_SECONDS", 0.02)
    return registered


async def test_stalled_sender_does_not_prevent_healthy_delivery(peers, caplog):
    stalled, healthy = Peer(stall_send=True), Peer()
    peers.extend([stalled, healthy])

    await events.broadcast("guild", {"secret": "not logged"})

    assert healthy.messages == [{"secret": "not logged"}]
    assert peers == [healthy]
    assert stalled.close_started.is_set()
    assert "guild=guild" in caplog.text
    assert "not logged" not in caplog.text


async def test_two_broadcasts_preserve_order_without_retrying_stalled_peer(peers):
    stalled, healthy = Peer(stall_send=True), Peer()
    peers.extend([stalled, healthy])

    await events.broadcast("guild", {"sequence": 1})
    await events.broadcast("guild", {"sequence": 2})

    assert healthy.messages == [{"sequence": 1}, {"sequence": 2}]
    assert stalled.send_count == 1


@pytest.mark.parametrize("error", [None, RuntimeError("send failed")])
async def test_stalled_close_is_bounded_and_happens_after_delivery(peers, monkeypatch, error):
    stalled, healthy = Peer(stall_send=error is None, stall_close=True, error=error), Peer()
    peers.extend([stalled, healthy])
    wait_for = asyncio.wait_for
    close_timeouts = []

    async def short_close_timeout(awaitable, *, timeout):
        if timeout == 2.0:
            close_timeouts.append(timeout)
            timeout = 0.02
        return await wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(events.asyncio, "wait_for", short_close_timeout)
    task = asyncio.create_task(events.broadcast("guild", {"type": "ping"}))
    await wait_for(stalled.close_started.wait(), timeout=1)
    assert healthy.messages == [{"type": "ping"}]
    assert peers == [healthy]
    await wait_for(task, timeout=1)
    assert close_timeouts == [2.0]


async def test_serialization_failure_does_not_attempt_sends(peers):
    peers.extend([Peer(), Peer()])

    with pytest.raises(TypeError):
        await events.broadcast("guild", {"unsupported": object()})

    assert all(peer.send_count == 0 for peer in peers)


@pytest.mark.parametrize("error", [WebSocketDisconnect(), RuntimeError(), OSError(), ValueError()])
async def test_existing_dead_peer_handling_removes_only_failed_socket(peers, error):
    failed, healthy = Peer(error=error), Peer()
    peers.extend([failed, healthy])

    await events.broadcast("guild", {"type": "ping"})

    assert peers == [healthy]
    assert healthy.messages == [{"type": "ping"}]
    assert failed.close_started.is_set()


async def test_mutation_during_broadcast_keeps_original_recipients(peers):
    first, second, added = Peer(stall_send=True), Peer(), Peer()
    peers.extend([first, second])
    task = asyncio.create_task(events.broadcast("guild", {"type": "ping"}))
    await asyncio.wait_for(first.send_started.wait(), timeout=1)
    peers.remove(second)
    peers.append(added)
    first.send_release.set()
    await asyncio.wait_for(task, timeout=1)

    assert first.messages == second.messages == [{"type": "ping"}]
    assert added.send_count == 0


async def test_timeout_cleanup_tolerates_peer_already_removed(peers):
    stalled, healthy = Peer(stall_send=True), Peer()
    peers.extend([stalled, healthy])
    task = asyncio.create_task(events.broadcast("guild", {"type": "ping"}))
    await asyncio.wait_for(stalled.send_started.wait(), timeout=1)
    peers.remove(stalled)
    await asyncio.wait_for(task, timeout=1)

    assert peers == [healthy]
    assert healthy.messages == [{"type": "ping"}]


@pytest.mark.parametrize("during_close", [False, True])
async def test_cancellation_propagates(peers, during_close):
    stalled = Peer(stall_send=True, stall_close=True)
    peers.append(stalled)
    task = asyncio.create_task(events.broadcast("guild", {"type": "ping"}))
    started = stalled.close_started if during_close else stalled.send_started
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_excluded_peer_is_not_sent_or_removed(peers):
    excluded, healthy = Peer(stall_send=True), Peer()
    peers.extend([excluded, healthy])

    await events.broadcast("guild", {"type": "ping"}, exclude=excluded)

    assert excluded.send_count == 0
    assert peers == [excluded, healthy]
    assert healthy.messages == [{"type": "ping"}]


async def test_missing_guild_returns_before_serialization(peers):
    await events.broadcast("missing", {"unsupported": object()})
