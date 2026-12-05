"""
Zero-Dependency Structured Logging & TelemetrySink Observability Hooks.

Provides:
- `TelemetrySink` protocol (`increment`, `observe`, `gauge`, `emit_event`) for wiring
  Prometheus, OpenTelemetry, StatsD, or Datadog without adding runtime dependencies.
- `NoOpTelemetrySink` zero-overhead default sink.
- `InMemoryTelemetrySink` thread-safe sink for diagnostics, tests, and embedded monitoring.
- `SafeTelemetrySink` fail-safe wrapper guaranteeing telemetry exporter faults never abort
  transactional control-plane operations (Gate 1, Gate 2, verification, exposure admission).
- `emit_structured_log` and `sanitize_log_fields` for single-line JSON structured logging
  with automatic credential/signature/secret redaction.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

# Standardized metric identifiers for dashboards and alerting rules.
METRIC_GATE1_DECISIONS = "rollback_control.gate1.decisions"
METRIC_GATE1_LATENCY_MS = "rollback_control.gate1.latency_ms"
METRIC_GATE2_DECISIONS = "rollback_control.gate2.decisions"
METRIC_GATE2_LATENCY_MS = "rollback_control.gate2.latency_ms"
METRIC_GATE2_STALE_BLOCKED = "rollback_control.gate2.stale_blocked"
METRIC_RETRY_DECISIONS = "rollback_control.retry.decisions"
METRIC_DISPATCH_OUTCOMES = "rollback_control.dispatch.outcomes"
METRIC_VERIFIER_CHECKS = "rollback_control.verifier.checks"
METRIC_EXPOSURE_EVENTS = "rollback_control.exposure.events"
METRIC_KEY_REVOCATIONS = "rollback_control.trust.key_revocations"
METRIC_OBLIGATIONS_OPEN_COUNT = "rollback_control.obligations.open_count"
METRIC_OBLIGATIONS_MAX_OPEN_AGE = "rollback_control.obligations.max_open_age"
METRIC_OBLIGATIONS_OPEN_AGE = "rollback_control.obligations.open_age"
METRIC_STORAGE_BUSY_RETRIES = "rollback_control.storage.busy_retries"

REDACTED_VALUE = "[REDACTED]"
SENSITIVE_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "secret",
        "credential",
        "password",
        "signature",
        "authorization",
        "api_key",
        "private_key",
    }
)

_OBS_LOGGER = logging.getLogger("rollback_control.observability")


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(tok in lowered for tok in SENSITIVE_KEY_TOKENS)


def sanitize_log_fields(value: Any, *, _depth: int = 0) -> Any:
    """Recursively redacts secret/credential/signature fields before emitting logs or telemetry."""
    if _depth >= 8:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                sanitized[key_str] = REDACTED_VALUE
            else:
                sanitized[key_str] = sanitize_log_fields(v, _depth=_depth + 1)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [sanitize_log_fields(item, _depth=_depth + 1) for item in value]
    if isinstance(value, bytes):
        return f"<bytes:{len(value)}>"
    return value


def normalize_reason_code(reason: str | None, default: str = "UNKNOWN") -> str:
    """Extracts a low-cardinality reason code prefix (before ':') for safe metric tagging."""
    if not reason:
        return default
    head = str(reason).split(":", 1)[0].strip()
    return head or default


def emit_structured_log(
    logger: logging.Logger,
    level: int,
    event: str,
    **fields: Any,
) -> None:
    """
    Emits a single-line JSON structured log entry when `logger` is enabled for `level`.
    Automatically redacts sensitive keys and attaches structured `extra` metadata.
    """
    if not logger.isEnabledFor(level):
        return
    sanitized = sanitize_log_fields(fields)
    payload = {"event": event, **sanitized}
    logger.log(
        level,
        json.dumps(payload, sort_keys=True, default=str, separators=(",", ":")),
        extra={"rc_event": event, "rc_fields": sanitized},
    )


@runtime_checkable
class TelemetrySink(Protocol):
    """Zero-dependency metrics and structured event sink protocol."""

    def increment(self, name: str, value: int = 1, tags: dict[str, str] | None = None) -> None:
        """Increments a monotonic counter metric."""
        ...

    def observe(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        """Records a distribution/histogram observation (e.g. latency, obligation age)."""
        ...

    def gauge(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        """Sets a point-in-time gauge value."""
        ...

    def emit_event(self, event_type: str, fields: dict[str, Any]) -> None:
        """Emits a structured operational event."""
        ...


class NoOpTelemetrySink:
    """Default zero-overhead TelemetrySink implementation."""

    def increment(self, name: str, value: int = 1, tags: dict[str, str] | None = None) -> None:
        return None

    def observe(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        return None

    def gauge(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        return None

    def emit_event(self, event_type: str, fields: dict[str, Any]) -> None:
        return None


def _tag_key(name: str, tags: dict[str, str] | None) -> tuple[str, tuple[tuple[str, str], ...]]:
    if not tags:
        return (name, ())
    return (name, tuple(sorted((str(k), str(v)) for k, v in tags.items())))


@dataclass
class InMemoryTelemetrySink:
    """
    Thread-safe in-memory TelemetrySink for testing, CLI diagnostics, and embedded metrics export.
    Bounds observation history and event buffers to prevent unbounded memory growth.
    """

    max_observations_per_key: int = 1024
    max_events: int = 2048
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _counters: dict[tuple[str, tuple[tuple[str, str], ...]], int] = field(
        default_factory=dict, init=False, repr=False
    )
    _observations: dict[tuple[str, tuple[tuple[str, str], ...]], deque[float]] = field(
        default_factory=dict, init=False, repr=False
    )
    _gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = field(
        default_factory=dict, init=False, repr=False
    )
    _events: deque[dict[str, Any]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_observations_per_key, bool)
            or not isinstance(self.max_observations_per_key, int)
            or self.max_observations_per_key < 1
        ):
            raise ValueError("max_observations_per_key must be an integer >= 1")
        if isinstance(self.max_events, bool) or not isinstance(self.max_events, int) or self.max_events < 1:
            raise ValueError("max_events must be an integer >= 1")
        self._events = deque(maxlen=self.max_events)

    def increment(self, name: str, value: int = 1, tags: dict[str, str] | None = None) -> None:
        key = _tag_key(name, tags)
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + int(value)

    def observe(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        key = _tag_key(name, tags)
        with self._lock:
            bucket = self._observations.get(key)
            if bucket is None:
                bucket = deque(maxlen=self.max_observations_per_key)
                self._observations[key] = bucket
            bucket.append(float(value))

    def gauge(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        key = _tag_key(name, tags)
        with self._lock:
            self._gauges[key] = float(value)

    def emit_event(self, event_type: str, fields: dict[str, Any]) -> None:
        sanitized = sanitize_log_fields(fields)
        with self._lock:
            self._events.append({"event_type": str(event_type), "fields": sanitized})

    def counter_value(self, name: str, tags: dict[str, str] | None = None) -> int:
        """Returns exact tagged counter value, or sum across all tag sets matching `tags` subset."""
        with self._lock:
            if tags is None:
                return sum(v for (metric_name, _), v in self._counters.items() if metric_name == name)
            expected = {(str(k), str(v)) for k, v in tags.items()}
            return sum(
                v
                for (metric_name, tag_tuple), v in self._counters.items()
                if metric_name == name and expected.issubset(tag_tuple)
            )

    def observations_for(self, name: str, tags: dict[str, str] | None = None) -> list[float]:
        with self._lock:
            if tags is None:
                out: list[float] = []
                for (metric_name, _), values in self._observations.items():
                    if metric_name == name:
                        out.extend(values)
                return out
            expected = {(str(k), str(v)) for k, v in tags.items()}
            out = []
            for (metric_name, tag_tuple), values in self._observations.items():
                if metric_name == name and expected.issubset(tag_tuple):
                    out.extend(values)
            return out

    def gauge_value(self, name: str, tags: dict[str, str] | None = None) -> float | None:
        with self._lock:
            if tags is not None:
                exact = _tag_key(name, tags)
                if exact in self._gauges:
                    return self._gauges[exact]
                expected = {(str(k), str(v)) for k, v in tags.items()}
                for (metric_name, tag_tuple), val in self._gauges.items():
                    if metric_name == name and expected.issubset(tag_tuple):
                        return val
                return None
            for (metric_name, _), val in self._gauges.items():
                if metric_name == name:
                    return val
            return None

    def events_for(self, event_type: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if event_type is None:
                return list(self._events)
            return [e for e in self._events if e["event_type"] == event_type]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "counters": {f"{n}{dict(t) if t else ''}": v for (n, t), v in self._counters.items()},
                "gauges": {f"{n}{dict(t) if t else ''}": v for (n, t), v in self._gauges.items()},
                "observation_counts": {
                    f"{n}{dict(t) if t else ''}": len(v) for (n, t), v in self._observations.items()
                },
                "event_count": len(self._events),
            }

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._observations.clear()
            self._gauges.clear()
            self._events.clear()


class SafeTelemetrySink:
    """
    Fail-safe decorator around any `TelemetrySink` that isolates exporter exceptions
    so broken observability pipelines never abort transactional control-plane paths.
    """

    def __init__(self, inner: TelemetrySink | None = None) -> None:
        self._inner: TelemetrySink = inner if inner is not None else NoOpTelemetrySink()
        self.error_count: int = 0

    @property
    def inner(self) -> TelemetrySink:
        return self._inner

    def increment(self, name: str, value: int = 1, tags: dict[str, str] | None = None) -> None:
        try:
            self._inner.increment(name, value=value, tags=tags)
        except Exception as exc:  # noqa: BLE001 - intentional isolation boundary for external sinks
            self.error_count += 1
            emit_structured_log(
                _OBS_LOGGER,
                logging.WARNING,
                "TELEMETRY_SINK_ERROR",
                method="increment",
                metric=name,
                error=str(exc),
            )

    def observe(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        try:
            self._inner.observe(name, value=value, tags=tags)
        except Exception as exc:  # noqa: BLE001 - intentional isolation boundary for external sinks
            self.error_count += 1
            emit_structured_log(
                _OBS_LOGGER,
                logging.WARNING,
                "TELEMETRY_SINK_ERROR",
                method="observe",
                metric=name,
                error=str(exc),
            )

    def gauge(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
        try:
            self._inner.gauge(name, value=value, tags=tags)
        except Exception as exc:  # noqa: BLE001 - intentional isolation boundary for external sinks
            self.error_count += 1
            emit_structured_log(
                _OBS_LOGGER,
                logging.WARNING,
                "TELEMETRY_SINK_ERROR",
                method="gauge",
                metric=name,
                error=str(exc),
            )

    def emit_event(self, event_type: str, fields: dict[str, Any]) -> None:
        try:
            self._inner.emit_event(event_type, sanitize_log_fields(fields))
        except Exception as exc:  # noqa: BLE001 - intentional isolation boundary for external sinks
            self.error_count += 1
            emit_structured_log(
                _OBS_LOGGER,
                logging.WARNING,
                "TELEMETRY_SINK_ERROR",
                method="emit_event",
                event_type=event_type,
                error=str(exc),
            )


def wrap_telemetry(sink: TelemetrySink | None) -> SafeTelemetrySink:
    """Normalizes None / raw TelemetrySink / SafeTelemetrySink into a fail-safe sink."""
    if isinstance(sink, SafeTelemetrySink):
        return sink
    return SafeTelemetrySink(sink)
