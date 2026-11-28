"""Frame bounded Codex review records and retain the safe resume boundary."""
from __future__ import annotations

from pathlib import Path

from .codex_transcript import CodexDecoder
from .turn_stream import decode_json_line
from .turns import Turn

MAX_REVIEW_LINE_BYTES = 4 * 1024 * 1024


class CodexReviewReader:
    """Track bytes read separately from complete physical JSONL lines."""

    def __init__(self, path: Path, offset: int):
        self.offset = self.consumed = offset
        self.tail = bytearray()
        self._discarding = False
        self.decoder = CodexDecoder("codex", path, {}, review=True)

    def _append(self, data: bytes, start: int, stop: int) -> None:
        if self._discarding:
            return
        if len(self.tail) + stop - start > MAX_REVIEW_LINE_BYTES:
            self.tail.clear()
            self._discarding = True
        else:
            self.tail.extend(data[start:stop])

    def _end_line(self, end: int) -> None:
        row = None if self._discarding else decode_json_line(self.tail)
        self.decoder.consume(self.consumed, end, row)
        self.consumed = end
        self.tail.clear()
        self._discarding = False

    def feed(self, data: bytes) -> tuple[list[Turn], int]:
        base = self.offset
        self.offset += len(data)
        start = 0
        while start < len(data):
            newline = data.find(b"\n", start)
            if newline < 0:
                self._append(data, start, len(data))
                break
            stop = newline + 1
            self._append(data, start, stop)
            self._end_line(base + stop)
            start = stop
        return self.decoder.result(self.consumed)
