"""WS slow-connection isolation and overflow → resync_required regression tests."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.realtime.hub import ConnectionManager


def _make_ws_mock(name: str = "ws") -> MagicMock:
    ws = MagicMock()
    ws.send_json = AsyncMock()
    ws.accept = AsyncMock()
    ws.name = name
    return ws


@pytest.fixture
def manager() -> ConnectionManager:
    return ConnectionManager(queue_max=2)


def _run_with_cleanup(coro_factory):
    """Run an async test body; cancel all drain tasks before closing the loop."""
    loop = asyncio.new_event_loop()
    pending_tasks: list[asyncio.Task] = []

    async def _wrapper():
        result = await coro_factory()
        # Gather live drain tasks so we can cancel them
        pending_tasks.extend(
            task for task in asyncio.all_tasks(loop)
            if task is not asyncio.current_task() and not task.done()
        )
        return result

    try:
        loop.run_until_complete(_wrapper())
    finally:
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            loop.run_until_complete(
                asyncio.gather(*pending_tasks, return_exceptions=True)
            )
        loop.close()


def test_fast_connection_receives_event_even_when_slow_queue_full(manager):
    """A slow (full-queue) connection does not prevent a fast one from receiving events."""
    fast = _make_ws_mock("fast")
    slow = _make_ws_mock("slow")

    async def body():
        await manager.connect(fast)
        await manager.connect(slow)
        await manager.subscribe(fast, 1)
        await manager.subscribe(slow, 1)
        # Fill the slow connection's queue to capacity directly
        slow_state = manager._subscriptions[slow]
        slow_state.queue.put_nowait({"filler": 1})
        slow_state.queue.put_nowait({"filler": 2})
        await manager.broadcast(1, "test", {"a": 1})
        # Slow connection queue is full → resync flag must be set
        assert slow_state.resync_pending is True
        # Fast connection should have received the event via its drain task.
        # Give the event loop a tick so the drain task can run
        await asyncio.sleep(0.01)
        fast_sent = [c.args[0] for c in fast.send_json.call_args_list]
        assert any(
            isinstance(ev, dict) and ev.get("type") == "event"
            and ev.get("event", {}).get("kind") == "test"
            for ev in fast_sent
        ), f"fast ws did not receive event, got: {fast_sent}"

    _run_with_cleanup(body)


def test_overflow_resync_marker_is_delivered_after_block_clears(manager):
    """A blocked socket receives an identifiable resync_required frame on unblock."""
    ws = _make_ws_mock("blocked")
    gate = asyncio.Event()
    sent_events = []

    async def send(event):
        if not sent_events:
            await gate.wait()
        sent_events.append(event)

    ws.send_json = AsyncMock(side_effect=send)

    async def body():
        await manager.connect(ws)
        await manager.subscribe(ws, 1)
        await manager.broadcast(1, "prime", {})
        await asyncio.sleep(0.01)
        for index in range(4):
            await manager.broadcast(1, "burst", {"i": index})
        state = manager._subscriptions[ws]
        assert state.resync_pending is True
        gate.set()
        await asyncio.sleep(0.05)
        assert any(ev.get("type") == "resync_required" for ev in sent_events)

    _run_with_cleanup(body)


def test_overflow_sets_resync_flag_once(manager):
    """Once resync_pending is set, subsequent broadcasts don't add more overflow markers."""
    ws = _make_ws_mock("only")

    async def body():
        await manager.connect(ws)
        await manager.subscribe(ws, 1)
        state = manager._subscriptions[ws]
        state.queue.put_nowait({"filler": 1})
        state.queue.put_nowait({"filler": 2})
        await manager.broadcast(1, "test", {"a": 1})
        assert state.resync_pending is True
        assert manager.stats.resync_events_total == 1
        await manager.broadcast(1, "test2", {"b": 2})
        assert manager.stats.resync_events_total == 1  # unchanged

    _run_with_cleanup(body)


def test_disconnect_cancels_drain_task(manager):
    ws = _make_ws_mock("cancel")

    async def body():
        await manager.connect(ws)
        state = manager._subscriptions[ws]
        assert state.drain_task is not None
        manager.disconnect(ws)
        assert state.drain_task is None
        assert ws not in manager._subscriptions

    _run_with_cleanup(body)


def test_resync_stats_snapshot(manager):
    assert manager.stats.reconnect_total == 0
    ws = _make_ws_mock("count")

    async def body():
        await manager.connect(ws)
        assert manager.stats.reconnect_total == 1
        snap = manager.stats.snapshot()
        assert snap["reconnect_total"] == 1
        assert snap["resync_events_total"] == 0
        assert "p95_broadcast_seconds" in snap

    _run_with_cleanup(body)


def test_broadcast_no_subscribers(manager):
    """Broadcasting to a channel with no subscribers doesn't error or increment resync."""
    async def body():
        await manager.broadcast(99, "test", {"x": 1})

    _run_with_cleanup(body)
    assert manager.stats.resync_events_total == 0


def test_resync_recovers_delivery_after_overflow(manager):
    """After overflow, one marker is sent and later events are delivered again."""
    ws = _make_ws_mock("recover")
    sent = []

    async def send(event):
        sent.append(event)

    ws.send_json = AsyncMock(side_effect=send)

    async def body():
        await manager.connect(ws)
        await manager.subscribe(ws, 1)
        state = manager._subscriptions[ws]
        state.queue.put_nowait({"filler": 1})
        state.queue.put_nowait({"filler": 2})
        await manager.broadcast(1, "overflow", {})
        assert state.resync_pending is True
        await asyncio.sleep(0.05)
        assert any(ev.get("type") == "resync_required" for ev in sent)
        assert state.resync_pending is False
        await manager.broadcast(1, "after", {"x": 1})
        await asyncio.sleep(0.05)
        kinds = [
            ev.get("event", {}).get("kind")
            for ev in sent if ev.get("type") == "event"
        ]
        assert "after" in kinds, f"post-resync event not delivered, got: {kinds}"

    _run_with_cleanup(body)
