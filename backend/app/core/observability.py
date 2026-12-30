"""Lightweight in-process stage metrics with request/run correlation.

Only stage names, durations, outcome flags and request/run ids are recorded —
never message bodies, attachment contents or credentials.
"""

from __future__ import annotations

import contextvars
import logging
import time
from collections import deque
from typing import Any

logger = logging.getLogger("muse.metrics")
_SAMPLES = 512
_request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_stage_samples: dict[str, deque[float]] = {}
_stage_counts: dict[str, int] = {}
_stage_errors: dict[str, int] = {}


def current_request_id() -> str:
    return _request_id.get()


def set_request_id(value: str):
    return _request_id.set(value)


def reset_request_id(token) -> None:
    _request_id.reset(token)


def record(stage: str, seconds: float, *, result: str = "ok", run_id: int | None = None,
           request_id: str | None = None) -> None:
    """Record one stage observation and emit a body-free structured log line."""
    samples = _stage_samples.setdefault(stage, deque(maxlen=_SAMPLES))
    samples.append(seconds)
    _stage_counts[stage] = _stage_counts.get(stage, 0) + 1
    if result != "ok":
        _stage_errors[stage] = _stage_errors.get(stage, 0) + 1
    logger.info(
        "metric stage=%s duration_ms=%.2f result=%s request_id=%s run_id=%s",
        stage, seconds * 1000, result, request_id or current_request_id(),
        "-" if run_id is None else run_id,
    )


def _p95(values: deque[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(int(len(ordered) * 0.95), len(ordered) - 1)
    return round(ordered[index], 4)


def snapshot() -> dict[str, Any]:
    """Return aggregate stage counters/latencies for the readiness endpoint."""
    return {
        stage: {
            "count": _stage_counts.get(stage, 0),
            "errors": _stage_errors.get(stage, 0),
            "p95_seconds": _p95(samples),
        }
        for stage, samples in _stage_samples.items()
    }


def reset() -> None:
    """Clear observations (tests only)."""
    _stage_samples.clear()
    _stage_counts.clear()
    _stage_errors.clear()
