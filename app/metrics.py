"""Per-post performance, with unknown kept distinct from zero.

Measures we can actually get:
- Clicks: our own tracked link (/r/<code>), every channel that carries a link.
  Link-preview crawlers are excluded.
- Reactions: Discord (read from the message), Telegram (reaction-count
  updates from the webhook, admin bot only; Telegram can delay them by
  minutes). Telegram view counts are not available through the Bot API.
- Email: accepted / delivered / opened / clicked / bounced from Brevo's event
  log for the delivery's tag. Opens are inflated by mail privacy proxies, so
  clicks are the headline.
- LinkedIn / Instagram: posted by hand, so only clicks are unavailable too;
  the founder can see native stats on the platform.
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Delivery, LinkClick, MetricSnapshot

BOT_UA = ("telegrambot", "discordbot", "facebookexternalhit", "twitterbot", "slackbot", "linkedinbot",
          "whatsapp", "googlebot", "bingbot", "preview", "crawler", "spider")


def is_bot(user_agent: str) -> bool:
    ua = (user_agent or "").lower()
    return not ua or any(b in ua for b in BOT_UA)


def for_delivery(db: Session, d: Delivery) -> dict:
    """{'clicks': int|None, 'reactions': int|None, 'reactions_at': dt|None, 'email': {...}|None, 'score': int|None}"""
    out: dict = {"clicks": None, "reactions": None, "reactions_at": None, "email": None, "notes": []}
    has_link = "{{link}}" in (d.post.revisions[-1].body if d.post.revisions else "") or "/r/" in (d.sent_body or "")
    if has_link:
        out["clicks"] = db.scalar(select(func.count(LinkClick.id)).where(LinkClick.post_id == d.post_id)) or 0
    else:
        out["notes"].append("No tracked link in this post, so clicks can't be measured.")
    if d.channel in ("discord", "telegram"):
        snap = db.scalars(select(MetricSnapshot).where(MetricSnapshot.delivery_id == d.id, MetricSnapshot.metric == "reactions")
                          .order_by(MetricSnapshot.fetched_at.desc())).first()
        if snap:
            out["reactions"], out["reactions_at"] = snap.value, snap.fetched_at
        else:
            out["notes"].append("No reaction data received yet." if d.channel == "discord"
                                else "Telegram reports reactions only when someone reacts (needs the webhook).")
    if d.channel == "telegram":
        out["notes"].append("Telegram views are not available through the Bot API.")
    if d.channel == "email":
        snaps = db.scalars(select(MetricSnapshot).where(MetricSnapshot.delivery_id == d.id,
                                                       MetricSnapshot.metric.like("email_%"))
                           .order_by(MetricSnapshot.fetched_at.desc())).all()
        latest: dict[str, int] = {}
        for snap in snaps:
            latest.setdefault(snap.metric[len("email_"):], snap.value)
        if latest:
            out["email"] = {"accepted": latest.get("requests", 0), "delivered": latest.get("delivered", 0),
                            "opened": latest.get("opened", 0), "clicked": latest.get("clicks", 0),
                            "bounced": latest.get("hardBounces", 0) + latest.get("softBounces", 0),
                            "at": snaps[0].fetched_at}
        else:
            out["notes"].append("Brevo email events not fetched yet (checked every 10 minutes).")
    if d.channel in ("linkedin", "instagram"):
        out["notes"].append("Posted by hand: see likes and comments on the platform itself.")
    known = [v for v in (out["clicks"], out["reactions"]) if v is not None]
    out["score"] = sum(known) if known else None
    return out
