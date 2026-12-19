"""Scheduling, retries, failures and duplicate prevention (ACCEPTANCE.md P01, P03, A04-A13, A18, A20)."""
import httpx
import pytest

from app import dispatcher, llm, services
from app.channels import base
from app.db import utcnow
from app.models import Alert, Attempt, ChannelState, Delivery, TelegramChannelPost
from tests.conftest import minutes


def _schedule_both(db, when, title="A crunchy desk snack for the afternoon"):
    t = services.create_topic(db, title, "Snack moments", product_sku="MM-RCH-01")
    posts = services.generate(db, t, ["telegram", "discord"])
    for p in posts:
        services.approve(db, p, p.current_revision_id)
        services.schedule(db, p, when)
    return posts


def _delivery(db, post):
    db.expire_all()
    return db.scalars(Delivery.__table__.select().where(Delivery.post_id == post.id)).first() and \
        db.query(Delivery).filter_by(post_id=post.id).one()


def test_p01_publishes_both_on_time_and_only_once(db, providers, fake_llm):
    now = utcnow()
    tg, dc = _schedule_both(db, now + minutes(10))
    dispatcher.tick(db, now + minutes(9))
    assert providers.sends("telegram") == [] and providers.sends("discord") == []
    dispatcher.tick(db, now + minutes(10))
    for p in (tg, dc):
        d = _delivery(db, p)
        assert d.status == "published" and d.provider_message_id and d.provider_url
    assert _delivery(db, tg).provider_url.startswith("https://t.me/mm_test/")
    # Sent text is the approved revision with the tracked link filled in.
    assert "https://mm.example/r/" in _delivery(db, tg).sent_body
    dispatcher.tick(db, now + minutes(11))
    assert len(providers.sends("telegram")) == 1 and len(providers.sends("discord")) == 1


def test_a09_double_claim_is_impossible(db, providers, fake_llm):
    now = utcnow()
    tg, _ = _schedule_both(db, now)
    d = _delivery(db, tg)
    assert dispatcher._claim(db, d.id, now) is True
    assert dispatcher._claim(db, d.id, now) is False


def test_a10_rate_limit_retries_and_other_channel_unaffected(db, providers, fake_llm):
    now = utcnow()
    providers.telegram_script = [httpx.Response(429, json={"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 30", "parameters": {"retry_after": 30}})]
    tg, dc = _schedule_both(db, now)
    dispatcher.tick(db, now)
    assert _delivery(db, tg).status == "retry_wait"
    assert _delivery(db, dc).status == "published"
    dispatcher.tick(db, now + minutes(1))
    assert _delivery(db, tg).status == "published"
    assert len(providers.sends("telegram")) == 2
    assert len(providers.sends("discord")) == 1


def test_a10_transient_gives_up_after_max_attempts(db, providers, fake_llm):
    now = utcnow()
    def refused(request):  # connection refused: nothing reached Telegram, so retrying is safe
        raise httpx.ConnectError("connection refused", request=request)
    providers.telegram_script = [refused] * 10
    tg, _ = _schedule_both(db, now)
    t = now
    for _ in range(8):
        dispatcher.tick(db, t)
        t += minutes(20)
    d = _delivery(db, tg)
    assert d.status == "failed" and d.error_kind == "transient"
    assert len(providers.sends("telegram")) == 5
    assert db.query(Alert).filter_by(delivery_id=d.id, resolved_at=None).count() == 1


def test_p03_revoked_token_fails_visibly_and_is_isolated(db, providers, fake_llm):
    now = utcnow()
    providers.telegram_script = [httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})]
    tg, dc = _schedule_both(db, now)
    dispatcher.tick(db, now)
    d = _delivery(db, tg)
    assert d.status == "failed" and d.error_kind == "auth"
    assert "Reconnect" in d.error_message
    assert db.get(ChannelState, "telegram").status == "auth_failed"
    assert _delivery(db, dc).status == "published"
    dispatcher.tick(db, now + minutes(30))
    assert len(providers.sends("telegram")) == 1  # no hammering a dead token
    # After reconnecting, the founder retries: exactly one post.
    services.retry(db, d, now + minutes(31))
    dispatcher.tick(db, now + minutes(31))
    assert _delivery(db, tg).status == "published"
    assert len(providers.sends("telegram")) == 2
    assert db.query(Alert).filter_by(delivery_id=d.id, resolved_at=None).count() == 0


def test_a12_telegram_timeout_is_held_not_resent(db, providers, fake_llm):
    now = utcnow()

    def timeout(request):
        raise httpx.ReadTimeout("read timed out", request=request)
    providers.telegram_script = [timeout]
    tg, _ = _schedule_both(db, now)
    dispatcher.tick(db, now)
    d = _delivery(db, tg)
    assert d.status == "needs_review" and d.error_kind == "ambiguous"
    dispatcher.tick(db, now + minutes(5))
    assert len(providers.sends("telegram")) == 1
    # The webhook later reports the channel post: reconciled automatically.
    db.add(TelegramChannelPost(chat_id="-100123", message_id=77, text_hash=base.text_hash(d.sent_body), posted_at=now))
    db.commit()
    dispatcher.tick(db, now + minutes(6))
    d = _delivery(db, tg)
    assert d.status == "published" and d.provider_message_id == "77"
    assert len(providers.sends("telegram")) == 1


def test_a12_telegram_connect_error_is_safe_to_retry(db, providers, fake_llm):
    now = utcnow()

    def refused(request):
        raise httpx.ConnectError("connection refused", request=request)
    providers.telegram_script = [refused]
    tg, _ = _schedule_both(db, now)
    dispatcher.tick(db, now)
    assert _delivery(db, tg).status == "retry_wait"
    dispatcher.tick(db, now + minutes(2))
    assert _delivery(db, tg).status == "published"


def test_a12_discord_timeout_resends_with_same_nonce_no_duplicate(db, providers, fake_llm):
    now = utcnow()

    def accepted_then_timeout(request):
        providers.ok_discord(request)  # Discord stored it...
        raise httpx.ReadTimeout("read timed out", request=request)  # ...but we never heard back
    providers.discord_script = [accepted_then_timeout]
    _, dc = _schedule_both(db, now)
    dispatcher.tick(db, now)
    assert _delivery(db, dc).status == "retry_wait"
    dispatcher.tick(db, now + minutes(1))
    d = _delivery(db, dc)
    assert d.status == "published"
    nonces = {c[3]["nonce"] for c in providers.sends("discord")}
    assert len(nonces) == 1 and len(providers.discord_messages) == 1


def test_a12_discord_after_window_reconciles_from_history(db, providers, fake_llm):
    now = utcnow()

    def accepted_then_timeout(request):
        providers.ok_discord(request)
        raise httpx.ReadTimeout("read timed out", request=request)
    providers.discord_script = [accepted_then_timeout, httpx.Response(503, json={"message": "unavailable"})]
    _, dc = _schedule_both(db, now)
    dispatcher.tick(db, now)                    # timeout -> nonce retry
    dispatcher.tick(db, now + minutes(1))       # 503 -> backoff
    dispatcher.tick(db, now + minutes(10))      # past nonce window: check history first
    d = _delivery(db, dc)
    assert d.status == "published"
    assert len(providers.discord_messages) == 1
    assert len(providers.sends("discord")) == 2  # no third POST


def test_a09_worker_crash_mid_send_is_held(db, providers, fake_llm):
    now = utcnow()
    tg, _ = _schedule_both(db, now)
    d = _delivery(db, tg)
    dispatcher._claim(db, d.id, now)
    db.add(Attempt(delivery_id=d.id, number=1, started_at=now))  # in flight, then the worker died
    d.first_attempt_at = now
    d.sent_body = "whatever was sent"
    db.commit()
    dispatcher.tick(db, now + minutes(5))
    assert _delivery(db, tg).status == "needs_review"
    assert providers.sends("telegram") == []


def test_a13_permanent_rejection_stops(db, providers, fake_llm):
    now = utcnow()
    providers.discord_script = [httpx.Response(400, json={"code": 50035, "message": "Invalid Form Body"})]
    _, dc = _schedule_both(db, now)
    dispatcher.tick(db, now)
    d = _delivery(db, dc)
    assert d.status == "failed" and d.error_kind == "permanent"
    assert "dtok" not in (d.error_message or "")
    dispatcher.tick(db, now + minutes(30))
    assert len(providers.sends("discord")) == 1


def test_a05_edit_after_schedule_cancels_and_needs_reapproval(db, providers, fake_llm):
    now = utcnow()
    tg, _ = _schedule_both(db, now + minutes(10))
    services.save_edit(db, tg, "Totally different text about Ragi Chips. {{link}}")
    d = _delivery(db, tg)
    assert d.status == "cancelled" and tg.approved_revision_id is None
    dispatcher.tick(db, now + minutes(10))
    assert providers.sends("telegram") == []
    with pytest.raises(services.WorkflowError):
        services.schedule(db, tg, now + minutes(20))


def test_a14_publish_time_check_blocks_even_if_approved(db, providers, fake_llm):
    now = utcnow()
    t = services.create_topic(db, "Weekend combo offer", "Offers and launches", notes="20% off this weekend", product_sku="MM-RCH-01")
    (p,) = services.generate(db, t, ["telegram"])
    services.save_edit(db, p, "Ragi Chips at 20% off this weekend! {{link}}")
    services.approve(db, p, p.current_revision_id)
    services.schedule(db, p, now)
    t.notes = ""  # the offer was withdrawn after approval
    db.commit()
    dispatcher.tick(db, now)
    d = _delivery(db, p)
    assert d.status == "blocked" and d.error_kind == "brand_block"
    assert providers.sends("telegram") == []


def test_a14_cannot_approve_hard_rule_violation(db, providers, fake_llm):
    t = services.create_topic(db, "Cookies for diabetics", "Millet 101")
    (p,) = services.generate(db, t, ["discord"])
    services.save_edit(db, p, "Bajra Jaggery Cookies are sugar-free and help with diabetes.")
    with pytest.raises(services.WorkflowError) as e:
        services.approve(db, p, p.current_revision_id)
    assert e.value.code == "blocked"


def test_a04_cannot_schedule_unapproved(db, providers, fake_llm):
    t = services.create_topic(db, "Monsoon chai pairing", "Snack moments")
    (p,) = services.generate(db, t, ["discord"])
    with pytest.raises(services.WorkflowError) as e:
        services.schedule(db, p, utcnow() + minutes(10))
    assert e.value.code == "not_approved"


def test_a08_past_time_rejected(db, providers, fake_llm):
    t = services.create_topic(db, "Road trip box", "Snack moments")
    (p,) = services.generate(db, t, ["discord"])
    services.approve(db, p, p.current_revision_id)
    with pytest.raises(services.WorkflowError) as e:
        services.schedule(db, p, utcnow() - minutes(30))
    assert e.value.code == "past"


def test_a09_late_job_is_held_as_missed(db, providers, fake_llm):
    now = utcnow()
    tg, dc = _schedule_both(db, now)
    dispatcher.tick(db, now + minutes(45))  # scheduler was down for 45 minutes
    assert _delivery(db, tg).status == "missed"
    assert providers.sends("telegram") == []


def test_v11_telegram_weekly_cap(db, providers, fake_llm):
    now = utcnow()
    tg, _ = _schedule_both(db, now + minutes(10))
    t2 = services.create_topic(db, "Movie night crunch", "Snack moments")
    (p2,) = services.generate(db, t2, ["telegram"])
    services.approve(db, p2, p2.current_revision_id)
    with pytest.raises(services.WorkflowError) as e:
        services.schedule(db, p2, now + minutes(20))
    assert e.value.code == "weekly_cap"
    services.schedule(db, p2, now + minutes(20), override_cap=True)


def test_a20_cancel_race(db, providers, fake_llm):
    now = utcnow()
    tg, _ = _schedule_both(db, now)
    d = _delivery(db, tg)
    dispatcher._claim(db, d.id, now)  # tick grabbed it
    with pytest.raises(services.WorkflowError) as e:
        services.cancel(db, tg)
    assert e.value.code == "in_flight"


def test_a20_cancelled_never_sends(db, providers, fake_llm):
    now = utcnow()
    tg, _ = _schedule_both(db, now + minutes(5))
    services.cancel(db, tg)
    dispatcher.tick(db, now + minutes(5))
    assert providers.sends("telegram") == []


def test_a18_llm_failure_keeps_topic(db, providers, monkeypatch):
    def boom(*a, **k):
        raise llm.LLMError("Could not reach the AI provider. Try again.")
    monkeypatch.setattr(llm, "generate", boom)
    t = services.create_topic(db, "Exam season snacking", "Snack moments")
    (p,) = services.generate(db, t, ["discord"])
    assert p.generation_error and p.current_revision_id is None
    with pytest.raises(services.WorkflowError):
        services.create_topic(db, "exam season snacking", "Snack moments")  # duplicate
    with pytest.raises(services.WorkflowError):
        services.create_topic(db, "  ", "Snack moments")


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a12_telegram_5xx_is_held_not_retried(db, providers, fake_llm, status):
    """Codex QA: a gateway 502/503 may arrive after Telegram stored the post."""
    now = utcnow()
    providers.telegram_script = [httpx.Response(status, json={"ok": False, "description": "Bad Gateway"})]
    tg, dc = _schedule_both(db, now)
    dispatcher.tick(db, now)
    dispatcher.tick(db, now + minutes(10))
    assert _delivery(db, tg).status == "needs_review"
    assert len(providers.sends("telegram")) == 1
    assert _delivery(db, dc).status == "published"


def test_a09_stale_candidate_cannot_skip_retry_wait(db, providers, fake_llm):
    """Codex QA: a tick holding an old due-list must not claim a row that is now waiting."""
    now = utcnow()
    providers.telegram_script = [httpx.Response(429, json={"ok": False, "description": "Too Many Requests",
                                                           "parameters": {"retry_after": 120}})]
    tg, _ = _schedule_both(db, now)
    d = _delivery(db, tg)
    stale = dispatcher._due_ids(db, now, limit=10)
    assert d.id in stale
    dispatcher.tick(db, now)
    assert _delivery(db, tg).status == "retry_wait"
    assert not dispatcher._claim(db, d.id, now)
    assert len(providers.sends("telegram")) == 1
    dispatcher.tick(db, now + minutes(3))
    assert _delivery(db, tg).status == "published"


def test_failure_is_emailed_to_the_founder(db, providers, fake_llm, monkeypatch):
    """P03 'does anyone find out?': an alert email goes out after the tick, not only an in-app banner."""
    from app import config
    monkeypatch.setattr(config.settings, "alert_email", "founder@example.org")
    now = utcnow()
    providers.telegram_script = [httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})]
    _schedule_both(db, now)
    summary = dispatcher.tick(db, now)
    notices = [c for c in providers.calls if c[0] == "brevo" and c[3] and c[3].get("tags") == ["alert"]]
    assert summary["notices"] == 1 and len(notices) == 1
    assert notices[0][3]["to"] == [{"email": "founder@example.org"}]
    assert "Telegram" in notices[0][3]["subject"] and "/activity" in notices[0][3]["textContent"]


def test_no_alert_email_when_not_configured_or_all_good(db, providers, fake_llm, monkeypatch):
    from app import config
    monkeypatch.setattr(config.settings, "alert_email", "")
    providers.telegram_script = [httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})]
    _schedule_both(db, utcnow())
    assert dispatcher.tick(db)["notices"] == 0
    monkeypatch.setattr(config.settings, "alert_email", "founder@example.org")
    assert dispatcher.tick(db)["notices"] == 0  # nothing new happened


@pytest.mark.parametrize("pillar", ["Behind the scenes", "Founder journey"])
def test_story_topics_are_never_low_risk_or_autopiloted(db, providers, fake_llm, pillar):
    """A03: the model invents events on story topics, so these always wait for Priya."""
    from app import automation
    from app.models import Revision
    automation.set_enabled(db, True)
    t = services.create_topic(db, f"A small kitchen mistake we learned from ({pillar})", pillar)
    (p,) = services.generate(db, t, ["telegram"])
    rev = db.get(Revision, p.current_revision_id)
    assert rev.ai_risk == "medium"
    assert p.delivery is None and p.approved_revision_id is None
    assert not automation.eligibility(db, p, rev)[0]
