"""Discord bot publisher (REST API v10, https://docs.discord.com/developers).

Create Message with nonce + enforce_nonce: if a message with the same nonce
was created by this bot "in the past few minutes", Discord returns that
message instead of creating a new one. That makes a quick retry after a
timeout safe. After the window we reconcile by reading the channel history.
"""
from __future__ import annotations

from datetime import datetime

import httpx

from app import config
from app.channels.base import (
    AMBIGUOUS, AUTH, CONFIG, PERMANENT, PERMISSION, RATE_LIMITED, RETRYABLE,
    SUCCESS, ConnectionCheck, PublishResult, classify_network_error, client, text_hash,
)

API = "https://discord.com/api/v10"
DISCORD_EPOCH_MS = 1420070400000
SUPPRESS_EMBEDS = 1 << 2  # no link preview: Discord's crawler would count as a click

_guild_cache: dict[str, str] = {}
_bot_id_cache: dict[str, str] = {}


def _headers() -> dict:
    return {"Authorization": f"Bot {config.settings.discord_bot_token}",
            "User-Agent": "DiscordBot (https://github.com, 1.0) millet-mama-autopilot"}


def configured() -> bool:
    s = config.settings
    return bool(s.discord_bot_token and s.discord_channel_id)


def snowflake_for(ts: datetime) -> int:
    """Smallest Discord id at or after a UTC timestamp (for ?after=)."""
    ms = int(ts.timestamp() * 1000) if ts.tzinfo else int((ts - datetime(1970, 1, 1)).total_seconds() * 1000)
    return max(0, (ms - DISCORD_EPOCH_MS) << 22)


def _guild_for(cid: str) -> str | None:
    """The server id for the channel. Create Message responses usually omit
    guild_id, so look it up once per process and cache it."""
    if cid not in _guild_cache:
        try:
            with client() as c:
                r = c.get(f"{API}/channels/{cid}", headers=_headers(), timeout=10)
            if r.status_code == 200 and r.json().get("guild_id"):
                _guild_cache[cid] = str(r.json()["guild_id"])
        except httpx.HTTPError:
            return None
    return _guild_cache.get(cid)


def message_url(message_id: str) -> str:
    cid = config.settings.discord_channel_id
    guild = _guild_for(cid) or "@me"
    return f"https://discord.com/channels/{guild}/{cid}/{message_id}"


def _classify_error(r: httpx.Response) -> PublishResult:
    try:
        body = r.json()
    except ValueError:
        body = {}
    code = body.get("code")
    msg = str(body.get("message", "")) or f"HTTP {r.status_code}"
    detail = f"{msg} (code {code})" if code is not None else msg
    s = r.status_code
    if s == 429:
        return PublishResult(RATE_LIMITED, http_status=s, detail=detail, retry_after=float(body.get("retry_after", 5)))
    if s == 401:
        return PublishResult(AUTH, http_status=s, detail=detail)
    if s == 403:
        return PublishResult(PERMISSION, http_status=s, detail=detail)
    if s == 404:
        return PublishResult(CONFIG, http_status=s, detail=detail)
    if s >= 500:
        # Safe to retry inside the nonce window; the dispatcher checks the window.
        return PublishResult(RETRYABLE, http_status=s, detail=detail)
    return PublishResult(PERMANENT, http_status=s, detail=detail)


def send(payload: dict, idempotency_key: str) -> PublishResult:
    text = payload["text"]
    if not configured():
        return PublishResult(CONFIG, detail="DISCORD_BOT_TOKEN or DISCORD_CHANNEL_ID is not set")
    payload = {
        "content": text,
        "nonce": idempotency_key[:25],
        "enforce_nonce": True,
        "flags": SUPPRESS_EMBEDS,
        "allowed_mentions": {"parse": []},
    }
    try:
        with client() as c:
            r = c.post(f"{API}/channels/{config.settings.discord_channel_id}/messages", json=payload, headers=_headers())
    except httpx.HTTPError as exc:
        return classify_network_error(exc)
    if r.status_code in (200, 201):
        msg = r.json()
        if msg.get("guild_id"):
            _guild_cache[config.settings.discord_channel_id] = msg["guild_id"]
        return PublishResult(SUCCESS, message_id=str(msg["id"]), url=message_url(str(msg["id"])), http_status=r.status_code)
    return _classify_error(r)


def _bot_id(c: httpx.Client) -> str | None:
    tok = config.settings.discord_bot_token
    if tok in _bot_id_cache:
        return _bot_id_cache[tok]
    r = c.get(f"{API}/users/@me", headers=_headers())
    if r.status_code != 200:
        return None
    _bot_id_cache[tok] = str(r.json()["id"])
    return _bot_id_cache[tok]


def find_existing(text: str, since: datetime) -> PublishResult | None:
    """Look for a message by this bot with identical content posted since `since`.
    Returns SUCCESS if found, None if definitely not found, AMBIGUOUS if we could not check."""
    want = text_hash(text)
    try:
        with client() as c:
            bot_id = _bot_id(c)
            r = c.get(f"{API}/channels/{config.settings.discord_channel_id}/messages",
                      params={"after": str(snowflake_for(since)), "limit": 100}, headers=_headers())
    except httpx.HTTPError as exc:
        return PublishResult(AMBIGUOUS, detail=f"Could not read channel history: {type(exc).__name__}")
    if r.status_code != 200 or bot_id is None:
        return PublishResult(AMBIGUOUS, http_status=r.status_code, detail="Could not read channel history to check for the post")
    for msg in r.json():
        if str(msg.get("author", {}).get("id")) == bot_id and text_hash(msg.get("content", "")) == want:
            return PublishResult(SUCCESS, message_id=str(msg["id"]), url=message_url(str(msg["id"])), http_status=200,
                                 detail="Found the post in channel history (reconciled)")
    return None


def reaction_count(message_id: str) -> int | None:
    try:
        with client() as c:
            r = c.get(f"{API}/channels/{config.settings.discord_channel_id}/messages/{message_id}", headers=_headers())
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    return sum(int(x.get("count", 0)) for x in (r.json().get("reactions") or []))


def check_connection() -> ConnectionCheck:
    if not configured():
        return ConnectionCheck(False, "not_configured", "Set DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID")
    try:
        with client() as c:
            me = c.get(f"{API}/users/@me", headers=_headers())
            if me.status_code == 401:
                return ConnectionCheck(False, "auth_failed", "Discord rejected the bot token. Reset it in the Developer Portal and update DISCORD_BOT_TOKEN.")
            ch = c.get(f"{API}/channels/{config.settings.discord_channel_id}", headers=_headers())
    except httpx.HTTPError as exc:
        return ConnectionCheck(False, "error", f"Could not reach Discord: {type(exc).__name__}")
    if ch.status_code in (403, 404):
        return ConnectionCheck(False, "permission_failed", "The bot cannot see the channel. Invite it to the server and allow View Channel, Send Messages and Read Message History.")
    if ch.status_code != 200:
        return ConnectionCheck(False, "error", f"Discord returned HTTP {ch.status_code}")
    guild = ch.json().get("guild_id")
    if guild:
        _guild_cache[config.settings.discord_channel_id] = str(guild)
    return ConnectionCheck(True, "ok", "Bot token works and the channel is visible.")
