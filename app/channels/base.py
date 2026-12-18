"""Common shapes for channel publishers."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

import httpx

# Outcomes the dispatcher understands.
SUCCESS = "success"
RETRYABLE = "retryable"        # safe to try again later (request never landed, or provider dedupes)
RATE_LIMITED = "rate_limited"  # wait retry_after, then try again
AUTH = "auth"                  # token invalid/revoked: reconnect needed
PERMISSION = "permission"      # bot lacks rights in the destination
CONFIG = "config"              # destination missing / not configured
PERMANENT = "permanent"        # provider rejected this content; retrying won't help
AMBIGUOUS = "ambiguous"        # may or may not have posted: never blind-retry


@dataclass
class PublishResult:
    outcome: str
    message_id: str | None = None
    url: str | None = None
    http_status: int | None = None
    detail: str = ""
    retry_after: float | None = None
    extra: dict = field(default_factory=dict)


@dataclass
class ConnectionCheck:
    ok: bool
    status: str      # ok | auth_failed | permission_failed | not_configured | error
    detail: str


# Tests swap this for httpx.MockTransport.
_transport: httpx.BaseTransport | None = None


def set_transport(t: httpx.BaseTransport | None) -> None:
    global _transport
    _transport = t


def client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0), transport=_transport)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def classify_network_error(exc: Exception) -> PublishResult:
    """Connect errors mean the request never reached the provider: safe to retry.
    Anything after the request was written (read timeout, dropped connection)
    is ambiguous: the provider may have accepted the post."""
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return PublishResult(RETRYABLE, detail=f"Could not connect: {type(exc).__name__}")
    return PublishResult(AMBIGUOUS, detail=f"No response after sending: {type(exc).__name__}")
