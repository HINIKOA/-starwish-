"""Decode experimental DeepSeek Harness transcripts into resumable turns."""
from __future__ import annotations

from pathlib import Path

from .transcript_text import nested_text
from .turn_stream import Builder, complete_end, iter_lines
from .turns import Turn, tool_desc


def read_dsh_bytes(path: Path) -> bytes | None:
    if not path.name.endswith(".zstd"):
        return path.read_bytes()
    try:
        import zstandard  # type: ignore
    except ImportError:
        return None
    out = bytearray()
    decoder = zstandard.ZstdDecompressor()
    try:
        with path.open("rb") as raw, decoder.stream_reader(raw, read_across_frames=True) as stream:
            while chunk := stream.read(1 << 16):
                out.extend(chunk)
    except zstandard.ZstdError:
        # Return a readable prefix, but never interpret a wholly unreadable file as empty.
        return bytes(out) if out else None
    return bytes(out)


def _chunks(fields: dict) -> str:
    texts = fields.get("texts")
    return "".join(text for text in texts if isinstance(text, str)) if isinstance(texts, list) else ""


def _update_session(meta: dict, event: dict) -> None:
    for source, target in (("id", "session_id"), ("cwd", "cwd")):
        value = event.get(source)
        if isinstance(value, str) and value:
            meta[target] = value


def _reply(builder: Builder, kind: str, data, fields: dict, end: int) -> None:
    if kind == "text-chunks":
        builder.assistant(_chunks(fields), end)
    elif kind == "assistant/chunk":
        text = fields.get("text")
        if builder.cur is not None and isinstance(text, str):
            builder.cur.assistant_text += text
    else:
        builder.assistant(nested_text(data), end)


def _apply(builder: Builder, event: dict, start: int, end: int) -> None:
    kind = str(event.get("type") or "")
    data = event.get("data")
    if kind == "user" or kind.startswith("user/"):
        builder.user(nested_text(data), event.get("time"), start, end)
        return
    fields = data if isinstance(data, dict) else {}
    builder.touch(end)
    if kind == "session":
        _update_session(builder.meta, event)
    elif "turn-end" in kind or "turn/end" in kind or kind.endswith("turn-stopped"):
        builder.finish_turn(end)
    elif kind == "text-chunks" or kind.startswith("assistant/"):
        _reply(builder, kind, data, fields, end)
    elif "tool" in kind and fields.get("name"):
        builder.tool(tool_desc(fields["name"], fields.get("input") or fields.get("args")), end)


def parse_dsh(client: str, data: bytes, base: int, meta: dict, path: Path) -> tuple[list[Turn], int]:
    meta.setdefault("session_id", path.parent.name)
    builder = Builder(client, meta)
    for start, end, event in iter_lines(data, base):
        if isinstance(event, dict):
            _apply(builder, event, start, end)
        else:
            builder.touch(end)
    return builder.result(complete_end(data, base))
