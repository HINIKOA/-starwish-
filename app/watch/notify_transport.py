"""Deliver hook data directly to a loopback listener, without redirects."""
from __future__ import annotations

import http.client
import json

_LIMIT = 64 * 1024
_DEFAULT_PORT = 7860


def _port(value) -> int | None:
    try:
        port = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return port if 0 < port < 65536 else None


def ports() -> list[int]:
    from .. import config

    try:
        active = _port(config.load_state().get("run_port"))
    except (OSError, TypeError, ValueError, AttributeError):
        active = None
    try:
        configured = _port((config.load_raw_config().get("server") or {}).get("port"))
    except (OSError, TypeError, ValueError, AttributeError):
        configured = None
    return list(dict.fromkeys(port for port in (active, configured or _DEFAULT_PORT) if port is not None))


def post(port: int, body: bytes, timeout: float) -> str | None:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("POST", "/api/watch/notify", body, {"Content-Type": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200:
                return None
            data = response.read(_LIMIT + 1)
        if len(data) <= _LIMIT:
            return _receipt(json.loads(data))
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    return None


def _receipt(value) -> str | None:
    if not isinstance(value, dict):
        return None
    queued = value.get("queued")
    if value.get("ok") is True and isinstance(queued, str) and queued.strip():
        return "sent"
    if value.get("ok") is False and isinstance(value.get("reason"), str):
        return "rejected"
    return None
