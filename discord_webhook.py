"""Bounded stdlib Discord webhook delivery with ambiguity protection."""

from __future__ import annotations

import json
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable


class DeliveryState(str, Enum):
    SENT = "sent"
    MISS = "miss"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class DeliveryResult:
    state: DeliveryState
    note: str
    message_id: str | None = None


def classify_http_status(status: int) -> str:
    """Classify response codes without coupling tests to live Discord."""
    if 200 <= status < 300:
        return "success"
    if status == 429:
        return "rate-limit"
    if status in {500, 502, 503, 504}:
        return "transient"
    if 400 <= status < 500:
        return "permanent"
    return "transient"


def _wait_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    query["wait"] = "true"
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def _message_id(payload: bytes) -> str | None:
    if not payload:
        return None
    try:
        value = json.loads(payload.decode("utf-8", errors="strict"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    if isinstance(value, dict) and value.get("id") is not None:
        return str(value["id"])
    return None


def _retry_after(error: urllib.error.HTTPError) -> float | None:
    try:
        payload = json.loads(error.read().decode("utf-8", errors="strict"))
        delay = float(payload["retry_after"])
    except (KeyError, TypeError, ValueError, UnicodeError, json.JSONDecodeError):
        return None
    return max(0.0, delay)


def _is_timeout(error: BaseException) -> bool:
    if isinstance(error, (socket.timeout, TimeoutError)):
        return True
    return isinstance(error, urllib.error.URLError) and isinstance(
        error.reason, (socket.timeout, TimeoutError)
    )


def post_webhook(
    url: str,
    content: str,
    deadline: datetime,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    jitter_fn: Callable[[], float] = lambda: random.uniform(0.05, 0.20),
    timeout: float = 10.0,
) -> DeliveryResult:
    """POST once logically; retry only responses known not to be accepted."""
    if now_fn is None:
        now_fn = lambda: datetime.now().astimezone()
    body = json.dumps({"content": content}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _wait_url(url),
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    retry_delays = iter((1.0, 3.0))
    rate_retries = 0

    while True:
        if now_fn() > deadline:
            return DeliveryResult(DeliveryState.MISS, "freshness-expired")
        try:
            with opener(request, timeout=timeout) as response:
                status = int(response.getcode())
                payload = response.read()
            classification = classify_http_status(status)
            if classification == "success":
                return DeliveryResult(
                    DeliveryState.SENT, "discord-accepted", _message_id(payload)
                )
            # Some injected transports return a response instead of raising HTTPError.
            error = urllib.error.HTTPError(
                request.full_url, status, "HTTP error", None, None
            )
        except urllib.error.HTTPError as caught:
            error = caught
            classification = classify_http_status(error.code)
        except (urllib.error.URLError, socket.timeout, TimeoutError) as error:
            if _is_timeout(error):
                return DeliveryResult(
                    DeliveryState.AMBIGUOUS, "timeout-after-post-no-resend"
                )
            classification = "transient"

        if classification == "permanent":
            return DeliveryResult(DeliveryState.MISS, "permanent-http-error")

        if classification == "rate-limit":
            delay = _retry_after(error)
            rate_retries += 1
            if delay is None or rate_retries > 3:
                return DeliveryResult(DeliveryState.MISS, "rate-limit-unusable")
            delay += jitter_fn()
        else:
            try:
                delay = next(retry_delays)
            except StopIteration:
                return DeliveryResult(DeliveryState.MISS, "transient-retries-exhausted")

        if now_fn() + timedelta(seconds=delay) > deadline:
            return DeliveryResult(DeliveryState.MISS, "retry-exceeds-freshness")
        sleep_fn(delay)