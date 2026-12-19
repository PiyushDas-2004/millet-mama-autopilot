"""HTTP layer: auth, the reviewer's P01 path through the API, tick secret, clicks, webhook."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.db import utcnow
from app.models import Delivery, LinkClick, MetricSnapshot
from app.timeutil import to_local

API = {"x-api-key": "test-pass"}


@pytest.fixture
def client(db, providers, fake_llm):
    from app.web import app
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def test_pages_need_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert client.get("/api/topics").status_code == 401
    assert client.post("/login", data={"password": "wrong"}).status_code == 401
    r = client.post("/login", data={"password": "test-pass", "next": "/calendar"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/calendar"
    for path in ["/", "/calendar", "/calendar?view=week", "/topics", "/activity", "/performance", "/settings"]:
        assert client.get(path).status_code == 200, path


def test_open_redirect_blocked(client):
    r = client.post("/login", data={"password": "test-pass", "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_p01_reviewer_path_via_api(client, db):
    r = client.post("/api/topics", json={"title": "A crunchy desk snack for the afternoon", "pillar": "Snack moments"}, headers=API)
    assert r.status_code == 201
    tid = r.json()["id"]
    posts = client.post(f"/api/topics/{tid}/generate", json={"channels": ["telegram", "discord"]}, headers=API).json()["posts"]
    assert {p["channel"] for p in posts} == {"telegram", "discord"}
    when = to_local(utcnow() + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M")
    for p in posts:
        rev = p["current_revision"]["id"]
        assert client.post(f"/api/posts/{p['id']}/approve", json={"revision_id": rev}, headers=API).status_code == 200
        r = client.post(f"/api/posts/{p['id']}/schedule", json={"at": when}, headers=API)
        assert r.status_code == 200, r.text
        assert r.json()["delivery"]["status"] == "scheduled"
    # Browser is "closed": only the cron calls the tick endpoint.
    assert client.post("/internal/tick").status_code == 403
    assert client.post("/internal/tick", headers={"x-tick-secret": "nope"}).status_code == 403
    from app import dispatcher
    dispatcher.tick(db, utcnow() + timedelta(minutes=11))
    for p in posts:
        d = client.get(f"/api/posts/{p['id']}", headers=API).json()["delivery"]
        assert d["status"] == "published" and d["provider_url"]


def test_schedule_unapproved_is_rejected(client):
    tid = client.post("/api/topics", json={"title": "Monsoon chai and crunch", "pillar": "Snack moments"}, headers=API).json()["id"]
    (p,) = client.post(f"/api/topics/{tid}/generate", json={"channels": ["discord"]}, headers=API).json()["posts"]
    r = client.post(f"/api/posts/{p['id']}/schedule", json={"at": "2030-01-01T10:00"}, headers=API)
    assert r.status_code == 409 and r.json()["code"] == "not_approved"


def test_form_flow_redirects_with_flash(client):
    client.post("/login", data={"password": "test-pass"})
    r = client.post("/api/topics", data={"title": "Tiffin ideas for picky kids", "pillar": "Snack moments"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/topics/")
    page = client.get(r.headers["location"])
    assert "Topic added" in page.text


def test_tick_endpoint_with_secret(client):
    r = client.post("/internal/tick", headers={"x-tick-secret": "tick"})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_tracked_link_counts_people_not_crawlers(client, db):
    tid = client.post("/api/topics", json={"title": "Desk drawer snack", "pillar": "Snack moments"}, headers=API).json()["id"]
    (p,) = client.post(f"/api/topics/{tid}/generate", json={"channels": ["telegram"]}, headers=API).json()["posts"]
    code = p["tracked_link"].rsplit("/", 1)[-1]
    r = client.get(f"/r/{code}", headers={"user-agent": "TelegramBot (like TwitterBot)"}, follow_redirects=False)
    assert r.status_code == 302
    client.get(f"/r/{code}", headers={"user-agent": "Mozilla/5.0 (Android)"}, follow_redirects=False)
    assert db.query(LinkClick).count() == 1
    assert client.get("/shop").status_code == 200


def test_telegram_webhook_secret_and_reactions(client, db):
    tid = client.post("/api/topics", json={"title": "Road trip crunch", "pillar": "Snack moments"}, headers=API).json()["id"]
    (p,) = client.post(f"/api/topics/{tid}/generate", json={"channels": ["telegram"]}, headers=API).json()["posts"]
    client.post(f"/api/posts/{p['id']}/approve", json={"revision_id": p["current_revision"]["id"]}, headers=API)
    client.post(f"/api/posts/{p['id']}/schedule", json={"now": "1"}, headers=API)
    from app import dispatcher
    dispatcher.tick(db)
    d = db.query(Delivery).filter_by(post_id=p["id"]).one()
    upd = {"update_id": 5, "message_reaction_count": {"chat": {"id": -100123}, "message_id": int(d.provider_message_id),
                                                       "date": 0, "reactions": [{"type": {"type": "emoji", "emoji": "🔥"}, "total_count": 3}]}}
    assert client.post("/webhooks/telegram/whsec", json=upd).status_code == 403  # header missing
    h = {"x-telegram-bot-api-secret-token": "whsec"}
    assert client.post("/webhooks/telegram/whsec", json=upd, headers=h).status_code == 200
    assert client.post("/webhooks/telegram/whsec", json=upd, headers=h).json().get("duplicate") is True
    assert db.query(MetricSnapshot).filter_by(delivery_id=d.id).one().value == 3


def test_pages_render_with_failures_and_published(client, db, providers):
    """Every page must render with a failed, a published and a manual-due delivery present."""
    import httpx
    providers.telegram_script = [httpx.Response(401, json={"ok": False, "description": "Unauthorized"})]
    t = client.post("/api/topics", json={"title": "Render check topic", "pillar": "Snack moments"}, headers=API).json()["id"]
    posts = client.post(f"/api/topics/{t}/generate", json={"channels": ["telegram", "discord", "linkedin"]}, headers=API).json()["posts"]
    for p in posts:
        client.post(f"/api/posts/{p['id']}/approve", json={"revision_id": p["current_revision"]["id"]}, headers=API)
        client.post(f"/api/posts/{p['id']}/schedule", json={"now": "1"}, headers=API)
    from app import dispatcher
    dispatcher.tick(db)
    client.post("/login", data={"password": "test-pass"})
    for path in ["/", "/calendar", "/calendar?view=week", "/topics", f"/topics/{t}", "/activity", "/performance", "/settings"]:
        r = client.get(path)
        assert r.status_code == 200, (path, r.text[:300])


def test_healthz_reports_scheduler_heartbeat(client):
    assert client.get("/healthz").json()["scheduler"] == "idle"
    client.post("/internal/tick", headers={"x-tick-secret": "tick"})
    h = client.get("/healthz").json()
    assert h["scheduler"] == "running" and h["last_tick_seconds_ago"] < 5


def test_weekly_cap_prompt_then_override_in_the_browser_flow(client, db):
    """Reviewer path when another Telegram post exists that week: one extra tick, no dead end."""
    client.post("/login", data={"password": "test-pass"})
    ids = []
    for title in ("First chai break", "Second chai break"):
        tid = client.post("/api/topics", json={"title": title, "pillar": "Snack moments"}, headers=API).json()["id"]
        (p,) = client.post(f"/api/topics/{tid}/generate", json={"channels": ["telegram"]}, headers=API).json()["posts"]
        client.post(f"/api/posts/{p['id']}/approve", json={"revision_id": p["current_revision"]["id"]}, headers=API)
        ids.append((tid, p["id"]))
    at = to_local(utcnow() + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M")
    (t1, p1), (t2, p2) = ids
    client.post(f"/api/posts/{p1}/schedule", data={"at": at, "next": f"/topics/{t1}"})
    r = client.post(f"/api/posts/{p2}/schedule", data={"at": at, "next": f"/topics/{t2}"}, follow_redirects=False)
    page = client.get(r.headers["location"])
    assert "one Telegram post a week" in page.text
    assert 'name="override_cap"' in page.text
    client.post(f"/api/posts/{p2}/schedule", data={"at": at, "override_cap": "1", "next": f"/topics/{t2}"})
    assert db.query(Delivery).filter_by(post_id=p2).one().status == "scheduled"


def test_calendar_api_defaults_to_this_month(client):
    r = client.get("/api/calendar", headers=API)
    assert r.status_code == 200 and isinstance(r.json(), list)


def test_user_text_is_escaped_everywhere(client, db):
    """Security basics: a topic title, an edited draft and a subscriber name with HTML never render as markup."""
    evil = '<script>alert("x")</script><img src=x onerror=alert(1)>'
    client.post("/login", data={"password": "test-pass"})
    tid = client.post("/api/topics", json={"title": f"Snack ideas {evil}", "pillar": "Snack moments"}, headers=API).json()["id"]
    (p,) = client.post(f"/api/topics/{tid}/generate", json={"channels": ["telegram"]}, headers=API).json()["posts"]
    client.post(f"/api/posts/{p['id']}/revisions", json={"body": f"Crunchy chai-time snack {evil}"}, headers=API)
    client.post("/api/subscribers", json={"email": "x@example.org", "name": evil}, headers=API)
    for path in ["/", "/topics", f"/topics/{tid}", "/calendar", "/activity", "/settings"]:
        html = client.get(path).text
        assert "<script>alert" not in html and "<img src=x" not in html, path
    from app.content import email_html
    assert "<script>" not in email_html(f"Hello {evil}", "https://mm.example/unsubscribe/t")


def test_unsubscribe_needs_a_click_not_a_link_scanner(client, db):
    from app.models import Subscriber
    client.post("/api/subscribers", json={"email": "reader@example.org", "name": "Reader"}, headers=API)
    sub = db.query(Subscriber).filter_by(email="reader@example.org").one()
    page = client.get(f"/unsubscribe/{sub.unsubscribe_token}")   # what a mail scanner does
    assert page.status_code == 200 and 'method="post"' in page.text
    db.refresh(sub); assert sub.status == "subscribed"
    client.post(f"/unsubscribe/{sub.unsubscribe_token}")          # the button, or one-click from Gmail
    db.refresh(sub); assert sub.status == "unsubscribed"
