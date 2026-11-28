"""Watch job admission: keep forced duplicates, coalesce ordinary polls."""
from __future__ import annotations

import queue
import threading
import time
from collections import Counter

from .turns import Turn

WorkKey = tuple[str, str]
WorkItem = tuple[str, str | Turn, bool, str]


class WatchWorkQueue:
    def __init__(self):
        self.ready: queue.Queue[WorkItem] = queue.Queue()
        self._counts: Counter[WorkKey] = Counter()
        self._delayed: dict[WorkKey, tuple[float, bool, str]] = {}
        self._lock = threading.Lock()

    def enqueue(self, kind: str, key: str, force: bool, hint: str, delay: float) -> None:
        identity = (kind, key)
        with self._lock:
            if delay > 0:
                self._delayed[identity] = (time.time() + delay, force, hint)
            else:
                self._push(identity, force, hint)

    def _push(self, identity: WorkKey, force: bool, hint: str) -> None:
        if self._counts[identity] and not force:
            return
        self._counts[identity] += 1
        self.ready.put_nowait((*identity, force, hint))

    def release(self, *, force_all: bool = False) -> None:
        now = time.time()
        with self._lock:
            for identity, (due, force, hint) in list(self._delayed.items()):
                if force_all or due <= now:
                    del self._delayed[identity]
                    self._push(identity, force, hint)

    def started(self, item: WorkItem) -> None:
        kind, key, _, _ = item
        if not isinstance(key, str):
            return
        identity = (kind, key)
        with self._lock:
            if self._counts[identity] > 1:
                self._counts[identity] -= 1
            else:
                self._counts.pop(identity, None)

    def size(self) -> int:
        with self._lock:
            return self.ready.qsize() + len(self._delayed)
