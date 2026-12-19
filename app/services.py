"""The founder's workflow: topics -> drafts -> edit -> approve -> schedule.

Approval is bound to one exact revision. Editing an approved or scheduled post
creates a new revision, clears the approval and cancels the pending send, so a
different text can never go out under an old approval.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import automation, llm
from app.content import check_revision
from app.db import utcnow
from app.dispatcher import resolve_alerts
from app.models import CHANNELS, Delivery, Pillar, Post, Product, Revision, Topic
from app.timeutil import fmt, week_bounds_utc


class WorkflowError(Exception):
    """A user-facing reason an action is not allowed."""

    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


ACTIVE_DELIVERY = ("scheduled", "retry_wait", "publishing", "published", "needs_review")


# ---------------------------------------------------------------- topics ---
def create_topic(db: Session, title: str, pillar: str, notes: str = "", product_sku: str | None = None) -> Topic:
    title = " ".join((title or "").split())
    if len(title) < 4:
        raise WorkflowError("Write a topic of at least a few words.")
    if len(title) > 300:
        raise WorkflowError("Keep the topic under 300 characters.")
    if db.get(Pillar, pillar) is None:
        raise WorkflowError("Pick one of the five content pillars.")
    if product_sku and db.get(Product, product_sku) is None:
        raise WorkflowError("Unknown product.")
    dup = db.scalars(select(Topic).where(func.lower(Topic.title) == title.lower())).first()
    if dup:
        raise WorkflowError(f"That topic already exists (#{dup.id}). Open it instead of adding it twice.", "duplicate")
    t = Topic(title=title, pillar=pillar, notes=(notes or "").strip(), product_sku=product_sku or None, source="user")
    db.add(t)
    db.commit()
    return t


# ------------------------------------------------------------ generation ---
def _hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _add_revision(db: Session, post: Post, body: str, source: str, *, uses_customer_content=False,
                  permission_ref="", ai_risk=None, ai_notes="", subject="", visual_idea="") -> Revision:
    number = (db.scalar(select(func.max(Revision.number)).where(Revision.post_id == post.id)) or 0) + 1
    rev = Revision(post_id=post.id, number=number, body=body.strip(), source=source,
                   subject=(subject or "").strip(), visual_idea=(visual_idea or "").strip(),
                   uses_customer_content=uses_customer_content, permission_ref=(permission_ref or "").strip(),
                   ai_risk=ai_risk, ai_notes=ai_notes, content_hash=_hash((subject or "").strip() + "\n" + body.strip()))
    db.add(rev)
    db.flush()
    post.current_revision_id = rev.id
    return rev


def _open_post(db: Session, topic: Topic, channel: str) -> Post:
    """Reuse the topic's unscheduled post for this channel, or start a new one."""
    for p in topic.posts:
        if p.channel == channel and p.status in ("draft", "approved", "failed", "blocked") and (
                p.delivery is None or p.delivery.status in ("cancelled", "failed", "missed", "blocked")):
            return p
    p = Post(topic_id=topic.id, channel=channel, link_code=secrets.token_urlsafe(6),
             link_target=f"/shop#{topic.product_sku}" if topic.product_sku else "/shop")
    db.add(p)
    db.flush()
    return p


def generate(db: Session, topic: Topic, channels: list[str]) -> list[Post]:
    """Generate one draft per channel. A failure on one channel is recorded on
    that post and does not lose the topic or the other channel's draft."""
    channels = [c for c in channels if c in CHANNELS]
    if not channels:
        raise WorkflowError("Pick at least one channel.")
    pillar = db.get(Pillar, topic.pillar)
    products = list(db.scalars(select(Product).order_by(Product.sku)))
    focus = db.get(Product, topic.product_sku) if topic.product_sku else None
    out = []
    for ch in channels:
        post = _open_post(db, topic, ch)
        _invalidate(db, post, reason="New draft generated")
        try:
            d = llm.generate(topic, pillar, ch, products, focus)
        except llm.LLMError as e:
            post.generation_error = str(e)
            db.commit()
            out.append(post)
            continue
        post.generation_error = None
        if pillar.name in llm.STORY_PILLARS and d.risk == "low":
            # Stories describe what really happened: never "low", whatever the model says.
            d.risk, d.risk_reason = "medium", (d.risk_reason + " (Raised to medium: a story only the founder can confirm.)").strip()
        notes = d.risk_reason
        if d.needs_founder_input:
            notes += " | Needs your input: " + "; ".join(d.needs_founder_input)
        _add_revision(db, post, d.body, "ai", ai_risk=d.risk, ai_notes=notes,
                      subject=d.subject, visual_idea=d.visual_idea)
        post.status = "draft"
        db.commit()
        automation.maybe_autopilot(db, post)
        out.append(post)
    return out


# ------------------------------------------------------- edit and approve ---
def _invalidate(db: Session, post: Post, reason: str) -> None:
    """Clear approval and cancel a pending send (not one already in flight)."""
    d = post.delivery
    if d is not None and d.status in ("publishing",):
        raise WorkflowError("This post is being published right now and can't be changed.", "in_flight")
    if d is not None and d.status == "published":
        raise WorkflowError("This post is already published. Generate a new post for the topic instead.", "published")
    if d is not None and d.status in ("scheduled", "retry_wait", "needs_review", "due_manual"):
        d.status, d.error_kind = "cancelled", "edited"
        d.error_message = f"{reason} after approval: approve the new version and schedule again."
    post.approved_revision_id = None
    post.approved_at = None
    post.approved_by = None
    post.status = "draft"


def save_edit(db: Session, post: Post, body: str, uses_customer_content: bool = False, permission_ref: str = "",
              subject: str | None = None, visual_idea: str | None = None) -> Revision:
    body = (body or "").strip()
    if not body:
        raise WorkflowError("The post can't be empty.")
    cur = db.get(Revision, post.current_revision_id) if post.current_revision_id else None
    subject = (cur.subject if cur and subject is None else (subject or "")).strip()
    visual_idea = (cur.visual_idea if cur and visual_idea is None else (visual_idea or "")).strip()
    if cur and cur.body == body and cur.subject == subject and cur.visual_idea == visual_idea and \
            cur.uses_customer_content == uses_customer_content and cur.permission_ref == (permission_ref or "").strip():
        return cur  # nothing changed; keep any approval
    _invalidate(db, post, reason="Edited")
    rev = _add_revision(db, post, body, "human", uses_customer_content=uses_customer_content, permission_ref=permission_ref,
                        subject=subject, visual_idea=visual_idea)
    db.commit()
    return rev


def approve(db: Session, post: Post, revision_id: int, by: str = "founder") -> Revision:
    rev = db.get(Revision, revision_id)
    if rev is None or rev.post_id != post.id:
        raise WorkflowError("That version does not belong to this post.")
    if rev.id != post.current_revision_id:
        raise WorkflowError("A newer version exists. Review the latest version before approving.", "stale")
    result = check_revision(db, post, rev)
    if result.blocked:
        raise WorkflowError("Can't approve: " + " ".join(i.message for i in result.blocks), "blocked")
    post.approved_revision_id, post.approved_at, post.approved_by = rev.id, utcnow(), by
    post.status = "approved"
    db.commit()
    return rev


# --------------------------------------------------------------- schedule ---
def telegram_week_conflict(db: Session, post: Post, when: datetime) -> Delivery | None:
    start, end = week_bounds_utc(when)
    q = (select(Delivery).where(Delivery.channel == "telegram", Delivery.post_id != post.id,
                                Delivery.status.in_(ACTIVE_DELIVERY),
                                Delivery.scheduled_at >= start, Delivery.scheduled_at < end))
    return db.scalars(q).first()


def schedule(db: Session, post: Post, when: datetime, *, override_cap: bool = False, now: datetime | None = None) -> Delivery:
    now = now or utcnow()
    if post.approved_revision_id is None:
        raise WorkflowError("Approve the post before scheduling it.", "not_approved")
    if post.approved_revision_id != post.current_revision_id:
        raise WorkflowError("The approved version is not the latest. Approve the latest version first.", "stale")
    if when < now - timedelta(minutes=1):
        raise WorkflowError(f"{fmt(when)} is in the past. Pick a future time or use Send now.", "past")
    if post.channel == "telegram" and not override_cap:
        other = telegram_week_conflict(db, post, when)
        if other:
            raise WorkflowError(
                f"Telegram already has a post that week ({fmt(other.scheduled_at)}). The brand guide says at most "
                "one Telegram post a week. Schedule it anyway?", "weekly_cap")
    rev_id = post.approved_revision_id
    d = post.delivery
    if d is None:
        d = Delivery(post=post, revision_id=rev_id, channel=post.channel, scheduled_at=when,
                     idempotency_key=f"mm{post.id}r{rev_id}", status="scheduled")
        db.add(d)
    else:
        if d.status in ("publishing", "published"):
            raise WorkflowError("This post is already being published or is published.", "in_flight")
        res = db.execute(update(Delivery)
                         .where(Delivery.id == d.id, Delivery.status.notin_(("publishing", "published")))
                         .values(revision_id=rev_id, scheduled_at=when, status="scheduled", attempts=0,
                                 next_attempt_at=None, lease_until=None, first_attempt_at=None,
                                 idempotency_key=f"mm{post.id}r{rev_id}", error_kind=None, error_message=None)
                         .execution_options(synchronize_session=False))
        if res.rowcount != 1:
            raise WorkflowError("This post started publishing a moment ago.", "in_flight")
        db.refresh(d)
        resolve_alerts(db, d.id)
    post.status = "scheduled"
    db.commit()
    return d


def cancel(db: Session, post: Post) -> Delivery:
    d = post.delivery
    if d is None:
        raise WorkflowError("Nothing is scheduled for this post.")
    res = db.execute(update(Delivery)
                     .where(Delivery.id == d.id, Delivery.status.in_(("scheduled", "retry_wait", "needs_review", "missed", "failed", "blocked", "due_manual")))
                     .values(status="cancelled", error_kind="cancelled", error_message="Cancelled by the founder.")
                     .execution_options(synchronize_session=False))
    if res.rowcount != 1:
        raise WorkflowError("Too late to cancel: it is being published or already published.", "in_flight")
    db.refresh(d)
    post.status = "approved" if post.approved_revision_id else "draft"
    resolve_alerts(db, d.id)
    db.commit()
    return d


def retry(db: Session, delivery: Delivery, now: datetime | None = None) -> Delivery:
    now = now or utcnow()
    if delivery.status not in ("failed", "needs_review", "missed"):
        raise WorkflowError("Only failed, missed or unconfirmed posts can be retried.")
    if delivery.post.approved_revision_id != delivery.revision_id:
        raise WorkflowError("The approved version changed. Approve and schedule again.", "stale")
    res = db.execute(update(Delivery)
                     .where(Delivery.id == delivery.id, Delivery.status.in_(("failed", "needs_review", "missed")))
                     .values(status="retry_wait", next_attempt_at=now, attempts=0, error_kind=None,
                             error_message="Retry requested by the founder.")
                     .execution_options(synchronize_session=False))
    if res.rowcount != 1:
        raise WorkflowError("This post changed state a moment ago. Refresh the page.")
    db.refresh(delivery)
    delivery.post.status = "scheduled"
    resolve_alerts(db, delivery.id)
    db.commit()
    return delivery


def mark_live(db: Session, delivery: Delivery, url: str = "") -> Delivery:
    """The founder checked the channel and the 'unconfirmed' post is there."""
    if delivery.status != "needs_review":
        raise WorkflowError("Only unconfirmed posts can be marked as live.")
    delivery.status, delivery.published_at = "published", delivery.first_attempt_at or utcnow()
    delivery.provider_url = url.strip() or delivery.provider_url
    delivery.error_kind, delivery.error_message = None, "Confirmed live by the founder."
    delivery.post.status = "published"
    resolve_alerts(db, delivery.id)
    db.commit()
    return delivery


def mark_posted(db: Session, delivery: Delivery, url: str = "") -> Delivery:
    """LinkedIn/Instagram: the founder posted the approved text herself."""
    from app.models import MANUAL_CHANNELS
    if delivery.channel not in MANUAL_CHANNELS:
        raise WorkflowError("Only LinkedIn and Instagram posts are posted by hand.")
    if delivery.status not in ("scheduled", "due_manual"):
        raise WorkflowError("This post is not waiting to be posted.")
    if delivery.post.approved_revision_id != delivery.revision_id:
        raise WorkflowError("The approved version changed. Approve and schedule again.", "stale")
    delivery.status, delivery.published_at = "published", utcnow()
    delivery.provider_url = url.strip() or None
    delivery.sent_body = delivery.sent_body or None
    delivery.error_kind, delivery.error_message = None, "Posted by hand by the founder."
    delivery.post.status = "published"
    resolve_alerts(db, delivery.id)
    db.commit()
    return delivery


# ------------------------------------------------------------ subscribers ---
def add_subscriber(db: Session, email: str, name: str = ""):
    import re
    from app.models import Subscriber
    email = (email or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise WorkflowError("Enter a valid email address.")
    sub = db.scalars(select(Subscriber).where(Subscriber.email == email)).first()
    if sub:
        sub.status = "subscribed"
    else:
        sub = Subscriber(email=email, name=(name or "").strip(), unsubscribe_token=secrets.token_urlsafe(16))
        db.add(sub)
    db.commit()
    return sub
