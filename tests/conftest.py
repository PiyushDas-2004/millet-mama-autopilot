import json
import os
from datetime import timedelta

import httpx
import pytest

os.environ.update({
    "APP_PASSWORD": "test-pass", "SESSION_SECRET": "s", "TICK_SECRET": "tick",
    "PUBLIC_BASE_URL": "https://mm.example", "DISPLAY_TZ": "Asia/Kolkata",
    "ANTHROPIC_API_KEY": "", "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "@mm_test",
    "TELEGRAM_WEBHOOK_SECRET": "whsec", "DISCORD_BOT_TOKEN": "dtok", "DISCORD_CHANNEL_ID": "555",
    "DATABASE_URL": "",
})

from app import config, db as dbmod, llm  # noqa: E402
from app.channels import base, discord  # noqa: E402
from app.seed import seed  # noqa: E402


class FakeProviders:
    """Scriptable stand-in for the Telegram and Discord HTTP APIs."""

    def __init__(self):
        self.telegram_script = []   # list of callables/responses, consumed in order
        self.discord_script = []
        self.calls = []             # (provider, method, path, json)
        self.discord_messages = []  # messages "in the channel"
        self._next_id = 1000

    def _id(self):
        self._next_id += 1
        return self._next_id

    def ok_telegram(self, request):
        mid = self._id()
        return httpx.Response(200, json={"ok": True, "result": {"message_id": mid, "chat": {"id": -100123, "username": "mm_test"}, "date": 0, "text": json.loads(request.content)["text"]}})

    def ok_discord(self, request):
        body = json.loads(request.content)
        for m in self.discord_messages:  # emulate enforce_nonce
            if body.get("enforce_nonce") and m.get("nonce") == body.get("nonce"):
                return httpx.Response(200, json=m)
        m = {"id": str(self._id()), "content": body["content"], "nonce": body.get("nonce"),
             "author": {"id": "bot1"}, "guild_id": "g1", "reactions": []}
        self.discord_messages.append(m)
        return httpx.Response(200, json=m)

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        payload = json.loads(request.content) if request.content else None
        if "api.telegram.org" in url:
            method = url.rsplit("/", 1)[-1].split("?")[0]
            self.calls.append(("telegram", request.method, method, payload))
            if method == "sendMessage":
                step = self.telegram_script.pop(0) if self.telegram_script else self.ok_telegram
                return step(request) if callable(step) else step
            return httpx.Response(200, json={"ok": True, "result": True})
        if "discord.com" in url:
            path = request.url.path
            self.calls.append(("discord", request.method, path, payload))
            if request.method == "POST" and path.endswith("/messages"):
                step = self.discord_script.pop(0) if self.discord_script else self.ok_discord
                return step(request) if callable(step) else step
            if path.endswith("/users/@me"):
                return httpx.Response(200, json={"id": "bot1"})
            if request.method == "GET" and path.endswith("/messages"):
                return httpx.Response(200, json=list(reversed(self.discord_messages)))
            if request.method == "GET" and "/messages/" in path:
                mid = path.rsplit("/", 1)[-1]
                for m in self.discord_messages:
                    if m["id"] == mid:
                        return httpx.Response(200, json=m)
                return httpx.Response(404, json={"code": 10008, "message": "Unknown Message"})
            return httpx.Response(200, json={"id": "555", "guild_id": "g1"})
        return httpx.Response(404)

    def sends(self, provider):
        return [c for c in self.calls if c[0] == provider and c[1] == "POST" and (c[2] == "sendMessage" or str(c[2]).endswith("/messages"))]


@pytest.fixture
def providers():
    fp = FakeProviders()
    base.set_transport(httpx.MockTransport(fp.handler))
    discord._bot_id_cache.clear()
    yield fp
    base.set_transport(None)


@pytest.fixture
def db(tmp_path):
    config.reload_settings()
    dbmod.init_engine(f"sqlite:///{tmp_path / 'test.db'}")
    dbmod.create_all()
    s = dbmod.new_session()
    seed(s)
    yield s
    s.close()


SAFE_BODY = {
    "telegram": "Desk slump at 4pm? Ragi Chips are baked, crunchy and tiffin-ready with no maida, just ₹99 a pack. Snack-time ka scene sorted. Grab a pack: {{link}}",
    "discord": ("Quick one for the snack crew. Ragi Chips are our baked, crunchy desk snack with no maida. "
                "We keep a pack in the office drawer for the 4pm slump, and it rarely survives the day. "
                "What is your go-to afternoon snack? React with a cookie if you are a chips person too. {{link}}"),
}


@pytest.fixture
def fake_llm(monkeypatch):
    calls = []

    def gen(topic, pillar, channel, products, focus=None):
        calls.append((topic.title, channel))
        return llm.Draft(body=SAFE_BODY[channel], products_used=["MM-RCH-01"], risk="medium",
                         risk_reason="mentions a price", needs_founder_input=[])
    monkeypatch.setattr(llm, "generate", gen)
    return calls


def minutes(n):
    return timedelta(minutes=n)
