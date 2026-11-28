"""Resolve the configured log boundary without changing persisted cursor keys."""
from __future__ import annotations

from pathlib import Path

from . import adapters


def _resolve(path: str | Path) -> Path | None:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


class SourceScope:
    def __init__(self, client: str, client_cfg: dict, only_session: str | None):
        self.roots = tuple(resolved for root in adapters.roots(client, client_cfg) if (resolved := _resolve(root)) is not None)
        self.database = adapters.CLIENTS[client]["kind"] == "opencode"
        self.client = client
        self.only_session = only_session

    def allows(self, path: str | Path) -> bool:
        resolved = _resolve(path)
        if resolved is None:
            return False
        if self.database:
            return self.only_session is None and resolved in self.roots
        if not self._in_roots(resolved):
            return False
        return self.only_session is None or (
            self.client == "codex" and adapters.codex_rollout_session(resolved) == self.only_session
        )

    def _in_roots(self, resolved: Path) -> bool:
        return any(resolved != root and resolved.is_relative_to(root) for root in self.roots)
