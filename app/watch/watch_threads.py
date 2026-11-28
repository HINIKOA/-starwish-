"""Own the polling and worker threads for a single watcher."""
from __future__ import annotations

import logging
import queue
import threading
import time

log = logging.getLogger("starwish.watch")
JOIN_TIMEOUT = 3


class WatchThreads:
    def __init__(self, *, poll, interval, ready, handle, status):
        self.poll = poll
        self.interval = interval
        self.ready = ready
        self.handle = handle
        self.status = status
        self._lock = threading.Lock()
        self._quit = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self, prepare) -> None:
        with self._lock:
            if any(thread.is_alive() for thread in self._threads):
                return
            prepare()
            stop = self._quit = threading.Event()
            self._threads = []
            self.status.update(running=True, started_at=time.time())
            try:
                for role, loop in (("poll", self._poll), ("work", self._work)):
                    thread = threading.Thread(target=loop, args=(stop,), name=f"starwish-watch-{role}", daemon=True)
                    thread.start()
                    self._threads.append(thread)
            except Exception:
                stop.set()
                self.status["running"] = False
                raise

    def stop(self, save) -> bool:
        with self._lock:
            self._quit.set()
            self.status["running"] = False
            for thread in self._threads:
                thread.join(timeout=JOIN_TIMEOUT)
            self._threads = [thread for thread in self._threads if thread.is_alive()]
            if self._threads:
                log.warning("watch stop timed out; restart deferred until workers exit")
                return False
            try:
                save()
            except Exception as exc:
                log.warning("watch save on stop: %s", exc)
            return True

    def _poll(self, stop: threading.Event) -> None:
        while not stop.is_set():
            interval = 3.0
            try:
                self.poll()
                interval = self.interval()
            except Exception as exc:
                self.status["last_error"] = f"轮询：{exc}"
                log.warning("watch poll: %s", exc)
            stop.wait(interval)

    def _work(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                item = self.ready.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self.handle(item)
            except Exception as exc:
                self.status["last_error"] = str(exc)[:300]
                log.warning("watch work: %s", exc)
