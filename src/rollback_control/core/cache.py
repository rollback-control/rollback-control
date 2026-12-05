"""
Zero-dependency bounded LRU caches, storage-authoritative read-through views,
and bounded event ring buffers for long-running coordinator processes.
Prevents unbounded memory growth and cross-worker cache staleness.
"""

from __future__ import annotations

import copy
import threading
from collections import OrderedDict, deque
from collections.abc import Iterator, MutableMapping
from typing import Any, overload

from rollback_control.storage.protocol import StorageBackend


class BoundedLRUCache[K, V](MutableMapping[K, V]):
    """Thread-safe bounded LRU mapping backed by OrderedDict."""

    def __init__(self, max_size: int = 1024):
        if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 1:
            raise ValueError(f"max_size must be an integer >= 1, got {max_size!r}")
        self._max_size = max_size
        self._data: OrderedDict[K, V] = OrderedDict()
        self._lock = threading.RLock()
        self._eviction_count = 0

    @property
    def max_size(self) -> int:
        return self._max_size

    @property
    def eviction_count(self) -> int:
        with self._lock:
            return self._eviction_count

    def __getitem__(self, key: K) -> V:
        with self._lock:
            val = self._data[key]
            self._data.move_to_end(key)
            return val

    def __setitem__(self, key: K, value: V) -> None:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = value
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)
                self._eviction_count += 1

    def __delitem__(self, key: K) -> None:
        with self._lock:
            del self._data[key]

    def __iter__(self) -> Iterator[K]:
        with self._lock:
            return iter(list(self._data.keys()))

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._data

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class AuthoritativeOutboxView(BoundedLRUCache[Any, dict[str, Any]]):
    """
    Bounded LRU outbox view backed by StorageBackend as the single source of truth.
    Lookups for (tenant_id, execution_id, occurrence_id) read fresh durable state from
    storage so multi-worker updates are immediately visible and never stale, while
    bounding in-memory entries to `max_size`.
    """

    def __init__(self, storage_engine: StorageBackend, max_size: int = 1024):
        super().__init__(max_size=max_size)
        self._storage_engine = storage_engine

    def _read_authoritative(self, key: Any) -> dict[str, Any] | None:
        if (
            isinstance(key, tuple)
            and len(key) == 3
            and all(isinstance(part, str) for part in key)
        ):
            tenant_id, exec_id, occ_id = key
            db_row = self._storage_engine.get_outbox_row(tenant_id, exec_id, occ_id)
            if db_row is not None:
                fresh = copy.deepcopy(db_row)
                super().__setitem__(key, fresh)
                return fresh
        return None

    def __getitem__(self, key: Any) -> dict[str, Any]:
        fresh = self._read_authoritative(key)
        if fresh is not None:
            return fresh
        return super().__getitem__(key)

    def __contains__(self, key: object) -> bool:
        if self._read_authoritative(key) is not None:
            return True
        return super().__contains__(key)


class BoundedEventLog:
    """
    Thread-safe bounded ring buffer for in-memory coordinator audit events.
    Full durable history remains persisted in the StorageBackend `event_log` table,
    while in-memory retention stays capped at `max_size` entries.
    """

    def __init__(self, max_size: int = 2048):
        if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 1:
            raise ValueError(f"max_size must be an integer >= 1, got {max_size!r}")
        self._max_size = max_size
        self._entries: deque[dict[str, Any]] = deque(maxlen=max_size)
        self._lock = threading.RLock()
        self._total_logged = 0

    @property
    def max_size(self) -> int:
        return self._max_size

    @property
    def total_logged(self) -> int:
        with self._lock:
            return self._total_logged

    def next_step(self) -> int:
        with self._lock:
            return self._total_logged + 1

    def append(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._entries.append(entry)
            self._total_logged += 1

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __iter__(self) -> Iterator[dict[str, Any]]:
        with self._lock:
            return iter(list(self._entries))

    @overload
    def __getitem__(self, index: int) -> dict[str, Any]: ...

    @overload
    def __getitem__(self, index: slice) -> list[dict[str, Any]]: ...

    def __getitem__(self, index: int | slice) -> dict[str, Any] | list[dict[str, Any]]:
        with self._lock:
            if isinstance(index, slice):
                return list(self._entries)[index]
            return self._entries[index]
