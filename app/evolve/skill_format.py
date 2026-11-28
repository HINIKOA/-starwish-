"""Parse, validate, and serialize the on-disk SKILL.md format."""
from __future__ import annotations

import json
import re
from functools import partial

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
MAX_NAME = 64
MAX_DESC = 300
MAX_CONTENT = 100_000
_FM_START = re.compile(r"\A---[ \t]*\r?\n")
_FM_END = re.compile(r"\n---[ \t]*\r?\n")


class SkillError(Exception):
    pass


def normalize_newlines(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _fallback_fields(raw: str) -> dict:
    fields = {}
    for line in raw.splitlines():
        if ":" in line and not line.startswith((" ", "\t", "-")):
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip().strip("'\"")
    return fields


def _load_fields(raw: str) -> dict:
    try:
        import yaml  # type: ignore
    except ModuleNotFoundError as exc:
        if exc.name != "yaml":
            raise
        return _fallback_fields(raw)

    try:
        fields = yaml.safe_load(raw)
    except (yaml.YAMLError, ValueError):
        return {}
    return fields if isinstance(fields, dict) else {}


def parse_frontmatter(content: str) -> tuple[dict, str]:
    content = (content or "").lstrip("\ufeff")
    opening = _FM_START.match(content)
    if not opening:
        return {}, content
    closing = _FM_END.search(content, opening.end() - 1)
    if not closing:
        return {}, content
    return _load_fields(content[opening.end():closing.start() + 1]), content[closing.end():]


def validate_name(name: str) -> None:
    if not name:
        raise SkillError("技能名不能为空")
    if len(name) > MAX_NAME or not NAME_RE.match(name):
        raise SkillError(f"技能名「{name}」不合法：只能用小写字母、数字、- _ .，以字母或数字开头，最长 {MAX_NAME}")


def _validate_fields(fields: dict) -> None:
    if not fields:
        raise SkillError("YAML 头没有闭合或无法解析")
    for key in ("name", "description"):
        if not str(fields.get(key) or "").strip():
            raise SkillError(f"YAML 头必须包含 {key}")
    if len(str(fields["description"])) > MAX_DESC:
        raise SkillError(f"description 最长 {MAX_DESC} 字（一句话：什么时候用 + 做什么），细节写进正文")


def validate_content(content: str) -> dict:
    if not (content or "").strip():
        raise SkillError("SKILL.md 内容为空")
    if len(content) > MAX_CONTENT:
        raise SkillError(f"SKILL.md 超过 {MAX_CONTENT} 字符，请把细节拆到 references/")
    if not _FM_START.match(content.lstrip("\ufeff")):
        raise SkillError("SKILL.md 必须以 YAML 头（---）开始，至少包含 name 和 description")
    fields, body = parse_frontmatter(content)
    _validate_fields(fields)
    if not body.strip():
        raise SkillError("YAML 头之后必须有正文（步骤、注意事项……）")
    return fields


def make_skill_md(name: str, description: str, body: str, tags=None, extra: dict | None = None) -> str:
    encode = partial(json.dumps, ensure_ascii=False)
    lines = ["---", f"name: {name}", f"description: {encode(description)}"]
    if tags:
        lines.append("tags: [" + ", ".join(map(encode, tags)) + "]")
    lines.extend(f"{key}: {encode(value)}" for key, value in (extra or {}).items())
    lines += ["---", "", body.strip(), ""]
    return "\n".join(lines)
