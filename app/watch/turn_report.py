"""Report capture outcomes separately from source checkpoint advancement."""
from __future__ import annotations

import logging
import time

from .. import jobs
from ..db import log_event
from .adapters import CLIENTS

_LABELS = {"stars": "星", "proposals": "核心提案", "fragments": "任务碎片", "closed": "闭环", "failed": "任务失败"}
log = logging.getLogger("starwish.watch")


class TurnReport:
    def __init__(self, watch_cfg, status, client_stats):
        self.watch_cfg = watch_cfg
        self.status = status
        self.client_stats = client_stats
        self.totals = dict.fromkeys(_LABELS, 0)
        self.done = self.errors = 0
        self.job = None

    def begin(self, client: str) -> None:
        if self.job is None:
            title = CLIENTS.get(client, {}).get("title", client)
            self.job = jobs.start("watch", f"归纳 {title} 的对话")

    def skipped(self) -> None:
        self.status["skipped"] += 1

    def captured(self, client: str, result: dict | None) -> None:
        if result is None:  # Another path already completed this turn.
            return
        self.done += 1
        stats = self.client_stats(client)
        stats["turns"] += 1
        stats["last_turn"] = time.time()
        self.status["turns"] += 1
        for key in self.totals:
            self.totals[key] += result.get(key, 0)

    def failed(self, client: str, exc: Exception) -> None:
        self.errors += 1
        message = f"{type(exc).__name__}: {exc}"[:300]
        self.client_stats(client)["last_error"] = message
        self.status["last_error"] = message
        try:
            log_event("watch_error", client=client, error=message)
        except OSError:
            log.warning("Could not save watch error for %s", client, exc_info=True)

    def finish(self, *, retry: bool = False, interrupted: bool = False) -> None:
        self.status["last_run"] = time.time()
        if self.job is None:
            return
        failed = retry or interrupted or self.errors > 0
        jobs.finish(self.job, "failed" if failed else "done", self._detail(retry, interrupted))
        self._organize()

    def _detail(self, retry: bool, interrupted: bool) -> str:
        detail = [f"已归纳 {self.done} 轮"]
        detail.extend(f"{label} {self.totals[key]}" for key, label in _LABELS.items() if self.totals[key])
        if self.errors:
            detail.append(f"归纳失败 {self.errors} 轮")
        if retry:
            detail.append("余下轮次等待重试")
        if interrupted:
            detail.append("处理或保存游标时中断")
        return "，".join(detail)

    def _organize(self) -> None:
        if (self.totals["stars"] or self.totals["closed"]) and self.watch_cfg.get("organize_after", True):
            try:
                from .. import organize

                organize.schedule()
            except (OSError, RuntimeError):
                log.warning("Could not schedule organize after capture", exc_info=True)
