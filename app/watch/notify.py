"""`星愿记忆.exe --notify <客户端>`：各客户端「本轮结束」钩子调用的小命令。

- 钩子 JSON：Claude Code / Qoder / WorkBuddy / CodeBuddy / dsh 从标准输入给；Codex 和 OpenCode 插件放在最后一个参数里。
- POST 到正在运行的星愿（端口取 state.json 的 run_port，再试配置里的端口）。
- 星愿没开：追加到 soul/watch/inbox.jsonl，下次启动补上（轮询本来也会补读，这里只是更快）。
- 无论如何 0 退出、几秒内结束，绝不阻塞客户端。
只用标准库，不加载服务端依赖。
"""
from __future__ import annotations

import json
import logging
import sys
import threading

from . import notify_transport

MAX_FIELD = 20000
_MAX_STDIN = 1024 * 1024
_DROP = {"background_tasks", "session_crons", "tool_input", "tool_response"}
log = logging.getLogger("starwish.watch.notify")


def _json_object(raw: bytes | str) -> dict:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_stdin(timeout: float = 2.0) -> dict:
    s = sys.stdin
    if s is None:
        return {}
    try:
        if s.isatty():
            return {}
    except (OSError, ValueError):
        return {}
    box: list[bytes | str] = []

    def rd():
        try:
            box.append(getattr(s, "buffer", s).read(_MAX_STDIN + 1))
        except (OSError, ValueError):
            box.append(b"")
    t = threading.Thread(target=rd, daemon=True)
    t.start()
    t.join(timeout)
    raw = box[0] if box else b""
    return _json_object(raw) if len(raw) <= _MAX_STDIN else {}


def _trim(d: dict) -> dict:
    return {key: value[-MAX_FIELD:] if isinstance(value, str) else value
            for key, value in d.items() if key not in _DROP}


def send(client: str, payload: dict, timeout: float = 2.0) -> str:
    body = json.dumps({"client": client, "payload": payload}, ensure_ascii=False).encode("utf-8")
    for port in notify_transport.ports():
        receipt = notify_transport.post(port, body, timeout)
        if receipt is not None:
            return receipt
    from .. import config
    from .notify_inbox import append

    append(config.soul_path("watch") / "inbox.jsonl", client, payload)
    return "inbox"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--notify" not in argv:
        return 0
    try:
        i = argv.index("--notify")
        rest = argv[i + 1:]
        client = rest[0] if rest and not rest[0].lstrip().startswith("{") else "claude"
        raw = next((a for a in reversed(rest) if a.lstrip().startswith("{")), None)
        send(client, _trim(_read_stdin() if raw is None else _json_object(raw)))
    except Exception as exc:
        # The client hook must exit successfully even if capture failed. Never print its payload.
        log.warning("Hook notification could not be delivered: %s", type(exc).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
