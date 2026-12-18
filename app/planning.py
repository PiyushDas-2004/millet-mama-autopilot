"""Goals, pillar mix and campaign planning (company_profile.md goals 1-4)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config
from app.models import Delivery, Pillar, Post, Topic
from app.timeutil import local_today, to_local, week_bounds_utc

COUNTED = ("scheduled", "retry_wait", "publishing", "published", "due_manual", "needs_review")

# Goal 1: 4 Instagram + 3 LinkedIn a week, a newsletter every two weeks.
# Telegram is capped by the brand guide (WhatsApp/Telegram at most once a week).
GOALS = [
    {"channel": "instagram", "label": "Instagram posts", "target": 4, "period": "week", "kind": "min"},
    {"channel": "linkedin", "label": "LinkedIn founder posts", "target": 3, "period": "week", "kind": "min"},
    {"channel": "email", "label": "Newsletter", "target": 1, "period": "fortnight", "kind": "min"},
    {"channel": "telegram", "label": "Telegram broadcast", "target": 1, "period": "week", "kind": "max"},
]

# Map the pillar file's "best channels" onto the channels this app supports.
PILLAR_CHANNELS = {
    "Millet 101": ["instagram", "linkedin", "email"],
    "Snack moments": ["instagram", "telegram", "discord"],
    "Behind the scenes": ["instagram", "linkedin", "discord"],
    "Founder journey": ["linkedin"],
    "Offers and launches": ["telegram", "email", "instagram"],
}


def goal_status(db: Session, now_utc: datetime) -> list[dict]:
    wk_start, wk_end = week_bounds_utc(now_utc)
    # Fortnight = this week and the previous one, so a newsletter sent last
    # week still counts.
    fn_start = wk_start - timedelta(days=7)
    out = []
    for g in GOALS:
        start = wk_start if g["period"] == "week" else fn_start
        n = len(db.scalars(select(Delivery.id).where(
            Delivery.channel == g["channel"], Delivery.status.in_(COUNTED),
            Delivery.scheduled_at >= start, Delivery.scheduled_at < wk_end)).all())
        ok = n >= g["target"] if g["kind"] == "min" else n <= g["target"]
        out.append({**g, "count": n, "ok": ok,
                    "period_label": "this week" if g["period"] == "week" else "last 2 weeks"})
    return out


def largest_remainder(total: int, shares: dict[str, int]) -> dict[str, int]:
    """Split `total` posts across pillars by percentage without losing any to rounding."""
    raw = {k: total * v / 100 for k, v in shares.items()}
    base = {k: int(x) for k, x in raw.items()}
    left = total - sum(base.values())
    for k in sorted(raw, key=lambda k: (raw[k] - base[k], shares[k]), reverse=True)[:left]:
        base[k] += 1
    return base


def pillar_mix(db: Session, start: datetime, end: datetime) -> dict:
    pillars = db.scalars(select(Pillar)).all()
    shares = {p.name: p.share_pct for p in pillars}
    rows = db.execute(select(Topic.pillar).join(Post, Post.topic_id == Topic.id).join(Delivery, Delivery.post_id == Post.id)
                      .where(Delivery.status.in_(COUNTED), Delivery.scheduled_at >= start, Delivery.scheduled_at < end)).all()
    counts = {p: 0 for p in shares}
    for (pillar,) in rows:
        counts[pillar] = counts.get(pillar, 0) + 1
    total = sum(counts.values())
    targets = largest_remainder(total, shares) if total else {p: 0 for p in shares}
    table = [{"pillar": p, "share": shares[p], "planned": counts[p], "target": targets[p],
              "gap": targets[p] - counts[p]} for p in shares]
    return {"total": total, "rows": table}


def suggest_topics(db: Session, start: datetime, end: datetime, k: int = 3) -> list[Topic]:
    """Unused seed topics from the pillars furthest below their share."""
    mix = pillar_mix(db, start, end)
    # With nothing planned, rank by target share; otherwise by shortfall
    # against the share of one more post.
    total = mix["total"] + 1
    need = {r["pillar"]: total * r["share"] / 100 - r["planned"] for r in mix["rows"]}
    used = {t for (t,) in db.execute(select(Post.topic_id)).all()}
    out = []
    for pillar in sorted(need, key=need.get, reverse=True):
        for t in db.scalars(select(Topic).where(Topic.pillar == pillar).order_by(Topic.id)):
            if t.id not in used and t not in out and not t.campaign:
                out.append(t)
                break
        if len(out) >= k:
            break
    return out


def next_launch_date(today: date | None = None) -> date:
    today = today or local_today()
    d = date(today.year, 1, 15)
    return d if d >= today else date(today.year + 1, 1, 15)


def _at(d: date, hour: int) -> datetime:
    loc = datetime(d.year, d.month, d.day, hour, 0, tzinfo=config.settings.display_tz)
    return loc.astimezone(timezone.utc).replace(tzinfo=None)


LAUNCH = "Ragi Choco launch"
LAUNCH_FACTS = ("Ragi Choco Cookies launch on 15 January. ₹199 for a 150 g pack. Dark chocolate, ragi flour, no maida. "
                "Sweetened with cane sugar.")


def create_launch_campaign(db: Session) -> list[Topic]:
    """Goal 3: a teaser, launch day and follow-up sequence for 15 January."""
    existing = db.scalars(select(Topic).where(Topic.campaign == LAUNCH).order_by(Topic.suggested_at)).all()
    if existing:
        return list(existing)
    day = next_launch_date()
    plan = [
        ("Sneak peek: Ragi Choco Cookies arrive on 15 January", "Offers and launches", day - timedelta(days=5), 18, LAUNCH_FACTS),
        ("Launch day: Ragi Choco Cookies are here", "Offers and launches", day, 10, LAUNCH_FACTS),
        ("How we tested the Ragi Choco Cookies recipe", "Behind the scenes", day + timedelta(days=3), 18,
         "Ragi Choco Cookies: dark chocolate, ragi flour, no maida. Ask Priya for any testing details; do not invent them."),
        ("What launching a new cookie taught me about our customers", "Founder journey", day + timedelta(days=7), 9,
         "Founder reflection after the 15 January launch. Lessons must come from Priya; leave placeholders for specifics."),
    ]
    topics = []
    for title, pillar, d, hour, notes in plan:
        t = Topic(title=title, pillar=pillar, notes=notes, product_sku="MM-RCC-05", source="user",
                  campaign=LAUNCH, suggested_at=_at(d, hour))
        db.add(t)
        topics.append(t)
    db.commit()
    return topics


def local_label(dt: datetime | None) -> str:
    loc = to_local(dt)
    return loc.strftime("%a %d %b, %I:%M %p") if loc else ""
