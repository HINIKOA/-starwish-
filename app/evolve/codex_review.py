"""Durable, per-workspace and per-session review of completed Codex turns."""
from __future__ import annotations

import sqlite3
import threading

from .. import config, maintenance
from ..db import log_event
from . import codex_review_candidates as candidates
from . import codex_review_model as model
from . import codex_review_store as store
from .codex_review_intake import authorized as _authorized, enabled as _enabled, ingest as ingest
from .codex_review_publication import Publication
from .codex_review_recovery import acknowledge as acknowledge, recoveries as recoveries, status as status

_GUARD = threading.Lock()
_claim = store.claim
_mark = store.transition


def _settings(cfg):
    s = cfg.get("evolve") or {}
    return int(s.get("nudge_interval", 10)), max(0, min(int(s.get("max_ops", 5)), 5))


def _can_publish(scope, token, phase="publishing") -> bool:
    # Called under the same pending lock used for recovery; a resolved worker cannot publish later.
    return (store.live(scope, token, phase) and _authorized(scope[0])
            and _enabled(config.load_config()))


def approval_allowed(record: dict) -> bool:
    workspace = record.get("workspace")
    return (isinstance(workspace, str) and _authorized(workspace)
            and candidates.approval_allowed(record.get("op"), candidates.scope_mark(workspace)))


def _finish_if_revoked(batch: store.ReviewBatch) -> bool:
    if _authorized(batch.scope[0]):
        return False
    store.finish(batch.scope, batch.token, batch.through, phase="model", require_live=True)
    return True


def _retry_model(batch: store.ReviewBatch, exc: model.ModelFailure) -> dict | None:
    if _finish_if_revoked(batch) or not _can_publish(batch.scope, batch.token, "model"):
        return None
    if not _mark(batch.scope, batch.token, "model", "retry", delay=60, require_live=True):
        return None
    log_event("codex_review_retry", error=str(exc))
    return {"ok": False, "retry": True}


def run_once(cfg=None, *, only_session: str | None = None) -> dict | None:
    cfg = cfg or config.load_config()
    if not _enabled(cfg):
        return None
    interval, limit = _settings(cfg)
    if interval <= 0 or not maintenance.llm_ready(cfg) or not store.has_turns_table():
        return None
    batch = _claim(interval, only_session=only_session)
    if batch is None or _finish_if_revoked(batch):
        return None
    return _run_batch(batch, limit, cfg)


def _run_batch(batch: store.ReviewBatch, limit: int, cfg: dict) -> dict | None:
    def permit() -> bool:
        return _can_publish(batch.scope, batch.token, "model")

    if not permit():
        return None
    workspace, session = batch.scope
    try:
        reviewed = model.review(workspace, batch.samples, limit, cfg, permit=permit)
    except model.ModelFailure as exc:
        return _retry_model(batch, exc)
    if _finish_if_revoked(batch) or reviewed is None:
        return None
    ops, sample_count = reviewed
    result = Publication(batch.scope, batch.token, batch.through, _can_publish).run(ops)
    if result and result["ok"]:
        result.update(turns=batch.count, samples=sample_count)
        log_event("codex_review", **result, session_id=session, workspace=workspace)
    return result


def spawn(*, only_session: str | None = None) -> bool:
    if not _GUARD.acquire(blocking=False):
        return False

    def run():
        try:
            run_once(only_session=only_session)
        except (OSError, ValueError, sqlite3.Error) as exc:
            log_event("codex_review_error", error=type(exc).__name__)
        finally:
            _GUARD.release()

    try:
        threading.Thread(target=run, daemon=True, name="starwish-codex-review").start()
    except RuntimeError:
        _GUARD.release()
        raise
    return True
