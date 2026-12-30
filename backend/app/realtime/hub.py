"""In-process WebSocket connection manager with bounded per-connection queues.

Slow connections are isolated: each socket has its own bounded asyncio queue
and a background drain task.  When the queue overflows the drain task sends a
``resync_required`` event so the client can re-fetch from its message cursor
instead of silently dropping state-critical events.
"""

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket
from fastapi.encoders import jsonable_encoder

from app.core import observability

logger = logging.getLogger("muse.realtime")

_QUEUE_MAX = 64
_BROADCAST_LATENCY_SAMPLES = 256


@dataclass
class _ConnState:
    channels: set[int]
    queue: asyncio.Queue
    drain_task: "asyncio.Task[None] | None" = None
    resync_pending: bool = False
    resync_event: dict | None = None
    resync_marker_sent: bool = False


class RealtimeStats:
    """In-process latency and connection counters. No message bodies."""

    def __init__(self) -> None:
        self._broadcast_latencies: deque[float] = deque(maxlen=_BROADCAST_LATENCY_SAMPLES)
        self._resync_events_total: int = 0
        self._reconnect_total: int = 0

    def record_broadcast(self, seconds: float) -> None:
        self._broadcast_latencies.append(seconds)

    def increment_reconnects(self) -> None:
        self._reconnect_total += 1

    def increment_resync_events(self) -> None:
        self._resync_events_total += 1

    def p95_broadcast_seconds(self) -> float:
        if not self._broadcast_latencies:
            return 0.0
        ordered = sorted(self._broadcast_latencies)
        idx = min(int(len(ordered) * 0.95), len(ordered) - 1)
        return ordered[idx]

    @property
    def resync_events_total(self) -> int:
        return self._resync_events_total

    @property
    def reconnect_total(self) -> int:
        return self._reconnect_total

    def snapshot(self) -> dict[str, Any]:
        return {
            "p95_broadcast_seconds": round(self.p95_broadcast_seconds(), 4),
            "resync_events_total": self._resync_events_total,
            "reconnect_total": self._reconnect_total,
        }


class ConnectionManager:
    """Track sockets, channel subscriptions and per-connection bounded queues."""

    def __init__(self, queue_max: int = _QUEUE_MAX) -> None:
        self._subscriptions: dict[WebSocket, _ConnState] = {}
        self._queue_max: int = queue_max
        self.stats = RealtimeStats()

    @property
    def connection_count(self) -> int:
        """Number of currently accepted sockets."""
        return len(self._subscriptions)

    @property
    def resync_pending_count(self) -> int:
        """Number of connections that still need a full resync."""
        return sum(1 for state in self._subscriptions.values() if state.resync_pending)

    async def connect(self, websocket: WebSocket) -> None:
        """Accept a socket and start with no channel subscriptions."""
        await websocket.accept()
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._queue_max)
        state = _ConnState(channels=set(), queue=queue)
        self._subscriptions[websocket] = state
        state.drain_task = asyncio.create_task(
            self._drain(websocket, queue),
            name=f"ws-drain-{id(websocket)}",
        )
        self.stats.increment_reconnects()
        observability.record("ws.connect", 0.0)

    def _cancel_drain(self, websocket: WebSocket) -> None:
        state = self._subscriptions.get(websocket)
        if state and state.drain_task:
            state.drain_task.cancel()
            state.drain_task = None

    def disconnect(self, websocket: WebSocket) -> None:
        """Drop a socket, cancel its drain task and remove its subscriptions."""
        self._cancel_drain(websocket)
        self._subscriptions.pop(websocket, None)

    async def _drain(self, websocket: WebSocket, queue: "asyncio.Queue") -> None:
        """Send queued events to one socket without blocking other connections."""
        while True:
            item = await queue.get()
            if item is None:
                break
            state = self._subscriptions.get(websocket)
            if state is None:
                continue
            if state.resync_pending:
                # The queue overflowed: deliver one resync marker, drop the
                # stale buffered events the client will re-fetch, then resume
                # delivery so a single overflow never silences the connection.
                if not state.resync_marker_sent and state.resync_event:
                    try:
                        await websocket.send_json(state.resync_event)
                    except Exception:
                        self.disconnect(websocket)
                        return
                self._discard_queued(queue)
                state.resync_pending = False
                state.resync_marker_sent = False
                state.resync_event = None
                continue
            if isinstance(item, tuple):
                event, enqueued_at = item
                observability.record("ws.queue_wait", max(0.0, time.monotonic() - enqueued_at))
            else:
                event = item
            try:
                await websocket.send_json(event)
            except Exception:
                self.disconnect(websocket)
                return

    @staticmethod
    def _discard_queued(queue: "asyncio.Queue") -> None:
        """Drop every buffered item; the client re-syncs instead of replaying."""
        while True:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def subscribe(self, websocket: WebSocket, channel_id: int) -> None:
        """Subscribe a connected socket to one channel."""
        state = self._subscriptions.get(websocket)
        if state is not None:
            state.channels.add(channel_id)

    async def unsubscribe(self, websocket: WebSocket, channel_id: int) -> None:
        """Remove one channel subscription."""
        state = self._subscriptions.get(websocket)
        if state is not None:
            state.channels.discard(channel_id)

    def _enqueue(
        self,
        websocket: WebSocket,
        event: dict,
        resync_event: dict,
        state: _ConnState,
    ) -> None:
        """Enqueue an event; on overflow send the resync marker once."""
        if state.resync_pending:
            return
        try:
            state.queue.put_nowait((event, time.monotonic()))
            return
        except asyncio.QueueFull:
            state.resync_pending = True
            state.resync_event = resync_event
            self.stats.increment_resync_events()

    async def broadcast(self, channel_id: int, kind: str, payload: dict[str, Any]) -> None:
        """Fan-out a standard event to every socket subscribed to the channel.

        Slow connections are isolated via per-socket bounded queues.  If a
        connection's queue is full a ``resync_required`` marker is enqueued
        once; the client should re-fetch its message cursor and ignore any
        events between the last-acked position and the new baseline.
        """
        event = jsonable_encoder(
            {"type": "event", "channel_id": channel_id,
             "event": {"kind": kind, "payload": payload}}
        )
        resync_event = jsonable_encoder(
            {"type": "resync_required", "channel_id": channel_id,
             "event": {"kind": kind, "reason": "queue_overflow"}}
        )
        started = time.monotonic()
        for websocket, state in list(self._subscriptions.items()):
            if channel_id not in state.channels:
                continue
            self._enqueue(websocket, event, resync_event, state)
        self.stats.record_broadcast(time.monotonic() - started)

    async def broadcast_event(self, channel_id: int, kind: str, payload: dict[str, Any]) -> None:
        """Backward-compatible alias used by future bridge code."""
        await self.broadcast(channel_id, kind, payload)

    async def close(self) -> None:
        """Cancel all drain tasks (called on app shutdown)."""
        for websocket in list(self._subscriptions):
            self.disconnect(websocket)


manager = ConnectionManager()
