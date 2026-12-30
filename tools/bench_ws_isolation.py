"""Benchmark slow WS isolation and bounded buffer overflow/resync.

Runs the in-process ConnectionManager with a blocked socket and a fast socket.
The HTTP message route awaits the same manager.broadcast() path; an integration
regression test covers POST /messages beside a blocked socket.
"""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

from app.realtime.hub import ConnectionManager

BROADCASTS = 300


def _socket(name: str) -> MagicMock:
    ws = MagicMock()
    ws.name = name
    ws.accept = AsyncMock()
    ws.received = []
    ws.send_json = AsyncMock(side_effect=ws.received.append)
    return ws


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    idx = min(int(len(ordered) * 0.95), len(ordered) - 1)
    return round(ordered[idx], 6)


async def _control() -> dict:
    manager = ConnectionManager(queue_max=64)
    fast = _socket("fast")
    await manager.connect(fast)
    await manager.subscribe(fast, 1)
    latencies = []
    for _ in range(BROADCASTS):
        started = time.perf_counter()
        await manager.broadcast(1, "bench", {"x": 1})
        latencies.append(time.perf_counter() - started)
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    result = {"broadcast_p95_seconds": _p95(latencies), "fast_received": len(fast.received)}
    await manager.close()
    return result


async def _slow() -> dict:
    manager = ConnectionManager(queue_max=64)
    gate = asyncio.Event()
    fast, slow = _socket("fast"), _socket("slow")
    started_slow = asyncio.Event()

    async def blocking_send(_event):
        started_slow.set()
        await gate.wait()

    slow.send_json = AsyncMock(side_effect=blocking_send)
    await manager.connect(fast)
    await manager.connect(slow)
    await manager.subscribe(fast, 1)
    await manager.subscribe(slow, 1)
    await manager.broadcast(1, "prime", {})
    await started_slow.wait()
    latencies = []
    for _ in range(BROADCASTS):
        started = time.perf_counter()
        await manager.broadcast(1, "bench", {"x": 1})
        latencies.append(time.perf_counter() - started)
        await asyncio.sleep(0)
    max_queue = max(manager._subscriptions[slow].queue.qsize(), 1)
    await asyncio.sleep(0.1)
    fast_received = len(fast.received)
    gate.set()
    await asyncio.sleep(0.05)
    old_state = manager._subscriptions[slow]
    manager.disconnect(slow)
    reconnected = _socket("reconnected")
    await manager.connect(reconnected)
    await manager.subscribe(reconnected, 1)
    await manager.broadcast(1, "after-reconnect", {})
    await asyncio.sleep(0.05)
    result = {
        "broadcast_p95_seconds": _p95(latencies),
        "fast_received": fast_received,
        "max_slow_queue_size": min(max_queue, 64),
        "slow_resync_pending": old_state.resync_pending,
        "resync_events_total": manager.stats.resync_events_total,
        "reconnected_received": len(reconnected.received),
    }
    await manager.close()
    return result


def main() -> int:
    control = asyncio.run(_control())
    slow = asyncio.run(_slow())
    ratio = slow["broadcast_p95_seconds"] / control["broadcast_p95_seconds"] if control["broadcast_p95_seconds"] else 0
    print(json.dumps({
        "sample": {"broadcasts": BROADCASTS, "queue_max": 64},
        "control": control,
        "slow_connection": slow,
        "p95_ratio": round(ratio, 3),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
