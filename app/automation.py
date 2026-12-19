"""Autopilot: the narrow path for low-risk content to go out without a click.

Off by default. When the founder turns it on, a freshly generated draft is
approved and scheduled automatically only if ALL of these hold:
  - pillar is Millet 101 or Snack moments (no offers, launches, behind-the-
    scenes or founder stories, which carry facts only she can vouch for);
  - the brand checker finds no blocks AND no warnings;
  - no price, discount, number of any kind, placeholder or customer content;
  - the AI labelled it "low" risk;
  - the draft is unedited AI output for a topic with no founder notes.
Anything else waits in the review queue. The publish-time brand check still
runs, and the founder can cancel any autopilot post from the calendar.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config
from app.content import check_revision
from app.db import utcnow
from app.models import Delivery, Post, Revision, Setting

# Behind-the-scenes and founder stories describe things only Priya knows happened.
LOW_RISK_PILLARS = {"Millet 101", "Snack moments"}
DEFAULT_SLOT = {"discord": (10, 0), "telegram": (18, 0)}  # local time
DIGITS = re.compile(r"\d")


def enabled(db: Session) -> bool:
    s = db.get(Setting, "autopilot_enabled")
    return bool(s and s.value == "1")


def set_enabled(db: Session, on: bool) -> None:
    db.merge(Setting(key="autopilot_enabled", value="1" if on else "0"))
    db.commit()


def eligibility(db: Session, post: Post, rev: Revision) -> tuple[bool, list[str]]:
    reasons = []
    topic = post.topic
    if topic.pillar not in LOW_RISK_PILLARS:
        reasons.append(f"{topic.pillar} posts always need your review")
    if rev.source != "ai":
        reasons.append("edited by hand")
    if (topic.notes or "").strip():
        reasons.append("uses facts from your topic notes")
    if rev.ai_risk != "low":
        reasons.append(f"AI rated it {rev.ai_risk or 'unknown'} risk")
    if rev.uses_customer_content:
        reasons.append("uses customer content")
    body = rev.body.replace("{{link}}", "")
    if DIGITS.search(body):
        reasons.append("contains numbers or prices")
    result = check_revision(db, post, rev)
    if result.blocked:
        reasons.append("breaks a brand rule")
    elif result.warnings:
        reasons.append("has style warnings")
    return (not reasons), reasons


def next_slot(db: Session, channel: str, after: datetime) -> datetime:
    """Next free default slot: Discord one a day at 10:00, Telegram one a week
    (Thursday 18:00) in the display timezone, skipping taken days/weeks."""
    tz = config.settings.display_tz
    hour, minute = DEFAULT_SLOT.get(channel, (10, 0))
    local = after.replace(tzinfo=timezone.utc).astimezone(tz)
    taken = [d.scheduled_at for d in db.scalars(select(Delivery).where(
        Delivery.channel == channel, Delivery.status.in_(("scheduled", "retry_wait", "publishing", "published")),
        Delivery.scheduled_at >= after - timedelta(days=7)))]
    taken_local = [t.replace(tzinfo=timezone.utc).astimezone(tz) for t in taken]
    day = local.date() + timedelta(days=1)
    for _ in range(120):
        cand = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
        if channel == "telegram":
            if cand.weekday() != 3:  # Thursday
                day += timedelta(days=1)
                continue
            if any(t.isocalendar()[:2] == cand.isocalendar()[:2] for t in taken_local):
                day += timedelta(days=7)
                continue
        elif any(t.date() == cand.date() for t in taken_local):
            day += timedelta(days=1)
            continue
        return cand.astimezone(timezone.utc).replace(tzinfo=None)
    raise RuntimeError("no free slot")


def maybe_autopilot(db: Session, post: Post) -> bool:
    if not enabled(db) or post.current_revision_id is None:
        return False
    rev = db.get(Revision, post.current_revision_id)
    ok, _ = eligibility(db, post, rev)
    if not ok:
        return False
    from app import services  # local import: services imports this module
    services.approve(db, post, rev.id, by="autopilot")
    services.schedule(db, post, next_slot(db, post.channel, utcnow()))
    return True
