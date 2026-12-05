"""
Pluggable ClockAuthority contract for monotonic deadline and freshness checks ([0073]).
Provides:
- SimulationClock: deterministic logical integer clock for offline scenarios and tests.
- MonotonicClockAuthority: production monotonic clock with wall-clock rollback and drift
  uncertainty detection that fails closed when an unexpired interval cannot be proved.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Protocol, runtime_checkable


@runtime_checkable
class ClockAuthority(Protocol):
    """Authoritative clock contract used for token expiry, Gate 2 deadlines, and retries."""

    @property
    def authority_id(self) -> str: ...

    def now(self) -> int: ...

    def check_instant(self) -> tuple[int, bool, str]: ...


class SimulationClock:
    """Deterministic integer clock for tests, benchmarks, and offline scenarios."""

    def __init__(self, initial_time: int = 0, authority_id: str = "SIMULATION_MONOTONIC_CLOCK"):
        self._authority_id = authority_id
        self._time = int(initial_time)
        self._uncertainty_reason: str | None = None
        self._lock = threading.RLock()

    @property
    def authority_id(self) -> str:
        return self._authority_id

    @property
    def current_time(self) -> int:
        with self._lock:
            return self._time

    @current_time.setter
    def current_time(self, value: int) -> None:
        with self._lock:
            self._time = int(value)

    def inject_uncertainty(self, reason: str = "CLOCK_UNCERTAINTY_INJECTED") -> None:
        with self._lock:
            self._uncertainty_reason = reason

    def clear_uncertainty(self) -> None:
        with self._lock:
            self._uncertainty_reason = None

    def now(self) -> int:
        with self._lock:
            return self._time

    def check_instant(self) -> tuple[int, bool, str]:
        with self._lock:
            if self._uncertainty_reason is not None:
                return self._time, False, self._uncertainty_reason
            return self._time, True, "OK"


class MonotonicClockAuthority:
    """
    Production clock authority grounded in `time.monotonic()` with wall-clock rollback
    and drift detection ([0073]). Fails closed (returns is_trustworthy=False) if wall
    time rolls backward or diverges from monotonic elapsed time beyond `max_wall_drift_sec`.
    """

    def __init__(
        self,
        *,
        max_wall_drift_sec: float = 5.0,
        authority_id: str = "SYSTEM_MONOTONIC_CLOCK_V1",
        monotonic_fn: Callable[[], float] | None = None,
        wall_fn: Callable[[], float] | None = None,
    ):
        if max_wall_drift_sec < 0:
            raise ValueError("max_wall_drift_sec must be >= 0")
        self._authority_id = authority_id
        self._max_wall_drift_sec = float(max_wall_drift_sec)
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._wall_fn = wall_fn or time.time
        self._lock = threading.RLock()
        self._anchor_mono = float(self._monotonic_fn())
        self._anchor_wall = float(self._wall_fn())
        self._last_wall = self._anchor_wall

    @property
    def authority_id(self) -> str:
        return self._authority_id

    def _current_monotonic_epoch(self) -> tuple[int, float, float]:
        mono_now = float(self._monotonic_fn())
        wall_now = float(self._wall_fn())
        elapsed = mono_now - self._anchor_mono
        instant = int(self._anchor_wall + elapsed)
        return instant, elapsed, wall_now

    def now(self) -> int:
        with self._lock:
            instant, _, _ = self._current_monotonic_epoch()
            return instant

    def check_instant(self) -> tuple[int, bool, str]:
        with self._lock:
            instant, elapsed, wall_now = self._current_monotonic_epoch()
            if elapsed < 0:
                return instant, False, "MONOTONIC_CLOCK_REGRESSION"
            if wall_now + self._max_wall_drift_sec < self._last_wall:
                return instant, False, "WALL_CLOCK_ROLLBACK_DETECTED"
            expected_wall = self._anchor_wall + elapsed
            if abs(wall_now - expected_wall) > self._max_wall_drift_sec:
                return instant, False, "CLOCK_DRIFT_UNCERTAINTY_EXCEEDED"
            self._last_wall = max(self._last_wall, wall_now)
            return instant, True, "OK"
