"""Bounded retries for callers that perform read-only HTTP operations."""
from __future__ import annotations

import asyncio
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

import httpx
import requests

_MAX_ATTEMPTS = 3
_MAX_WAIT = 2.0
_STATUS_ERRORS = (httpx.HTTPStatusError, requests.exceptions.HTTPError)
_NETWORK_ERRORS = (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError,
                   requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                   requests.exceptions.ChunkedEncodingError)


def _delay(attempt, response=None):
    if attempt + 1 == _MAX_ATTEMPTS:
        return None
    delay = 0.2 * 2 ** attempt
    if response is None:
        return delay
    status = response.status_code
    if status != 429 and not 500 <= status < 600:
        return None
    header = response.headers.get("Retry-After", "").strip()
    if header:
        try:
            if header.isdecimal():
                requested = int(header)
            else:
                when = parsedate_to_datetime(header)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                requested = when.timestamp() - time.time()
            # Do not retry earlier than requested, or keep a request waiting indefinitely.
            delay = max(delay, requested)
        except (ValueError, TypeError, OverflowError):
            pass
    return delay if delay <= _MAX_WAIT else None


def _delay_for_error(attempt, exc):
    if isinstance(exc, _STATUS_ERRORS):
        return None if exc.response is None else _delay(attempt, exc.response)
    if isinstance(exc, requests.exceptions.SSLError):
        return None
    return _delay(attempt)


def read_with_retry(send):
    """Retry a safe read or buffered download; never pass mutation/LLM calls here."""
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = send()
        except _STATUS_ERRORS + _NETWORK_ERRORS as exc:
            delay = _delay_for_error(attempt, exc)
            if delay is None:
                raise
        else:
            if not hasattr(response, "status_code"):
                return response
            delay = _delay(attempt, response)
            if delay is None:
                return response
            response.close()
        time.sleep(delay)


async def async_read_with_retry(send):
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = await send()
        except _STATUS_ERRORS + _NETWORK_ERRORS as exc:
            delay = _delay_for_error(attempt, exc)
            if delay is None:
                raise
        else:
            delay = _delay(attempt, response)
            if delay is None:
                return response
            await response.aclose()
        await asyncio.sleep(delay)
