"""Shared admission policy for discovering, notifying, and consuming sources."""
from __future__ import annotations

from .adapters import CLIENTS
from .source_scope import SourceScope


class WatchPolicy:
    def __init__(self, watch: dict, only_session: str | None):
        self.watch = watch
        self.only_session = only_session
        self.clients = watch.get("clients") or {}

    @property
    def enabled(self) -> bool:
        return bool(self.watch.get("enabled", True))

    @property
    def idle(self) -> float:
        return float(self.watch.get("idle_sec") or 45)

    @property
    def hot_days(self) -> float:
        return float(self.watch.get("hot_days") or 3)

    def client_config(self, client: str) -> dict:
        return self.clients.get(client) or {}

    def allows(self, client: str) -> bool:
        if not self.enabled or client not in CLIENTS:
            return False
        if self.only_session is not None and client != "codex":
            return False
        return bool(self.client_config(client).get("enabled", False))

    def enabled_clients(self) -> list[str]:
        return [client for client in CLIENTS if self.allows(client)]

    def source(self, client: str) -> SourceScope:
        return SourceScope(client, self.client_config(client), self.only_session)
