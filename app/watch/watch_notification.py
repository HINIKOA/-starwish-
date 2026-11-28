"""Route Stop notifications to admitted files, databases, or fallback turns."""
from __future__ import annotations

import time

from . import opencode_watch
from .adapters import CLIENTS
from .transcript_notice import TranscriptNotice
from .watch_policy import WatchPolicy


class WatchNotification:
    def __init__(self, state, enqueue, track_file, enqueue_turn):
        self.state = state
        self.enqueue = enqueue
        self.track_file = track_file
        self.enqueue_turn = enqueue_turn

    def dispatch(self, client: str, payload: dict | None, delay: float, policy: WatchPolicy) -> dict:
        if client not in CLIENTS:
            return {"ok": False, "reason": f"不认识的客户端：{client}"}
        if not policy.allows(client):
            return {"ok": False, "reason": "这个客户端的对话监控没有打开"}
        scope = policy.source(client)
        if scope.database:
            return self._database(client, scope, delay)
        if payload is not None and not isinstance(payload, dict):
            return {"ok": False, "reason": "通知内容不是 JSON 对象"}
        return self._transcript(client, TranscriptNotice.from_payload(payload or {}), delay, policy, scope)

    def _database(self, client, scope, delay: float) -> dict:
        keys = tuple(opencode_watch.tracked_keys(self.state, client, scope))
        if not keys:
            return {"ok": False, "reason": "没有可处理的 OpenCode 数据库，等待轮询发现"}
        for key in keys:
            self.enqueue("db", key, force=True, delay=delay)
        return {"ok": True, "queued": "db"}

    def _transcript(self, client: str, notice: TranscriptNotice, delay: float, policy: WatchPolicy, scope) -> dict:
        only = policy.only_session
        if only is not None and notice.session_id and notice.session_id != only:
            return {"ok": False, "reason": "会话不在本次验收范围"}
        path = notice.find_file(client, policy.client_config(client), policy.hot_days, scope)
        if path is not None:
            key = str(path)
            self.track_file(client, key, time.time())
            self.enqueue("file", key, force=True, hint=notice.hint if only is None else "", delay=delay)
            return {"ok": True, "queued": key}
        if only is not None:
            return {"ok": False, "reason": "本次验收只使用指定会话的日志"}
        turn = notice.fallback_turn(client)
        if turn is None:
            return {"ok": False, "reason": "没找到这次对话的记录文件，轮询稍后会捕获"}
        self.enqueue_turn(("turn", turn, True, ""))
        return {"ok": True, "queued": "payload"}
