"""Keep an active source cursor aligned with its last successful save."""

from __future__ import annotations


class CursorCheckpoint:
    def __init__(self, cursor: dict, save):
        self.cursor = cursor
        self._save = save
        self._committed = cursor.copy()

    def save(self) -> None:
        # Nested values must be replaced, not mutated, between saves.
        pending = self.cursor.copy()
        try:
            self._save()
        except Exception:
            self.cursor.clear()
            self.cursor.update(self._committed)
            raise
        self._committed = pending
