"""Gemini call: fallback on retired/overloaded models, readable errors, JSON parsing."""
import json

import httpx
import pytest

from app import llm


class T:
    title, notes, product_sku = "Desk snack", "", None


class P:
    name, description = "Snack moments", "Where our snacks fit"


def _ok(body):
    return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(body)}]}}]})


DRAFT = {"subject": "", "body": "Crunchy desk break. {{link}}", "visual_idea": "", "products_used": [],
         "risk": "low", "risk_reason": "", "needs_founder_input": []}


@pytest.fixture
def gemini(monkeypatch, db):
    from app import config
    monkeypatch.setattr(config.settings, "gemini_api_key", "k")
    monkeypatch.setattr(config.settings, "llm_model", "m-main")
    monkeypatch.setattr(config.settings, "llm_fallback_models", ["m-backup"])
    seen = []

    def use(handler):
        def wrapped(request):
            seen.append(request.url.path.split("/")[-1])
            return handler(request)
        monkeypatch.setattr(llm, "_transport", httpx.MockTransport(wrapped))
        return seen
    return use


def test_falls_back_when_model_retired(gemini):
    seen = gemini(lambda r: httpx.Response(404, json={}) if "m-main" in str(r.url) else _ok(DRAFT))
    d = llm.generate(T, P, "telegram", [], None)
    assert d.body.startswith("Crunchy") and seen == ["m-main:generateContent", "m-backup:generateContent"]


def test_busy_everywhere_gives_clear_error(gemini):
    gemini(lambda r: httpx.Response(503, json={}))
    with pytest.raises(llm.LLMError, match="busy"):
        llm.generate(T, P, "telegram", [], None)


def test_bad_key(gemini):
    gemini(lambda r: httpx.Response(403, json={}))
    with pytest.raises(llm.LLMError, match="API key"):
        llm.generate(T, P, "telegram", [], None)


def test_safety_block_and_garbage(gemini):
    gemini(lambda r: httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}]}))
    with pytest.raises(llm.LLMError, match="declined"):
        llm.generate(T, P, "telegram", [], None)
    gemini(lambda r: httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "not json"}]}}]}))
    with pytest.raises(llm.LLMError, match="could not read"):
        llm.generate(T, P, "telegram", [], None)
