"""Data model.

Topic -> Post (one per channel) -> Revision (every AI draft or human edit)
Post.approved_revision_id pins the exact text a human (or the autopilot rule)
approved. Delivery is the scheduled send of that revision to one channel; each
provider call is recorded as an Attempt.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, utcnow

# Published through official APIs by the dispatcher.
API_CHANNELS = ("telegram", "email", "discord")
# Drafted, scheduled and tracked here; the founder posts them herself because
# API publishing is gated (LinkedIn Community Management review, Meta app setup).
MANUAL_CHANNELS = ("linkedin", "instagram")
CHANNELS = API_CHANNELS + MANUAL_CHANNELS
CHANNEL_LABELS = {"telegram": "Telegram", "email": "Email newsletter", "discord": "Discord",
                  "linkedin": "LinkedIn", "instagram": "Instagram"}


class Product(Base):
    __tablename__ = "products"
    sku: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    price_inr: Mapped[int] = mapped_column(Integer)
    pack_size: Mapped[str] = mapped_column(String(40))
    key_facts: Mapped[str] = mapped_column(Text)
    sweetened_with: Mapped[str] = mapped_column(String(40))

    @property
    def facts(self) -> list[str]:
        return [f.strip() for f in self.key_facts.split(";") if f.strip()]

    @property
    def is_sweetened(self) -> bool:
        return self.sweetened_with.strip().lower() != "none"


class Pillar(Base):
    __tablename__ = "pillars"
    name: Mapped[str] = mapped_column(String(60), primary_key=True)
    description: Mapped[str] = mapped_column(Text)
    share_pct: Mapped[int] = mapped_column(Integer)
    best_channels: Mapped[str] = mapped_column(String(200))


class Topic(Base):
    __tablename__ = "topics"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str | None] = mapped_column(String(10), unique=True, nullable=True)  # T01..T30 for seeds
    pillar: Mapped[str] = mapped_column(ForeignKey("pillars.name"))
    title: Mapped[str] = mapped_column(String(300))
    notes: Mapped[str] = mapped_column(Text, default="")  # facts/context the founder adds
    product_sku: Mapped[str | None] = mapped_column(ForeignKey("products.sku"), nullable=True)
    source: Mapped[str] = mapped_column(String(10), default="user")  # seed | user
    campaign: Mapped[str] = mapped_column(String(60), default="")      # e.g. "Ragi Choco launch"
    suggested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # planner's suggested send time
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    posts: Mapped[list["Post"]] = relationship(back_populates="topic", order_by="Post.id")


class Post(Base):
    """One piece of content for one channel."""
    __tablename__ = "posts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id"))
    channel: Mapped[str] = mapped_column(String(20))
    # draft -> approved -> (delivery takes over: scheduled/published/failed...)
    status: Mapped[str] = mapped_column(String(20), default="draft")
    current_revision_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    approved_revision_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(20), nullable=True)  # founder | autopilot
    link_code: Mapped[str] = mapped_column(String(16), unique=True)
    link_target: Mapped[str] = mapped_column(String(200), default="/shop")
    generation_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    topic: Mapped[Topic] = relationship(back_populates="posts")
    revisions: Mapped[list["Revision"]] = relationship(back_populates="post", order_by="Revision.number")
    delivery: Mapped["Delivery | None"] = relationship(back_populates="post", uselist=False)


class Revision(Base):
    __tablename__ = "revisions"
    __table_args__ = (UniqueConstraint("post_id", "number"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"))
    number: Mapped[int] = mapped_column(Integer)
    subject: Mapped[str] = mapped_column(String(200), default="")  # email only
    body: Mapped[str] = mapped_column(Text)
    visual_idea: Mapped[str] = mapped_column(Text, default="")     # brief for the part-time designer
    source: Mapped[str] = mapped_column(String(10))  # ai | human
    # Customer names/photos/reviews need written permission (brand hard rule).
    uses_customer_content: Mapped[bool] = mapped_column(Boolean, default=False)
    permission_ref: Mapped[str] = mapped_column(String(200), default="")
    ai_risk: Mapped[str | None] = mapped_column(String(10), nullable=True)  # model's own label
    ai_notes: Mapped[str] = mapped_column(Text, default="")
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    post: Mapped[Post] = relationship(back_populates="revisions")


class Delivery(Base):
    """A scheduled send of one approved revision to one channel.

    One row per post: rescheduling updates it, and the idempotency key is
    stable for the post+revision so retries can never become a second post.
    """
    __tablename__ = "deliveries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), unique=True)
    revision_id: Mapped[int] = mapped_column(ForeignKey("revisions.id"))
    channel: Mapped[str] = mapped_column(String(20))
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    # scheduled | publishing | retry_wait | published | failed | needs_review
    # | missed | cancelled | blocked
    status: Mapped[str] = mapped_column(String(20), default="scheduled", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(40))
    provider_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error_kind: Mapped[str | None] = mapped_column(String(20), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_body: Mapped[str | None] = mapped_column(Text, nullable=True)  # exact rendered text sent
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    post: Mapped[Post] = relationship(back_populates="delivery")
    attempt_log: Mapped[list["Attempt"]] = relationship(back_populates="delivery", order_by="Attempt.id")


class Attempt(Base):
    __tablename__ = "attempts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    delivery_id: Mapped[int] = mapped_column(ForeignKey("deliveries.id"))
    number: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    outcome: Mapped[str] = mapped_column(String(20), default="in_flight")
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[str] = mapped_column(Text, default="")

    delivery: Mapped[Delivery] = relationship(back_populates="attempt_log")


class MetricSnapshot(Base):
    __tablename__ = "metric_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    delivery_id: Mapped[int] = mapped_column(ForeignKey("deliveries.id"), index=True)
    metric: Mapped[str] = mapped_column(String(30))   # reactions
    value: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(30))   # discord_api | telegram_webhook
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LinkClick(Base):
    __tablename__ = "link_clicks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("posts.id"), index=True)
    clicked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    level: Mapped[str] = mapped_column(String(10))  # error | warning | info
    channel: Mapped[str | None] = mapped_column(String(20), nullable=True)
    delivery_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message: Mapped[str] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ChannelState(Base):
    __tablename__ = "channel_state"
    channel: Mapped[str] = mapped_column(String(20), primary_key=True)
    # unknown | ok | auth_failed | permission_failed | not_configured
    status: Mapped[str] = mapped_column(String(20), default="unknown")
    detail: Mapped[str] = mapped_column(Text, default="")
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Subscriber(Base):
    """The newsletter test segment. Real list members would be imported here."""
    __tablename__ = "subscribers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    status: Mapped[str] = mapped_column(String(20), default="subscribed")  # subscribed | unsubscribed
    unsubscribe_token: Mapped[str] = mapped_column(String(40), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class EmailMessage(Base):
    """One recipient's copy of a newsletter delivery, keyed by Resend's email id."""
    __tablename__ = "email_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    delivery_id: Mapped[int] = mapped_column(ForeignKey("deliveries.id"), index=True)
    subscriber_id: Mapped[int] = mapped_column(ForeignKey("subscribers.id"))
    provider_email_id: Mapped[str] = mapped_column(String(64), unique=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    opened_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    clicked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    bounced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WebhookEvent(Base):
    """Seen webhook ids, so provider retries are processed once."""
    __tablename__ = "webhook_events"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TelegramChannelPost(Base):
    """channel_post updates the bot receives; used to reconcile timeouts."""
    __tablename__ = "telegram_channel_posts"
    __table_args__ = (UniqueConstraint("chat_id", "message_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[str] = mapped_column(String(40))
    message_id: Mapped[int] = mapped_column(Integer)
    text_hash: Mapped[str] = mapped_column(String(64), index=True)
    posted_at: Mapped[datetime] = mapped_column(DateTime)
