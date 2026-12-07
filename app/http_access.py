"""Common browser-origin and owner authorization policy for the HTTP API."""
from __future__ import annotations

import hmac
import re
from urllib.parse import urlsplit

from . import config

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_AUTHORITY = re.compile(r"[a-zA-Z0-9.:\[\]-]+")


def _authority(value: str, scheme: str) -> tuple[str, int] | None:
    if scheme not in ("http", "https") or not _AUTHORITY.fullmatch(value):
        return None
    try:
        parsed = urlsplit(f"{scheme}://{value}")
        if not parsed.hostname or parsed.port == 0:
            return None
        return parsed.hostname, parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None


def validated_host(request) -> str | None:
    scheme = request.scope.get("scheme", "")
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return None
    target = _authority(hosts[0], scheme)
    if not target or request.headers.get("sec-fetch-site", "").lower() not in ("", "none", "same-origin"):
        return None
    origins = request.headers.getlist("origin")
    if len(origins) > 1:
        return None
    if origins:
        try:
            origin = urlsplit(origins[0])
            if (origin.scheme != scheme or origin.path or origin.query or origin.fragment
                    or origins[0] != f"{origin.scheme}://{origin.netloc}"
                    or _authority(origin.netloc, origin.scheme) != target):
                return None
        except ValueError:
            return None
    return target[0]


def is_local(request, host: str | None = None) -> bool:
    if host is None:
        host = validated_host(request)
    if request.client and request.client.host in LOOPBACK and host in LOOPBACK:
        return True
    # Starlette's in-process client has a virtual server and no listening socket.
    server = request.scope.get("server")
    return bool(request.client and request.client.host == "testclient" and server
                and server[0] in ("testserver", "test", *LOOPBACK) and host == server[0])


def token_matches(presented: str, expected: str) -> bool:
    if not isinstance(presented, str) or not isinstance(expected, str) or not presented or not expected:
        return False
    try:
        return hmac.compare_digest(presented.encode("utf8"), expected.encode("utf8"))
    except UnicodeEncodeError:
        return False


def owner_credential(request, cfg: dict, *, allow_bearer: bool = True) -> bool:
    expected = (cfg.get("core") or {}).get("owner_token") or ""
    got = request.headers.get("x-starwish-owner", "")
    auth = request.headers.get("authorization", "")
    if not got and allow_bearer and auth.lower().startswith("bearer "):
        got = auth[7:].strip()
    return token_matches(got, expected)


def is_owner(request, cfg: dict) -> bool:
    if (cfg.get("core") or {}).get("owner_token"):
        return owner_credential(request, cfg)
    if cfg.get("secrets_encrypted") and (config.load_raw_config().get("core") or {}).get("owner_token"):
        return False
    return is_local(request)


_MEDIATED = {
    "/api/recall", "/api/proposals", "/api/core/update", "/api/core/command",
    "/api/skills/manage", "/api/watch/notify", "/api/ping",
}


def owner_required(method: str, path: str) -> bool:
    normalized = path.rstrip("/")
    if method in ("GET", "HEAD", "OPTIONS"):
        return normalized == "/api/sync/remote"
    if method == "POST" and normalized.startswith("/api/providers/"):
        _, _, action = normalized.removeprefix("/api/providers/").partition("/")
        if action == "reveal-key":
            # The local-only route reports locked secrets before verifying the encrypted token.
            return False
    return normalized not in _MEDIATED and normalized != "/api/secrets/unlock"
