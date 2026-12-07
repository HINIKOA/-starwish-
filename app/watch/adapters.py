"""各客户端：对话记录在哪、长什么样，统一解析成 Turn。

所有解析都容错：认不出的行直接跳过，不会因为客户端升级改了格式就崩。
位置（Windows 上 ~ 即 %USERPROFILE%），都可在设置里覆盖：
  Claude Code  ~/.claude/projects/<slug>/<session>.jsonl          （CLAUDE_CONFIG_DIR）
  Qoder        ~/.qoder/projects、~/.qoder-cn/projects               （QODER_CONFIG_DIR，Claude 同款格式）
  WorkBuddy    ~/.workbuddy/projects、~/.workbuddy-ai/projects       （WORKBUDDY_CONFIG_DIR，OpenAI Responses 风格的平铺记录）
  CodeBuddy    ~/.codebuddy/projects                                （CODEBUDDY_CONFIG_DIR，同 WorkBuddy）
  Codex        ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl          （CODEX_HOME）
  OpenCode     ~/.local/share/opencode/opencode.db                   （XDG_DATA_HOME；见 opencode.py）
  dsh          无默认位置，设置里填会话根目录（实验性）
"""
from __future__ import annotations

import os
import re
import time
from operator import itemgetter
from pathlib import Path

from .codex_review_reader import CodexReviewReader as CodexReviewReader
from .codex_transcript import codex_rollout_session as codex_rollout_session, parse_codex
from .dsh_transcript import parse_dsh
from .message_transcript import parse_claude, parse_workbuddy
from .source_discovery import SourceFile, discover_files
from .turns import Turn

CLIENTS: dict[str, dict] = {
    "claude": {"title": "Claude Code", "kind": "claude", "env": "CLAUDE_CONFIG_DIR", "homes": [".claude"], "sub": "projects",
               "hook": "settings", "verified": "钩子输入已核对官方文档；JSONL 行结构按通行格式"},
    "qoder": {"title": "Qoder", "kind": "claude", "env": "QODER_CONFIG_DIR", "homes": [".qoder", ".qoder-cn"], "sub": "projects",
              "hook": "settings", "verified": "未核实（按 Claude 同款格式处理）"},
    "workbuddy": {"title": "WorkBuddy", "kind": "workbuddy", "env": "WORKBUDDY_CONFIG_DIR", "homes": [".workbuddy", ".workbuddy-ai"],
                  "sub": "projects", "hook": "settings", "verified": "记录类型来自第三方实测；内容细节容错解析"},
    "codebuddy": {"title": "CodeBuddy", "kind": "workbuddy", "env": "CODEBUDDY_CONFIG_DIR", "homes": [".codebuddy"], "sub": "projects",
                  "hook": "settings", "verified": "钩子格式已核对官方文档；记录同 WorkBuddy"},
    "codex": {"title": "Codex", "kind": "codex", "env": "CODEX_HOME", "homes": [".codex"], "sub": "sessions",
              "hook": "codex", "verified": "rollout 格式与 notify 已核对官方文档 / 源码"},
    "opencode": {"title": "OpenCode", "kind": "opencode", "env": "", "homes": [], "sub": "",
                 "hook": "opencode", "verified": "1.x 表结构已核对源码；2.x 与插件加载未核实"},
    "dsh": {"title": "DeepSeek Harness", "kind": "dsh", "env": "", "homes": [], "sub": "", "hook": "dsh",
            "experimental": True, "verified": "实验性：事件名未核实；默认 zstd 压缩需装 zstandard"},
}


def home() -> Path:
    """用户主目录（测试可用 STARWISH_HOME 覆盖）。Windows 上就是 %USERPROFILE%。"""
    h = os.environ.get("STARWISH_HOME")
    return Path(h) if h else Path.home()


def config_dirs(client: str) -> list[Path]:
    """客户端自己的配置目录（钩子写在这里）。"""
    c = CLIENTS[client]
    env = os.environ.get(c["env"]) if c.get("env") else None
    if env:
        return [Path(env).expanduser()]
    return [home() / h for h in c.get("homes", [])]


def roots(client: str, ccfg: dict | None = None) -> list[Path]:
    """对话记录的根目录（或 OpenCode 的数据库文件）。设置里的路径覆盖优先，多个用 ; 分隔。"""
    ccfg = ccfg or {}
    over = str(ccfg.get("path") or "").strip()
    if over:
        return [Path(os.path.expandvars(p.strip())).expanduser() for p in re.split(r"[;\n]", over) if p.strip()]
    c = CLIENTS[client]
    if c["kind"] == "opencode":
        base = os.environ.get("XDG_DATA_HOME")
        b = Path(base) if base else home() / ".local" / "share"
        return [b / "opencode" / "opencode.db"]
    if c["kind"] == "dsh":
        return []
    return [d / c["sub"] for d in config_dirs(client)]


def discover(client: str, ccfg: dict | None = None, hot_days: float = 3) -> list[SourceFile]:
    """列出对话文件 (路径, mtime, 大小)。只列目录，不读内容。"""
    return list(discover_files(CLIENTS[client]["kind"], roots(client, ccfg), hot_days))

PARSERS = {"claude": parse_claude, "workbuddy": parse_workbuddy, "codex": parse_codex, "dsh": parse_dsh}


def parse(client: str, data: bytes, base: int, meta: dict, path: Path) -> tuple[list[Turn], int]:
    return PARSERS[CLIENTS[client]["kind"]](client, data, base, meta, Path(path))


def find_session_file(client: str, ccfg: dict, session_id: str, hot_days: float = 3, *, allows=None) -> Path | None:
    """钩子只给了 session_id（如 Codex 的 thread-id）时，按文件名找。"""
    if not session_id:
        return None
    admitted = allows or (lambda _: True)
    candidates = (entry for entry in discover(client, ccfg, hot_days)
                  if session_id in entry[0].name and admitted(entry[0]))
    best = max(candidates, key=itemgetter(1), default=None)
    return best[0] if best else None


def now_ms() -> int:
    return int(time.time() * 1000)
