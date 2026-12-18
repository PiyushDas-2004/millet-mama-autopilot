"""Telegram Bot API publisher (https://core.telegram.org/bots/api).

The bot must be an admin of the channel with the "post messages" right.
Telegram has no idempotency key and the Bot API cannot read channel history,
so a send that times out after it was written is held for review unless a
matching channel_post update arrives through our webhook.
"""
from __future__ import annotations

import httpx

from app import config
from app.channels.base import (
    AMBIGUOUS, AUTH, CONFIG, PERMANENT, PERMISSION, RATE_LIMITED, RETRYABLE,
    SUCCESS, ConnectionCheck, PublishResult, classify_network_error, client,
)

API = "https://api.telegram.org"


def _url(method: str) -> str:
    return f"{API}/bot{config.settings.telegram_bot_token}/{method}"


def configured() -> bool:
    s = config.settings
    return bool(s.telegram_bot_token and s.telegram_chat_id)


def _post_link(chat: dict, message_id: int) -> str | None:
    username = chat.get("username")
    if username:
        return f"https://t.me/{username}/{message_id}"
    cid = str(chat.get("id", ""))
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{message_id}"
    return None


def _classify_error(status: int, body: dict) -> PublishResult:
    desc = str(body.get("description", ""))
    low = desc.lower()
    if status == 429:
        retry = (body.get("parameters") or {}).get("retry_after")
        return PublishResult(RATE_LIMITED, http_status=status, detail=desc, retry_after=float(retry or 30))
    if status in (401, 404):
        # 401 Unauthorized for a revoked token; 404 for a malformed one.
        return PublishResult(AUTH, http_status=status, detail=desc or "Bot token rejected")
    if status == 403 or "not enough rights" in low or "need administrator rights" in low:
        return PublishResult(PERMISSION, http_status=status, detail=desc or "Bot is not allowed to post in this channel")
    if status == 400 and "chat not found" in low:
        return PublishResult(CONFIG, http_status=status, detail=desc)
    if status == 400:
        return PublishResult(PERMANENT, http_status=status, detail=desc)
    if status in (502, 503):
        # Gateway refused before Telegram handled the request.
        return PublishResult(RETRYABLE, http_status=status, detail=desc or "Telegram unavailable")
    if status >= 500:
        # 500/504 can happen after the message was stored: do not blind-retry.
        return PublishResult(AMBIGUOUS, http_status=status, detail=desc or "Telegram server error")
    return PublishResult(PERMANENT, http_status=status, detail=desc or f"HTTP {status}")


def send(payload: dict, idempotency_key: str) -> PublishResult:  # noqa: ARG001 (Telegram has no idempotency key)
    text = payload["text"]
    if not configured():
        return PublishResult(CONFIG, detail="TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set")
    payload = {
        "chat_id": config.settings.telegram_chat_id,
        "text": text,
        # Previews would make Telegram fetch our tracked link and count a fake click.
        "link_preview_options": {"is_disabled": True},
    }
    try:
        with client() as c:
            r = c.post(_url("sendMessage"), json=payload)
    except httpx.HTTPError as exc:
        return classify_network_error(exc)
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code == 200 and body.get("ok"):
        msg = body["result"]
        return PublishResult(SUCCESS, message_id=str(msg["message_id"]),
                             url=_post_link(msg.get("chat", {}), msg["message_id"]),
                             http_status=200)
    return _classify_error(r.status_code, body)


def check_connection() -> ConnectionCheck:
    if not configured():
        return ConnectionCheck(False, "not_configured", "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
    try:
        with client() as c:
            me = c.get(_url("getMe"))
            if me.status_code in (401, 404):
                return ConnectionCheck(False, "auth_failed", "Telegram rejected the bot token. Create a new token in @BotFather and update TELEGRAM_BOT_TOKEN.")
            bot_id = me.json()["result"]["id"]
            m = c.get(_url("getChatMember"), params={"chat_id": config.settings.telegram_chat_id, "user_id": bot_id})
    except httpx.HTTPError as exc:
        return ConnectionCheck(False, "error", f"Could not reach Telegram: {type(exc).__name__}")
    body = m.json() if m.content else {}
    if m.status_code != 200 or not body.get("ok"):
        return ConnectionCheck(False, "permission_failed", f"Cannot see the channel: {body.get('description', m.status_code)}")
    member = body["result"]
    if member.get("status") not in ("administrator", "creator") or member.get("can_post_messages") is False:
        return ConnectionCheck(False, "permission_failed", "The bot is in the channel but is not an admin allowed to post messages.")
    return ConnectionCheck(True, "ok", "Bot is an admin of the channel and can post.")


def register_webhook(url: str, secret: str) -> tuple[bool, str]:
    """Subscribe to channel posts and anonymous reaction counts (needs admin)."""
    try:
        with client() as c:
            r = c.post(_url("setWebhook"), json={
                "url": url,
                "secret_token": secret,
                "allowed_updates": ["channel_post", "message_reaction_count", "my_chat_member"],
            })
        body = r.json()
        return bool(body.get("ok")), str(body.get("description", ""))
    except (httpx.HTTPError, ValueError) as exc:
        return False, f"{type(exc).__name__}"
