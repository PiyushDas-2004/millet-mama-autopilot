"""The publishing worker. An external cron calls POST /internal/tick every
minute; nothing here depends on a browser being open.

Policy (also in BUILD_LOG.md):
- A delivery is claimed with a conditional UPDATE, so two overlapping ticks
  can never both send it.
- Before any provider call: the delivery must still point at the approved
  revision, and the rendered text must pass the brand checker again.
- Every provider call is recorded as an Attempt before it is made.
- Rate limits and failures that never reached the provider are retried with
  backoff (1, 2, 4, 8 min) up to 5 attempts.
- Auth, permission, config and content rejections stop and raise an alert.
- "Ambiguous" (the provider may have accepted the post) is never blindly
  retried. Discord: resend with the same nonce inside its dedupe window, or
  read channel history after it. Telegram: match a channel_post update from
  the webhook, otherwise hold for the founder to confirm.
- A send that is more than 30 minutes late is held as "missed", not fired.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app import config
from app.channels import PUBLISHERS
from app.channels import discord as discord_ch
from app.channels import email as email_ch
from app.channels.base import (
    AMBIGUOUS, AUTH, CONFIG, PERMANENT, PERMISSION, RATE_LIMITED, RETRYABLE,
    SUCCESS, PublishResult, text_hash,
)
from app.content import build_payload, check_revision, render
from app.db import utcnow
from app.models import (
    API_CHANNELS, CHANNEL_LABELS, MANUAL_CHANNELS, Alert, Attempt, ChannelState, Delivery,
    MetricSnapshot, Revision, Setting, TelegramChannelPost,
)

log = logging.getLogger("dispatcher")

DUE_STATUSES = ("scheduled", "retry_wait")


# ---------------------------------------------------------------- alerts ---
def add_alert(db: Session, level: str, message: str, channel: str | None = None, delivery_id: int | None = None) -> None:
    db.add(Alert(level=level, message=message, channel=channel, delivery_id=delivery_id))
    # Emailed after the tick commits, so a notice never describes a rolled-back state.
    db.info.setdefault("notices", []).append((level, message))


NOTICE_SUBJECT = {"error": "Needs action", "warning": "Needs a check", "info": "Reminder"}


def send_notices(db: Session, limit: int = 5) -> int:
    """Email queued alerts to ALERT_EMAIL (the founder may not have the app open)."""
    notices = db.info.pop("notices", [])
    if not notices or not config.settings.alert_email:
        return 0
    sent = 0
    link = f"{config.settings.public_base_url}/activity"
    for level, message in notices[:limit]:
        subject = f"Millet Mama · {NOTICE_SUBJECT.get(level, 'Alert')}: {message}"
        text = f"{message}\n\nOpen Activity to see details and act on it: {link}\n\n— Millet Mama marketing autopilot"
        sent += email_ch.send_notice(subject, text)
    if len(notices) > limit:
        email_ch.send_notice(f"Millet Mama · {len(notices) - limit} more alerts",
                             f"{len(notices) - limit} more alerts are waiting in Activity: {link}")
    return sent


def resolve_alerts(db: Session, delivery_id: int) -> None:
    for a in db.scalars(select(Alert).where(Alert.delivery_id == delivery_id, Alert.resolved_at.is_(None))):
        a.resolved_at = utcnow()


def set_channel_state(db: Session, channel: str, status: str, detail: str) -> None:
    st = db.get(ChannelState, channel) or ChannelState(channel=channel)
    st.status, st.detail, st.checked_at = status, detail, utcnow()
    db.merge(st)


CHANNEL_NAME = CHANNEL_LABELS


def _label(d: Delivery) -> str:
    return f"{CHANNEL_NAME.get(d.channel, d.channel)} post #{d.post_id}"


# ------------------------------------------------------------------ tick ---
def tick(db: Session, now: datetime | None = None, limit: int = 20) -> dict:
    now = now or utcnow()
    db.merge(Setting(key="last_tick_at", value=now.isoformat()))  # scheduler heartbeat
    summary = {"missed": 0, "recovered": 0, "claimed": 0, "published": 0, "failed": 0, "held": 0}
    summary["missed"] = _mark_missed(db, now)
    summary["recovered"] = _recover_stale(db, now)
    summary["manual_due"] = _due_manual(db, now)
    _reconcile_telegram_holds(db)
    for delivery_id in _due_ids(db, now, limit):
        if not _claim(db, delivery_id, now):
            continue  # another tick took it
        summary["claimed"] += 1
        d = db.get(Delivery, delivery_id)
        db.refresh(d)
        publish(db, d, now)
        if d.status == "published":
            summary["published"] += 1
        elif d.status in ("failed", "blocked"):
            summary["failed"] += 1
        elif d.status == "needs_review":
            summary["held"] += 1
    _maybe_refresh_metrics(db, now)
    db.commit()
    summary["notices"] = send_notices(db)
    return summary


def _due_clause(now: datetime):
    return or_(and_(Delivery.status == "scheduled", Delivery.scheduled_at <= now),
               and_(Delivery.status == "retry_wait", Delivery.next_attempt_at <= now))


def _due_ids(db: Session, now: datetime, limit: int) -> list[int]:
    q = (select(Delivery.id)
         .where(Delivery.channel.in_(API_CHANNELS))
         .where(_due_clause(now))
         .order_by(Delivery.scheduled_at).limit(limit))
    return list(db.scalars(q))


def _claim(db: Session, delivery_id: int, now: datetime) -> bool:
    """Atomic: only one caller can move a due delivery to 'publishing'."""
    res = db.execute(
        update(Delivery)
        # Re-check "due" here, not only in _due_ids: a stale candidate list
        # must not claim a row that another tick just put in retry_wait.
        .where(Delivery.id == delivery_id, _due_clause(now))
        .values(status="publishing", lease_until=now + timedelta(seconds=config.settings.lease_seconds),
                attempts=Delivery.attempts + 1, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return res.rowcount == 1


def _mark_missed(db: Session, now: datetime) -> int:
    cutoff = now - timedelta(minutes=config.settings.late_grace_minutes)
    n = 0
    for d in db.scalars(select(Delivery).where(Delivery.status == "scheduled", Delivery.scheduled_at < cutoff,
                                              Delivery.channel.in_(API_CHANNELS))):
        d.status, d.error_kind = "missed", "late"
        d.error_message = (f"Was due {d.scheduled_at:%Y-%m-%d %H:%M} UTC but the scheduler did not run in time. "
                           "Not sent automatically because it is more than "
                           f"{config.settings.late_grace_minutes} minutes late. Reschedule or send now.")
        add_alert(db, "warning", f"{_label(d)} missed its slot and was held.", d.channel, d.id)
        n += 1
    db.commit()
    return n


def _due_manual(db: Session, now: datetime) -> int:
    """LinkedIn/Instagram: at the slot, remind the founder to post it herself."""
    n = 0
    for d in db.scalars(select(Delivery).where(Delivery.channel.in_(MANUAL_CHANNELS), Delivery.status == "scheduled",
                                               Delivery.scheduled_at <= now)).all():
        d.status, d.error_kind = "due_manual", None
        d.error_message = "Ready to post: copy the approved text, post it on " + CHANNEL_NAME[d.channel] + ", then mark it as posted."
        d.post.status = "due_manual"
        add_alert(db, "info", f"Time to post {_label(d)} yourself. The approved text is ready to copy.", d.channel, d.id)
        n += 1
    db.commit()
    return n


def _recover_stale(db: Session, now: datetime) -> int:
    """A delivery stuck in 'publishing' past its lease means the worker died
    mid-send. The provider may have the post, so treat it as ambiguous."""
    n = 0
    for d in db.scalars(select(Delivery).where(Delivery.status == "publishing", Delivery.lease_until < now)):
        att = db.scalars(select(Attempt).where(Attempt.delivery_id == d.id).order_by(Attempt.id.desc())).first()
        if att is None or att.outcome != "in_flight":
            # Claimed but never called the provider: safe to put back.
            d.status, d.next_attempt_at = "retry_wait", now
        else:
            att.outcome, att.finished_at, att.detail = "ambiguous", now, "Worker stopped before recording the provider response"
            _handle_ambiguous(db, d, render(d.post, db.get(Revision, d.revision_id).body), now,
                              PublishResult(AMBIGUOUS, detail=att.detail))
        n += 1
    db.commit()
    return n


def _reconcile_telegram_holds(db: Session) -> None:
    """If a held Telegram post later shows up via the webhook, mark it published."""
    for d in db.scalars(select(Delivery).where(Delivery.status == "needs_review", Delivery.channel == "telegram")).all():
        if d.sent_body:
            _telegram_evidence(db, d)  # marks it published when the post shows up
    db.commit()


# --------------------------------------------------------------- publish ---
def publish(db: Session, d: Delivery, now: datetime) -> None:
    post = d.post
    rev = db.get(Revision, d.revision_id)
    if post.approved_revision_id != d.revision_id or rev is None:
        _finish(db, d, "blocked", "approval",
                "The approved version changed after scheduling. Approve and schedule again.")
        add_alert(db, "error", f"{_label(d)} was not sent: its approval no longer matches the scheduled text.", d.channel, d.id)
        return
    result = check_revision(db, post, rev)
    if result.blocked:
        reasons = "; ".join(i.message for i in result.blocks)
        _finish(db, d, "blocked", "brand_block", f"Blocked by brand rules before sending: {reasons}")
        add_alert(db, "error", f"{_label(d)} was blocked by a brand rule and not sent.", d.channel, d.id)
        return
    payload = build_payload(db, post, rev)
    payload["attempt"] = d.attempts
    text = payload["text"]
    d.sent_body = text
    if d.first_attempt_at is None:
        d.first_attempt_at = now

    # Discord: a resend after the nonce window could duplicate. Look first.
    if d.channel == "discord" and d.attempts > 1 and (now - d.first_attempt_at).total_seconds() > config.settings.discord_nonce_window_seconds:
        found = discord_ch.find_existing(text, d.first_attempt_at - timedelta(minutes=1))
        if found is not None:
            att = Attempt(delivery_id=d.id, number=d.attempts, outcome="reconcile", started_at=now)
            db.add(att)
            _apply(db, d, att, found, text, now)
            return

    att = Attempt(delivery_id=d.id, number=d.attempts, started_at=now)
    db.add(att)
    db.commit()  # the in-flight record survives a crash during the call
    result_pub = PUBLISHERS[d.channel].send(payload, d.idempotency_key)
    _apply(db, d, att, result_pub, text, now)


def _finish(db: Session, d: Delivery, status: str, kind: str | None, message: str | None) -> None:
    d.status, d.error_kind, d.error_message = status, kind, message
    d.lease_until = None
    if status in ("failed", "blocked", "needs_review"):
        d.post.status = status
    db.commit()


def _apply(db: Session, d: Delivery, att: Attempt, r: PublishResult, text: str, now: datetime) -> None:
    att.finished_at = utcnow()
    att.http_status = r.http_status
    att.detail = (r.detail or "")[:1000]
    att.outcome = r.outcome
    s = config.settings
    if r.outcome == SUCCESS:
        d.status, d.provider_message_id, d.provider_url = "published", r.message_id, r.url
        d.published_at, d.error_kind, d.error_message, d.lease_until = now, None, None, None
        d.post.status = "published"
        resolve_alerts(db, d.id)
        set_channel_state(db, d.channel, "ok", "Last send succeeded")
        db.commit()
        return
    if r.outcome == AMBIGUOUS:
        _handle_ambiguous(db, d, text, now, r)
        db.commit()
        return
    if r.outcome in (RATE_LIMITED, RETRYABLE):
        if d.attempts >= s.max_attempts:
            _finish(db, d, "failed", "transient",
                    f"Gave up after {d.attempts} attempts. Last error: {r.detail}. Press Retry when the provider is healthy.")
            add_alert(db, "error", f"{_label(d)} failed after {d.attempts} attempts: {r.detail}", d.channel, d.id)
            return
        wait = r.retry_after if r.outcome == RATE_LIMITED and r.retry_after else 60 * 2 ** (d.attempts - 1)
        d.status, d.next_attempt_at, d.lease_until = "retry_wait", now + timedelta(seconds=wait + 1), None
        d.error_kind = "rate_limited" if r.outcome == RATE_LIMITED else "transient"
        d.error_message = f"Attempt {d.attempts} failed ({r.detail}). Retrying automatically at {d.next_attempt_at:%H:%M:%S} UTC."
        db.commit()
        return
    # Stop conditions: someone needs to act.
    kind = {AUTH: "auth", PERMISSION: "permission", CONFIG: "config", PERMANENT: "permanent"}.get(r.outcome, "permanent")
    action = {
        "auth": "The access token was rejected (expired or revoked). Reconnect the channel in Settings, then press Retry.",
        "permission": "The bot is no longer allowed to post in the channel. Restore its admin/posting rights, then press Retry.",
        "config": "The destination channel is missing or not configured. Fix the channel settings, then press Retry.",
        "permanent": "The platform rejected this content. Edit the post and approve it again.",
    }[kind]
    _finish(db, d, "failed", kind, f"{action} Provider said: {r.detail}")
    if kind in ("auth", "permission", "config"):
        set_channel_state(db, d.channel, {"auth": "auth_failed", "permission": "permission_failed"}.get(kind, "not_configured"), r.detail)
    add_alert(db, "error", f"{_label(d)} failed: {action}", d.channel, d.id)
    db.commit()


def _handle_ambiguous(db: Session, d: Delivery, text: str, now: datetime, r: PublishResult) -> None:
    s = config.settings
    first = d.first_attempt_at or now
    if d.channel == "discord":
        if (now - first).total_seconds() <= s.discord_nonce_window_seconds and d.attempts < s.max_attempts:
            # Same nonce + enforce_nonce: Discord returns the existing message if it was created.
            d.status, d.next_attempt_at, d.lease_until = "retry_wait", now + timedelta(seconds=20), None
            d.error_kind = "ambiguous"
            d.error_message = f"No response from Discord ({r.detail}). Re-sending with the same nonce, which Discord de-duplicates."
            return
        found = discord_ch.find_existing(text, first - timedelta(minutes=1))
        if found is not None and found.outcome == SUCCESS:
            d.status, d.provider_message_id, d.provider_url = "published", found.message_id, found.url
            d.published_at, d.error_kind, d.error_message, d.lease_until = now, None, None, None
            d.post.status = "published"
            resolve_alerts(db, d.id)
            return
        if found is None and d.attempts < s.max_attempts:
            d.status, d.next_attempt_at, d.lease_until = "retry_wait", now + timedelta(seconds=30), None
            d.error_kind = "ambiguous"
            d.error_message = "Discord did not answer, and the post is not in the channel history. Retrying."
            return
    if d.channel == "telegram" and _telegram_evidence(db, d, text):
        return
    d.status, d.error_kind, d.lease_until = "needs_review", "ambiguous", None
    d.post.status = "needs_review"
    d.error_message = (f"We sent the post but got no clear answer ({r.detail}). It may or may not be live, so it was "
                       "not re-sent. Open the channel: if the post is there, press 'It is live'; if not, press 'Retry'.")
    add_alert(db, "warning", f"{_label(d)} needs a check: it may or may not have been posted.", d.channel, d.id)


def _telegram_evidence(db: Session, d: Delivery, text: str | None = None) -> bool:
    """Match a channel_post update (received by our webhook) with the same text."""
    text = text or d.sent_body or ""
    since = (d.first_attempt_at or utcnow()) - timedelta(minutes=1)
    hit = db.scalars(select(TelegramChannelPost).where(
        TelegramChannelPost.text_hash == text_hash(text), TelegramChannelPost.posted_at >= since)).first()
    if not hit:
        return False
    from app.channels.telegram import _post_link
    chat = {"id": hit.chat_id}
    if str(config.settings.telegram_chat_id).startswith("@"):
        chat["username"] = str(config.settings.telegram_chat_id)[1:]
    d.status, d.provider_message_id = "published", str(hit.message_id)
    d.provider_url = _post_link(chat, hit.message_id)
    d.published_at, d.error_kind, d.error_message, d.lease_until = hit.posted_at, None, None, None
    d.post.status = "published"
    resolve_alerts(db, d.id)
    return True


# --------------------------------------------------------------- metrics ---
def _maybe_refresh_metrics(db: Session, now: datetime, every_minutes: int = 10) -> None:
    key = db.get(Setting, "metrics_last_run")
    if key and key.value and now - datetime.fromisoformat(key.value) < timedelta(minutes=every_minutes):
        return
    db.merge(Setting(key="metrics_last_run", value=now.isoformat()))
    recent = db.scalars(select(Delivery).where(
        Delivery.status == "published", Delivery.published_at >= now - timedelta(days=14),
        Delivery.channel.in_(("discord", "email")))).all()
    for d in recent[:30]:
        if d.channel == "discord" and discord_ch.configured():
            count = discord_ch.reaction_count(d.provider_message_id or "")
            if count is not None:
                db.add(MetricSnapshot(delivery_id=d.id, metric="reactions", value=count, source="discord_api", fetched_at=now))
        elif d.channel == "email" and email_ch.configured():
            counts = email_ch.event_counts(d.idempotency_key)
            if counts is not None:
                for k, v in counts.items():
                    db.add(MetricSnapshot(delivery_id=d.id, metric=f"email_{k}", value=v, source="brevo_events", fetched_at=now))
