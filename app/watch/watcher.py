"""监控线程：只 stat（mtime / 大小）轮询，几秒一次；单个工作线程排队处理；偏移量落盘。

- 第一次启用某客户端：已有的对话文件从末尾开始（不回灌历史，省钱）；之后新出现的文件从头读。
- 关着软件时聊的：下次启动从保存的偏移量接着读，不丢。
- 一轮的结束：出现下一条用户消息 / Codex task_complete / 收到 notify / 文件静止超过 idle_sec。
- 没配整理模型：不推进偏移量，配好后自动补上。单轮连续失败 3 次跳过。
关窗即停：线程都是守护线程，服务停止时 stop()。
"""
from __future__ import annotations

import os
import queue
import threading
import time

from .. import config, jobs, maintenance
from ..db import log_event
from ..evolve import codex_review
from . import codex_capture, notify_inbox, opencode_watch
from .source_scope import SourceScope
from .state import State, inbox_path
from .transcript_capture import TranscriptCapture
from .transcript_scan import TranscriptScan
from .turn_batch import TurnBatch
from .turns import Turn
from .watch_notification import WatchNotification
from .watch_policy import WatchPolicy
from .watch_threads import WatchThreads
from .work_queue import WatchWorkQueue

class Watcher:
    def __init__(self):
        self.state = State()
        self.codex_only_session = os.environ.get("STARWISH_WATCH_CODEX_ONLY_SESSION")
        self._work = WatchWorkQueue()
        self.q = self._work.ready
        self.lock = threading.RLock()    # 同一时刻只处理一个文件
        self._transcripts = TranscriptScan(self.state, self.enqueue)
        self._notifications = WatchNotification(self.state, self.enqueue, self._transcripts.track_notice, self.q.put)
        self.last_rescan = self._transcripts.last_rescan
        self.next_compact_check = 0.0
        self.next_review_check = 0.0
        self._capture = TranscriptCapture(self.state, self.enqueue)
        self._review_queue = self._capture.reviews
        self.status = {"running": False, "last_run": None, "last_error": "", "turns": 0, "skipped": 0,
                       "waiting": "", "clients": {}, "started_at": None}
        self._threads = WatchThreads(poll=self.poll_once, interval=self._poll_interval,
                                     ready=self.q, handle=self.handle, status=self.status)

    # ---------------- 配置 ----------------
    @staticmethod
    def wcfg(cfg: dict | None = None) -> dict:
        return (cfg or config.load_config()).get("watch") or {}

    def enabled_clients(self, cfg: dict | None = None) -> list[str]:
        return self._policy(cfg).enabled_clients()

    def _policy(self, cfg: dict | None = None) -> WatchPolicy:
        return WatchPolicy(self.wcfg(cfg), self.codex_only_session)

    def _cst(self, c: str) -> dict:
        return self.status["clients"].setdefault(c, {"files": 0, "turns": 0, "last_turn": None, "last_error": ""})

    # ---------------- 线程 ----------------
    def start(self) -> None:
        self._threads.start(self.replay_inbox)

    def stop(self) -> bool:
        return self._threads.stop(self.state.save)

    def _poll_interval(self) -> float:
        return max(1.0, float(self.wcfg().get("poll_sec") or 3))

    def enqueue(self, kind: str, key: str, force: bool = False, hint: str = "", delay: float = 0) -> None:
        self._work.enqueue(kind, key, force, hint, delay)

    def drain(self) -> int:
        """同步处理队列里的全部（测试 / 立即归纳用）。"""
        n = 0
        self._work.release(force_all=True)
        while True:
            try:
                item = self.q.get_nowait()
            except queue.Empty:
                return n
            n += self.handle(item) or 0

    def handle(self, item) -> int:
        self._work.started(item)
        kind, key, force, hint = item
        if kind == "file":
            return self.process_file(key, force, hint)
        if kind == "codex_review":
            self._process_codex_review(key)
            return 0
        if kind == "db":
            return self.process_db(key, force)
        if kind == "compact":
            return self._process_compact()
        if kind == "turn":
            return self._process_notice_turn(key)
        return 0

    def _process_notice_turn(self, turn: Turn) -> int:
        with self.lock:
            policy = self._policy()
            if policy.only_session is not None or not policy.allows(turn.client):
                return 0
            return self._process_turns([turn], None)

    def _process_compact(self) -> int:
        cfg = config.load_config()
        if not (codex_capture.enabled() and self.wcfg(cfg).get("enabled", True) and self._llm_ok(cfg)):
            return 0
        with self.lock:
            return codex_capture.drain(cfg, only_session=self.codex_only_session)

    # ---------------- 轮询 ----------------
    def poll_once(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        policy = self._policy()
        try:
            self.replay_inbox()
        except OSError as exc:
            self.status["last_error"] = f"收件箱：{exc}"[:300]
        self._work.release()
        self._poll_sources(policy, now)
        self._schedule_codex_maintenance(policy, now)

    def _poll_sources(self, policy: WatchPolicy, now: float) -> None:
        hot = policy.hot_days * 86400
        idle = policy.idle
        for client in policy.enabled_clients():
            try:
                scope = self._refresh_source(policy, client, now)
                if not scope.database:
                    self._transcripts.poll(client, now, hot, idle, scope)
            except OSError as exc:
                self._cst(client)["last_error"] = str(exc)[:300]
                self.status["last_error"] = f"{client} 轮询：{exc}"[:300]

    def _schedule_codex_maintenance(self, policy: WatchPolicy, now: float) -> None:
        if codex_capture.enabled() and policy.enabled and now >= self.next_compact_check:
            self.next_compact_check = now + 60
            self.enqueue("compact", "codex")
        if policy.allows("codex") and now >= self.next_review_check:
            self.next_review_check = now + 30
            codex_review.spawn(only_session=self.codex_only_session)

    def _refresh_source(self, policy: WatchPolicy, client: str, now: float,
                        *, immediate: bool = False) -> SourceScope:
        w = policy.watch
        interval = float(w.get("rescan_sec") or 60)
        ccfg = policy.client_config(client)
        scope = policy.source(client)
        if scope.database:
            opencode_watch.poll(self.state, client, ccfg, w, now, self.enqueue)
        elif immediate or client not in self.state.clients or now - self.last_rescan.get(client, 0) >= interval:
            _, total = self._transcripts.scan(client, ccfg, w, now, scope)
            self._cst(client)["files"] = total
        return scope

    # ---------------- 处理 ----------------
    def _llm_ok(self, cfg) -> bool:
        ok = maintenance.llm_ready(cfg)
        self.status["waiting"] = "" if ok else "还没有配置整理模型（设置 → 默认模型），对话先记着偏移，配好后自动补上"
        return ok

    def process_file(self, key: str, force: bool = False, hint: str = "") -> int:
        with self.lock:
            cfg = config.load_config()
            return self._capture.capture(key, self._policy(cfg), force=force, hint=hint,
                                         ready=lambda: self._llm_ok(cfg), process_turns=self._process_turns)

    def _process_codex_review(self, key: str) -> None:
        with self.lock:
            cfg = config.load_config()
            self._capture.review(key, cfg, self._policy(cfg))

    def _process_turns(self, turns: list[Turn], fs: dict | None, force: bool = False, end_safe: int | None = None,
                       on_done=None, on_finish=None) -> int:
        cfg = config.load_config()
        batch = TurnBatch(cfg, self.wcfg(cfg), status=self.status, client_stats=self._cst, save=self.state.save)
        return batch.run(turns, fs, force=force, end_safe=end_safe, on_done=on_done, on_finish=on_finish)

    def process_db(self, key: str, force: bool = False) -> int:
        with self.lock:
            cursor = self.state.dbs.get(key)
            if not cursor:
                return 0
            cfg = config.load_config()
            policy = self._policy(cfg)
            if not policy.allows("opencode") or not policy.source("opencode").allows(key):
                return 0
            if not self._llm_ok(cfg):
                opencode_watch.defer(cursor)
                return 0
            try:
                return opencode_watch.process(
                    key, cursor, policy.idle, force,
                    process_turns=self._process_turns, save=self.state.save,
                )
            except opencode_watch.ReadFailed as exc:
                self.status["last_error"] = f"OpenCode 数据库：{exc}"[:300]
                self._cst(cursor.get("c", "opencode"))["last_error"] = str(exc)[:300]
                return 0

    # ---------------- 触发 ----------------
    def notify(self, client: str, payload: dict | None = None, delay: float = 1.5) -> dict:
        """客户端的 Stop 钩子 / notify：本轮结束了，尽快处理。"""
        return self._notifications.dispatch(client, payload, delay, self._policy())

    def replay_inbox(self) -> int:
        """Dispatch offline hook notices without dropping another writer's batch."""
        if self.codex_only_session is not None:
            return 0
        n = notify_inbox.replay(inbox_path(), self.notify)
        if n:
            log_event("watch_inbox", count=n)
        return n

    def process_now(self) -> dict:
        """设置里的「立即归纳」：重新扫描，静止 5 秒以上的最后一轮也算完成，全部处理掉。"""
        cfg = config.load_config()
        policy = self._policy(cfg)
        now = time.time()
        if not self._llm_ok(cfg):
            return {"ok": False, "turns": 0, "reason": self.status["waiting"]}
        self.replay_inbox()
        n = 0
        with jobs.run("watch", "立即归纳全部客户端") as j:
            for c in policy.enabled_clients():
                scope = self._refresh_source(policy, c, now, immediate=True)
                if scope.database:
                    n += sum(self.process_db(key, force=True) for key in opencode_watch.tracked_keys(self.state, c, scope))
                    continue
                for key, mtime in self._transcripts.pending(c, scope):
                    n += self.process_file(key, force=now - mtime >= 5)
            n += self.drain()
            j["detail"] = f"处理了 {n} 轮对话"
        return {"ok": True, "turns": n}

    def public(self) -> dict:
        s = dict(self.status)
        s["queue"] = self._work.size()
        return s


_W: Watcher | None = None
_wl = threading.Lock()


def get() -> Watcher:
    global _W
    with _wl:
        if _W is None:
            _W = Watcher()
        return _W


def reset() -> None:
    """换了灵魂包目录（测试）时重新读取偏移量。"""
    global _W
    with _wl:
        if _W is not None and not _W.stop():
            raise RuntimeError("Watcher threads have not stopped")
        _W = None
