"""Newsletter via Brevo transactional email (https://developers.brevo.com).

Duplicate protection does not rely on Brevo: its docs show an "IdempotencyKey"
header only as an example, with no promised behaviour. So:
- every email is tagged with the delivery's idempotency key;
- before a retry we read Brevo's event log for that tag and skip recipients
  who already have a "requests" (accepted) event;
- if we cannot read the log, the delivery is held for review instead of
  being re-sent blindly.
Metrics (delivered / opened / clicked / bounced) come from the same log.
"""
from __future__ import annotations

import httpx

from app import config
from app.channels.base import (
    AMBIGUOUS, AUTH, CONFIG, PERMANENT, RATE_LIMITED, RETRYABLE, SUCCESS,
    ConnectionCheck, PublishResult, client,
)

API = "https://api.brevo.com/v3"


def configured() -> bool:
    s = config.settings
    return bool(s.brevo_api_key and s.email_from_address)


def _headers() -> dict:
    return {"api-key": config.settings.brevo_api_key, "accept": "application/json",
            "content-type": "application/json", "user-agent": "millet-mama-autopilot/1.0"}


def _classify(r: httpx.Response) -> PublishResult:
    try:
        body = r.json()
    except ValueError:
        body = {}
    code = str(body.get("code", ""))
    msg = str(body.get("message", "")) or f"HTTP {r.status_code}"
    detail = f"{msg} ({code})" if code else msg
    s, low = r.status_code, (code + " " + msg).lower()
    if s == 429:
        wait = r.headers.get("x-sib-ratelimit-reset")
        return PublishResult(RATE_LIMITED, http_status=s, detail=detail, retry_after=float(wait) if wait else 60)
    if s in (401, 403) or "unauthorized" in low or "api-key not found" in low or "authentication failed" in low \
            or "key not found" in low:
        return PublishResult(AUTH, http_status=s, detail=detail)
    if "account_under_validation" in low or "not_enough_credits" in low or "insufficient credits" in low \
            or "permission_denied" in low or "sender" in low:
        return PublishResult(CONFIG, http_status=s, detail=detail)
    if s >= 500:
        return PublishResult(RETRYABLE, http_status=s, detail=detail)
    return PublishResult(PERMANENT, http_status=s, detail=detail)


def send_notice(subject: str, text: str) -> bool:
    """Email the founder an alert. Best effort: never raises, short timeout."""
    s = config.settings
    if not (configured() and s.alert_email):
        return False
    body = {"sender": {"name": s.email_from_name, "email": s.email_from_address},
            "to": [{"email": s.alert_email}], "subject": subject[:90], "textContent": text,
            "tags": ["alert"]}
    try:
        with client() as c:
            r = c.post(f"{API}/smtp/email", json=body, headers=_headers(), timeout=10)
        return r.status_code in (200, 201, 202)
    except Exception:  # noqa: BLE001 - an alert must never break the scheduler
        return False


def already_accepted(tag: str) -> set[str] | None:
    """Emails Brevo has already accepted for this delivery tag (None = could not check)."""
    try:
        with client() as c:
            r = c.get(f"{API}/smtp/statistics/events", headers=_headers(),
                      params={"tags": tag, "event": "requests", "days": 7, "limit": 2500})
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    return {e.get("email", "").lower() for e in (r.json().get("events") or [])}


def send(payload: dict, idempotency_key: str) -> PublishResult:
    if not configured():
        return PublishResult(CONFIG, detail="BREVO_API_KEY or EMAIL_FROM_ADDRESS is not set")
    recipients = payload.get("recipients") or []
    if not recipients:
        return PublishResult(CONFIG, detail="No subscribed recipients in the newsletter list")
    skip: set[str] = set()
    if payload.get("attempt", 1) > 1:
        found = already_accepted(idempotency_key)
        if found is None:
            return PublishResult(AMBIGUOUS, detail="Could not read Brevo's log to see who already received it")
        skip = found
    s = config.settings
    sent: list[tuple[int, str]] = []
    for r in recipients:
        if r["email"].lower() in skip:
            continue
        body = {
            "sender": {"name": s.email_from_name, "email": s.email_from_address},
            "to": [{"email": r["email"]}],
            "subject": payload["subject"],
            "htmlContent": r["html"],
            "textContent": r["text"],
            "tags": [idempotency_key],
            "headers": {"IdempotencyKey": f"{idempotency_key}-{r['subscriber_id']}",
                        # RFC 8058 one-click unsubscribe: Gmail and Outlook show their own button.
                        "List-Unsubscribe": f"<{r['unsubscribe_url']}>",
                        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
        }
        try:
            with client() as c:
                resp = c.post(f"{API}/smtp/email", json=body, headers=_headers())
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            return PublishResult(RETRYABLE, detail=f"Could not connect to Brevo: {type(exc).__name__}")
        except httpx.HTTPError as exc:
            # A retry first checks Brevo's log for this tag, so this is safe to retry.
            return PublishResult(RETRYABLE, detail=f"No response from Brevo: {type(exc).__name__}")
        if resp.status_code not in (200, 201, 202):
            return _classify(resp)
        mid = (resp.json() or {}).get("messageId", "")
        sent.append((r["subscriber_id"], mid))
    total = len(sent) + len(skip & {x["email"].lower() for x in recipients})
    return PublishResult(SUCCESS, message_id=sent[0][1] if sent else None, http_status=201,
                         detail=f"Accepted by Brevo for {total} subscriber(s)", extra={"email_ids": sent})


def event_counts(tag: str) -> dict | None:
    """Unique recipients per event for one delivery. None if the log can't be read."""
    try:
        with client() as c:
            r = c.get(f"{API}/smtp/statistics/events", headers=_headers(), params={"tags": tag, "days": 30, "limit": 2500})
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    buckets: dict[str, set] = {"requests": set(), "delivered": set(), "opened": set(), "clicks": set(),
                               "hardBounces": set(), "softBounces": set(), "unsubscribed": set()}
    for e in r.json().get("events") or []:
        if e.get("event") in buckets:
            buckets[e["event"]].add(e.get("email", "").lower())
    return {k: len(v) for k, v in buckets.items()}


def check_connection() -> ConnectionCheck:
    if not configured():
        return ConnectionCheck(False, "not_configured", "Set BREVO_API_KEY and EMAIL_FROM_ADDRESS")
    try:
        with client() as c:
            r = c.get(f"{API}/senders/domains", headers=_headers())
    except httpx.HTTPError as exc:
        return ConnectionCheck(False, "error", f"Could not reach Brevo: {type(exc).__name__}")
    if r.status_code in (401, 403):
        return ConnectionCheck(False, "auth_failed", "Brevo rejected the API key. Create a new key and update BREVO_API_KEY.")
    if r.status_code != 200:
        return ConnectionCheck(False, "error", f"Brevo returned HTTP {r.status_code}")
    domain = config.settings.email_from_address.split("@")[-1]
    for d in r.json().get("domains", []):
        if d.get("domain_name") == domain:
            if d.get("authenticated"):
                return ConnectionCheck(True, "ok", f"Sender domain {domain} is authenticated in Brevo.")
            return ConnectionCheck(False, "not_configured", f"{domain} is not authenticated yet in Brevo.")
    return ConnectionCheck(True, "ok", "API key works. (Sender domain not listed; Brevo may rewrite the sender.)")
