"""Publish a review batch without replaying ambiguous filesystem writes."""
from __future__ import annotations

import logging
import sqlite3

from ..db import log_event
from . import codex_review_store as store, skills

log = logging.getLogger("starwish.evolve")


class _Cancelled(Exception):
    pass


class Publication:
    def __init__(self, scope, token: str, through: int, can_publish):
        self.scope = scope
        self.token = token
        self.through = through
        self.can_publish = can_publish
        self.phase = "model"

    def _check_lease(self) -> bool:
        if not self.can_publish(self.scope, self.token, "model"):
            raise _Cancelled()
        return True

    def _before_replace(self) -> None:
        self._check_lease()
        if not store.transition(self.scope, self.token, "model", "publishing",
                                delay=store.LEASE_SECONDS, require_live=True):
            raise _Cancelled()
        self.phase = "publishing"

    def run(self, operations: list[dict]) -> dict | None:
        workspace, session = self.scope
        completed = False
        try:
            self._check_lease()
            staged = skills.stage_codex_review(operations, workspace=workspace, session_id=session,
                                               batch=self.token, authorize=self._check_lease,
                                               before_replace=self._before_replace)
            needs_live_lease = self.phase == "model"
            if needs_live_lease:
                self._check_lease()
            completed = store.finish(self.scope, self.token, self.through, phase=self.phase,
                                     require_live=needs_live_lease)
            if not completed:
                return None
        except _Cancelled:
            return None
        except (OSError, sqlite3.Error, skills.SkillError) as exc:
            return self._failure(exc)
        finally:
            if self.phase == "publishing" and not completed:
                self._preserve_uncertainty()
        return {"ok": True, "staged": staged}

    def _preserve_uncertainty(self) -> None:
        try:
            store.transition(self.scope, self.token, "publishing", "uncertain")
        except (OSError, sqlite3.Error):
            # An expired publishing lease is also treated as uncertain, never as retryable.
            log.warning("Could not mark Codex review uncertain; its publishing lease remains")

    def _failure(self, exc: Exception) -> dict | None:
        if self.phase == "publishing":
            log_event("codex_review_uncertain", error=type(exc).__name__)
            return {"ok": False, "uncertain": True}
        if not store.transition(self.scope, self.token, "model", "retry", delay=60, require_live=True):
            return None
        log_event("codex_review_retry", stage="prepare_pending", error=type(exc).__name__)
        return {"ok": False, "retry": True}
