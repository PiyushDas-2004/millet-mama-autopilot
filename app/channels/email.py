"""Newsletter via Resend (https://resend.com/docs).

Batch send with an Idempotency-Key header: Resend keeps the key for 24 hours
and answers a repeat with the original response instead of sending again. So
unlike Telegram, a timeout here is safe to retry with the same key.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time

import httpx

from app import config
from app.channels.base import (
    AUTH, CONFIG, PERMANENT, RATE_LIMITED, RETRYABLE, SUCCESS, ConnectionCheck,
    PublishResult, client,
)

API = "https://api.resend.com"
BATCH_SIZE = 100


def configured() -> bool:
    s = config.settings
    return bool(s.resend_api_key and s.email_from)


def _headers(idempotency_key: str | None = None) -> dict:
    h = {"Authorization": f"Bearer {config.settings.resend_api_key}",
         "User-Agent": "millet-mama-autopilot/1.0", "Content-Type": "application/json"}
    if idempotency_key:
        h["Idempotency-Key"] = idempotency_key
    return h


def _classify(r: httpx.Response) -> PublishResult:
    try:
        body = r.json()
    except ValueError:
        body = {}
    name = str(body.get("name", ""))
    msg = str(body.get("message", "")) or f"HTTP {r.status_code}"
    detail = f"{msg} ({name})" if name else msg
    s = r.status_code
    if s == 429:
        wait = float(r.headers.get("retry-after") or (3600 if "quota" in name else 60))
        return PublishResult(RATE_LIMITED, http_status=s, detail=detail, retry_after=wait)
    if s == 401:
        return PublishResult(AUTH, http_status=s, detail=detail)
    if s == 403:
        low = msg.lower()
        if "not verified" in low or "testing emails" in low:
            return PublishResult(CONFIG, http_status=s, detail=detail)
        return PublishResult(AUTH, http_status=s, detail=detail)
    if s == 409 and name == "concurrent_idempotent_requests":
        return PublishResult(RETRYABLE, http_status=s, detail=detail, retry_after=20)
    if s >= 500:
        return PublishResult(RETRYABLE, http_status=s, detail=detail)
    return PublishResult(PERMANENT, http_status=s, detail=detail)


def send(payload: dict, idempotency_key: str) -> PublishResult:
    if not configured():
        return PublishResult(CONFIG, detail="RESEND_API_KEY or EMAIL_FROM is not set")
    recipients = payload.get("recipients") or []
    if not recipients:
        return PublishResult(CONFIG, detail="No subscribed recipients in the newsletter list")
    sent: list[tuple[int, str]] = []
    for i in range(0, len(recipients), BATCH_SIZE):
        chunk = recipients[i:i + BATCH_SIZE]
        emails = [{
            "from": config.settings.email_from,
            "to": [r["email"]],
            "subject": payload["subject"],
            "text": r["text"],
            "html": r["html"],
            "headers": {"List-Unsubscribe": f"<{r['unsubscribe_url']}>",
                        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
            "tags": [{"name": "delivery", "value": idempotency_key[:60]}],
        } for r in chunk]
        try:
            with client() as c:
                resp = c.post(f"{API}/emails/batch", json=emails, headers=_headers(f"{idempotency_key}-b{i // BATCH_SIZE}"))
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            return PublishResult(RETRYABLE, detail=f"Could not connect to Resend: {type(exc).__name__}")
        except httpx.HTTPError as exc:
            # Idempotency key makes a resend safe for 24h, so this is retryable, not ambiguous.
            return PublishResult(RETRYABLE, detail=f"No response from Resend: {type(exc).__name__}")
        if resp.status_code != 200:
            return _classify(resp)
        ids = [d.get("id") for d in (resp.json().get("data") or [])]
        sent.extend((r["subscriber_id"], eid) for r, eid in zip(chunk, ids) if eid)
    return PublishResult(SUCCESS, message_id=sent[0][1] if sent else None, http_status=200,
                         detail=f"Sent to {len(sent)} subscriber(s)", extra={"email_ids": sent})


def check_connection() -> ConnectionCheck:
    if not configured():
        return ConnectionCheck(False, "not_configured", "Set RESEND_API_KEY and EMAIL_FROM")
    domain = config.settings.email_from.split("@")[-1].strip(" >")
    try:
        with client() as c:
            r = c.get(f"{API}/domains", headers=_headers())
    except httpx.HTTPError as exc:
        return ConnectionCheck(False, "error", f"Could not reach Resend: {type(exc).__name__}")
    if r.status_code == 401 and "restricted" in r.text:
        return ConnectionCheck(True, "ok", "Send-only API key (cannot list domains); sending will confirm it works.")
    if r.status_code in (400, 401, 403):
        return ConnectionCheck(False, "auth_failed", "Resend rejected the API key. Create a new key and update RESEND_API_KEY.")
    for d in r.json().get("data", []):
        if d.get("name") == domain:
            if d.get("status") == "verified":
                return ConnectionCheck(True, "ok", f"Sender domain {domain} is verified.")
            return ConnectionCheck(False, "not_configured", f"Sender domain {domain} is {d.get('status')}. Finish the DNS records in Resend.")
    return ConnectionCheck(False, "not_configured", f"{domain} is not added in Resend.")


def verify_webhook(body: bytes, headers: dict, tolerance_s: int = 300) -> bool:
    """Svix signature: base64(HMAC-SHA256(secret, f"{id}.{timestamp}.{body}"))."""
    secret = config.settings.resend_webhook_secret
    msg_id, ts, sigs = headers.get("svix-id"), headers.get("svix-timestamp"), headers.get("svix-signature")
    if not (secret and msg_id and ts and sigs):
        return False
    try:
        if abs(time.time() - int(ts)) > tolerance_s:
            return False
        key = base64.b64decode(secret.split("_", 1)[1] if secret.startswith("whsec_") else secret)
    except (ValueError, IndexError):
        return False
    signed = f"{msg_id}.{ts}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return any(hmac.compare_digest(expected, part.split(",", 1)[-1]) for part in sigs.split())
