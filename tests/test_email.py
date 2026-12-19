"""Newsletter via Brevo: full send, retry without duplicates, held when the log is unreadable."""
import json

import httpx
import pytest

from app import dispatcher, services
from app.db import utcnow
from app.models import Delivery
from tests.conftest import minutes


def _schedule_email(db, when):
    for e in ("a@test.example", "b@test.example", "c@test.example"):
        services.add_subscriber(db, e)
    t = services.create_topic(db, "The 4pm desk slump", "Snack moments", product_sku="MM-RCH-01")
    (p,) = services.generate(db, t, ["email"])
    services.approve(db, p, p.current_revision_id)
    services.schedule(db, p, when)
    return p


def _d(db, post):
    db.expire_all()
    return db.query(Delivery).filter_by(post_id=post.id).one()


def test_email_sends_once_to_each_subscriber(db, providers, fake_llm):
    now = utcnow()
    p = _schedule_email(db, now)
    dispatcher.tick(db, now)
    d = _d(db, p)
    assert d.status == "published"
    assert sorted(e for e, _ in providers.brevo_accepted) == ["a@test.example", "b@test.example", "c@test.example"]
    sent = providers.sends("brevo")[0][3]
    assert sent["subject"] == "Your 4pm desk slump, sorted"
    assert "Unsubscribe" in sent["htmlContent"] and "/unsubscribe/" in sent["textContent"]
    assert sent["headers"]["List-Unsubscribe"].startswith("<https://") and sent["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert sent["tags"] == [d.idempotency_key]


def test_email_retry_skips_people_who_already_got_it(db, providers, fake_llm):
    now = utcnow()
    p = _schedule_email(db, now)
    # First recipient is accepted, then Brevo fails on the second.
    def accept_first(request):
        body = json.loads(request.content)
        providers.brevo_accepted.append((body["to"][0]["email"], body["tags"][0]))
        return httpx.Response(201, json={"messageId": "<1@relay>"})
    providers.brevo_script = [accept_first, httpx.Response(502, json={"code": "error", "message": "bad gateway"})]
    dispatcher.tick(db, now)
    assert _d(db, p).status == "retry_wait"
    dispatcher.tick(db, now + minutes(2))
    assert _d(db, p).status == "published"
    emails = [e for e, _ in providers.brevo_accepted]
    assert sorted(emails) == ["a@test.example", "b@test.example", "c@test.example"]  # nobody twice


def test_email_retry_held_when_log_unreadable(db, providers, fake_llm):
    now = utcnow()
    p = _schedule_email(db, now)
    providers.brevo_script = [httpx.Response(500, json={"code": "error", "message": "oops"})]
    dispatcher.tick(db, now)
    providers.brevo_events_ok = False
    dispatcher.tick(db, now + minutes(2))
    assert _d(db, p).status == "needs_review"
    assert providers.brevo_accepted == []


def test_email_bad_key_is_auth_failure(db, providers, fake_llm):
    now = utcnow()
    p = _schedule_email(db, now)
    providers.brevo_script = [httpx.Response(401, json={"code": "unauthorized", "message": "Key not found"})]
    dispatcher.tick(db, now)
    d = _d(db, p)
    assert d.status == "failed" and d.error_kind == "auth"


def test_email_subject_rules(db, providers, fake_llm):
    t = services.create_topic(db, "Newsletter subject test", "Millet 101")
    (p,) = services.generate(db, t, ["email"])
    services.save_edit(db, p, p.revisions[-1].body, subject="This subject line is definitely far too long for us")
    with pytest.raises(services.WorkflowError):
        services.approve(db, p, p.current_revision_id)
