"""Admit completed Codex turns only into an authorized workspace queue."""
from __future__ import annotations

import os
from pathlib import Path

from .. import config
from ..watch.codex_event_scope import native_id
from ..watch.codex_scope import git_root, local_soul, manual_grant
from ..watch.turns import Turn, clip
from . import codex_review_store as store

def enabled(cfg: dict) -> bool:
    return bool((cfg.get("evolve") or {}).get("enabled", True))


def authorized(workspace: str) -> bool:
    path = Path(workspace)
    return local_soul(config.SOUL_DIR) and git_root(path) == path and manual_grant(config.SOUL_DIR, path)


def _valid_evidence(turn: Turn) -> bool:
    return (isinstance(turn.user_text, str) and bool(turn.user_text.strip())
            and (turn.assistant_text is None or isinstance(turn.assistant_text, str)))


def _eligible(turn: Turn) -> bool:
    return (turn.client == "codex" and not turn.delegated and turn.turn_complete
            and native_id(turn.session_id) and native_id(turn.native_turn_id) and _valid_evidence(turn))


def ingest(turn: Turn, cfg: dict) -> int:
    if not enabled(cfg) or not _eligible(turn):
        return 0
    root = git_root(turn.cwd)
    if root is None:
        return 0
    workspace = os.path.normcase(str(root))
    if not authorized(workspace):
        return 0
    cap = max(1, min(int((cfg.get("evolve") or {}).get("buffer_turns", 40)), 100))
    scope = (workspace, turn.session_id)
    with store.transaction() as db:
        if not authorized(workspace):
            return 0
        return store.append_turn(db, scope, turn.native_turn_id,
                                 clip(turn.user_text, 1500), clip(turn.assistant_text, 1500), cap)
