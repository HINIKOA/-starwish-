"""Persist skill counters and allocate revisions under a shared lock."""
from __future__ import annotations

import json
import math
import time
from contextlib import contextmanager
from pathlib import Path

from .. import config
from ..snapshot_guard import soul_guard
from .skill_storage import atomic_write, file_lock

_ACTIVITY = {"views", "injections", "good", "bad"}


class UsageStore:
    def __init__(self, path, lock):
        self.path = path
        self.lock = lock

    @staticmethod
    def _read(path: Path) -> dict:
        try:
            return json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    @soul_guard()
    def read(self) -> dict:
        return self._read(self.path())

    @contextmanager
    def _update(self, name: str):
        with soul_guard(), self.lock:
            path = self.path()
            with file_lock(path.with_suffix(".lock")):
                usage = self._read(path)
                record = usage.setdefault(name, {"created_at": time.time()})
                yield record
                atomic_write(path, json.dumps(usage, ensure_ascii=False, indent=1))

    def set(self, name: str, **fields) -> None:
        with self._update(name) as record:
            record.update(fields)

    def bump(self, name: str, field: str, n: int = 1, **extra) -> None:
        with self._update(name) as record:
            record[field] = int(record.get(field, 0)) + n
            if field in _ACTIVITY:
                record["last_used"] = time.time()
            record.update(extra)

    def reserve_revision(self, name: str) -> int:
        with self._update(name) as record:
            revision = int(record.get("rev", 0)) + 1
            record.update(rev=revision, updated_at=time.time())
        return revision


def brightness(rec: dict, now: float | None = None, *, memory: dict | None = None) -> float:
    """Match star decay while letting a listing reuse one settings snapshot."""
    now = now or time.time()
    cfg = config.load_config()["memory"] if memory is None else memory
    ref = max(rec.get("created_at") or 0, rec.get("last_used") or 0, rec.get("updated_at") or 0)
    decay = 0.5 ** (max(0.0, now - ref) / 86400 / max(0.1, float(cfg.get("half_life_days", 30))))
    use = int(rec.get("views", 0)) + int(rec.get("injections", 0))
    fb = 1 + 0.15 * int(rec.get("good", 0)) - 0.1 * int(rec.get("bad", 0))
    value = decay * (1 + math.log(1 + use)) * max(0.3, fb)
    return round(min(3.0, max(float(cfg.get("brightness_floor", 0.08)), value)), 4)
