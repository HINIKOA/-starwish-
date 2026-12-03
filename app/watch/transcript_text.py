"""Extract displayable text from nested event data, excluding reasoning."""
from __future__ import annotations

from collections.abc import Iterator

_TEXT_TYPES = (None, "text", "input_text", "output_text")
_HIDDEN_TYPES = ("reasoning", "thinking", "redacted_thinking", "analysis")
_HIDDEN_KEYS = ("reasoning", "thinking", "signature")


def _text_block(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and value.get("type") in _TEXT_TYPES:
        text = value.get("text")
        return text if isinstance(text, str) else ""
    return ""


def message_text(content) -> str:
    if isinstance(content, dict):
        if content.get("type") not in _TEXT_TYPES:
            return ""
        body = content.get("content")
        if isinstance(body, (list, tuple)):
            content = body
        else:
            return _text_block(content) or (body if isinstance(body, str) else "")
    if isinstance(content, (list, tuple)):
        return "\n".join(text for block in content if (text := _text_block(block)))
    return _text_block(content)


def _object_parts(value: dict, depth: int) -> Iterator[str]:
    if value.get("type") in _HIDDEN_TYPES:
        return
    for key, child in value.items():
        if key in _HIDDEN_KEYS:
            continue
        if key in ("text", "content", "message") and isinstance(child, str):
            yield child
        else:
            yield from _parts(child, depth - 1)


def _parts(value, depth: int) -> Iterator[str]:
    if depth < 0:
        return
    if isinstance(value, dict):
        yield from _object_parts(value, depth)
    elif isinstance(value, list):
        for child in value:
            yield from _parts(child, depth - 1)


def nested_text(value) -> str:
    return "\n".join(_parts(value, 6))
