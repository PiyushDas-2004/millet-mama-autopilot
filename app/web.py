"""HTTP layer: the founder's pages, a JSON API, the scheduler tick and webhooks.

Every action endpoint accepts JSON (API clients, tests) or a form post (the
pages). Form posts redirect back with a flash message; JSON gets JSON.
"""
from __future__ import annotations

import calendar as cal
import hmac
import json
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from app import automation, config, db as dbmod, dispatcher, metrics, planning, services
from app.channels import PUBLISHERS
from app.channels import base as ch_base
from app.channels import telegram as tg
from app.content import check_revision, render, tracked_url
from app.db import get_db, utcnow
from app.models import (
    API_CHANNELS, CHANNEL_LABELS, CHANNELS, MANUAL_CHANNELS, Alert, ChannelState, Delivery, LinkClick,
    MetricSnapshot, Pillar, Post, Product, Revision, Setting, Subscriber, TelegramChannelPost, Topic, WebhookEvent,
)
from app.seed import seed
from app.timeutil import fmt, local_input_to_utc, local_today, to_local

log = logging.getLogger("web")
BASE = Path(__file__).resolve().parent

@asynccontextmanager
async def lifespan(_app: FastAPI):
    dbmod.create_all()
    with dbmod.session_scope() as s:
        seed(s)
    yield


app = FastAPI(title="Millet Mama marketing autopilot", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=config.settings.session_secret, same_site="lax",
                   https_only=config.settings.public_base_url.startswith("https"), max_age=14 * 24 * 3600)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")

STATUS_LABELS = {
    "draft": "Draft", "approved": "Approved", "scheduled": "Scheduled", "retry_wait": "Retrying",
    "publishing": "Publishing", "published": "Published", "failed": "Failed", "blocked": "Blocked",
    "needs_review": "Check needed", "missed": "Missed", "cancelled": "Cancelled", "due_manual": "Post it now",
}
templates.env.filters["fmt"] = fmt
templates.env.filters["isotime"] = lambda v: fmt(datetime.fromisoformat(v)) if v else ""
templates.env.filters["first_sentence"] = lambda t: (t or "").split(". ")[0].rstrip(".") + "." if t else ""
templates.env.globals.update(CHANNEL_LABELS=CHANNEL_LABELS, STATUS_LABELS=STATUS_LABELS,
                             API_CHANNELS=API_CHANNELS, MANUAL_CHANNELS=MANUAL_CHANNELS)


# ------------------------------------------------------------------ auth ---
class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
def _login_redirect(request: Request, exc: LoginRequired):  # noqa: ARG001
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "login required"}, status_code=401)
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


def _password_ok(given: str) -> bool:
    expected = config.settings.app_password
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


def require_user(request: Request) -> str:
    if request.session.get("user"):
        return request.session["user"]
    key = request.headers.get("x-api-key", "")
    if key and _password_ok(key):
        return "api"
    raise LoginRequired()


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    return templates.TemplateResponse(request, "login.html", {"next": next, "error": None})


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    nxt = str(form.get("next") or "/")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    if _password_ok(str(form.get("password", ""))):
        request.session["user"] = "founder"
        return RedirectResponse(nxt, status_code=303)
    return templates.TemplateResponse(request, "login.html", {"next": nxt, "error": "Wrong password."}, status_code=401)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# --------------------------------------------------------------- helpers ---
async def _payload(request: Request) -> tuple[dict, bool]:
    """(data, is_form). Accepts JSON or a form post."""
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        try:
            return dict(await request.json()), False
        except (ValueError, TypeError):
            raise HTTPException(400, "Invalid JSON")
    form = await request.form()
    data: dict = {}
    for k, v in form.multi_items():
        data.setdefault(k, []).append(v)
    return {k: (v if len(v) > 1 or k == "channels" else v[0]) for k, v in data.items()}, True


def _flash(request: Request, kind: str, msg: str) -> None:
    request.session.setdefault("flash", []).append({"kind": kind, "msg": msg})


def _done(request: Request, is_form: bool, data: dict, result: dict, msg: str, back: str):
    if is_form:
        _flash(request, "ok", msg)
        return RedirectResponse(str(data.get("next") or back), status_code=303)
    return JSONResponse(result)


def _fail(request: Request, is_form: bool, data: dict, err: services.WorkflowError, back: str):
    if is_form:
        _flash(request, "error", str(err))
        if err.code == "weekly_cap":
            request.session["cap_prompt"] = data.get("post_id") or True
        return RedirectResponse(str(data.get("next") or back), status_code=303)
    return JSONResponse({"error": str(err), "code": err.code}, status_code=409 if err.code != "invalid" else 400)


def _ctx(request: Request, db: Session, **kw) -> dict:
    flashes = request.session.pop("flash", [])
    open_alerts = db.scalars(select(Alert).where(Alert.resolved_at.is_(None)).order_by(Alert.created_at.desc())).all()
    return {"flashes": flashes, "open_alerts": open_alerts, "now_local": to_local(utcnow()),
            "tz_name": config.settings.display_tz_name, **kw}


def _get_post(db: Session, post_id: int) -> Post:
    p = db.get(Post, post_id)
    if p is None:
        raise HTTPException(404, "Post not found")
    return p


def _delivery_json(d: Delivery | None) -> dict | None:
    if d is None:
        return None
    return {"id": d.id, "channel": d.channel, "status": d.status, "scheduled_at": d.scheduled_at.isoformat() + "Z",
            "attempts": d.attempts, "published_at": d.published_at.isoformat() + "Z" if d.published_at else None,
            "provider_message_id": d.provider_message_id, "provider_url": d.provider_url,
            "error_kind": d.error_kind, "error_message": d.error_message, "revision_id": d.revision_id}


def _post_json(db: Session, p: Post) -> dict:
    rev = db.get(Revision, p.current_revision_id) if p.current_revision_id else None
    check = check_revision(db, p, rev).as_dict() if rev else None
    return {"id": p.id, "topic_id": p.topic_id, "channel": p.channel, "status": p.status,
            "approved_revision_id": p.approved_revision_id, "approved_by": p.approved_by,
            "generation_error": p.generation_error,
            "current_revision": {"id": rev.id, "number": rev.number, "subject": rev.subject, "body": rev.body,
                                 "visual_idea": rev.visual_idea, "source": rev.source, "ai_risk": rev.ai_risk,
                                 "rendered": render(p, rev.body)} if rev else None,
            "check": check, "delivery": _delivery_json(p.delivery), "tracked_link": tracked_url(p)}


def _parse_when(value: str) -> datetime:
    value = (value or "").strip()
    if not value:
        raise services.WorkflowError("Pick a date and time.")
    try:
        if value.endswith("Z") or "+" in value[10:]:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
        return local_input_to_utc(value)
    except ValueError:
        raise services.WorkflowError("That date and time could not be read.")


# ---------------------------------------------------------------- public ---
@app.get("/healthz")
def healthz(db: Session = Depends(get_db)):
    """Public health check. Shows whether the external cron is reaching the
    scheduler: last_tick_seconds_ago should stay under ~60."""
    db.execute(select(1))
    now = utcnow()
    last = db.get(Setting, "last_tick_at")
    ago = int((now - datetime.fromisoformat(last.value)).total_seconds()) if last and last.value else None
    return {"ok": True, "time": now.isoformat() + "Z",
            "last_tick_at": (last.value + "Z") if last and last.value else None,
            "last_tick_seconds_ago": ago, "scheduler": "running" if ago is not None and ago < 180 else "idle"}


@app.get("/r/{code}")
def tracked_redirect(code: str, request: Request, db: Session = Depends(get_db)):
    post = db.scalars(select(Post).where(Post.link_code == code)).first()
    if post is None:
        return RedirectResponse("/shop", status_code=302)
    if not metrics.is_bot(request.headers.get("user-agent", "")):
        db.add(LinkClick(post_id=post.id))
        db.commit()
    return RedirectResponse(post.link_target or "/shop", status_code=302)


@app.get("/shop", response_class=HTMLResponse)
def shop(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "shop.html", {"products": db.scalars(select(Product).order_by(Product.sku)).all()})


@app.get("/unsubscribe/{token}", response_class=HTMLResponse)
def unsubscribe_page(token: str, request: Request):
    """Opening the link only asks. Mail scanners open links in emails on their
    own, so a GET must never unsubscribe anyone."""
    return templates.TemplateResponse(request, "message.html", {
        "title": "Unsubscribe from the newsletter?", "body": "You'll stop getting the Millet Mama test newsletter.",
        "action": f"/unsubscribe/{token}", "button": "Unsubscribe"})


@app.post("/unsubscribe/{token}", response_class=HTMLResponse)
def unsubscribe(token: str, request: Request, db: Session = Depends(get_db)):
    """The confirm button, and RFC 8058 one-click (List-Unsubscribe-Post) from mail apps."""
    sub = db.scalars(select(Subscriber).where(Subscriber.unsubscribe_token == token)).first()
    if sub:
        sub.status = "unsubscribed"
        db.commit()
    return templates.TemplateResponse(request, "message.html", {
        "title": "You're unsubscribed", "body": "You won't get the Millet Mama test newsletter any more."})


@app.api_route("/internal/tick", methods=["GET", "POST"])
def tick(request: Request, db: Session = Depends(get_db)):
    secret = config.settings.tick_secret
    if not secret or not hmac.compare_digest(request.headers.get("x-tick-secret", ""), secret):
        raise HTTPException(403, "bad tick secret")
    return {"ok": True, **dispatcher.tick(db)}


@app.post("/webhooks/telegram/{path_secret}")
async def telegram_webhook(path_secret: str, request: Request, db: Session = Depends(get_db)):
    s = config.settings
    header = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not s.telegram_webhook_secret or not hmac.compare_digest(path_secret, s.telegram_webhook_secret) \
            or not hmac.compare_digest(header, s.telegram_webhook_secret):
        raise HTTPException(403, "bad secret")
    update = await request.json()
    uid = f"tg:{update.get('update_id')}"
    if db.get(WebhookEvent, uid):
        return {"ok": True, "duplicate": True}
    db.add(WebhookEvent(id=uid))
    post = update.get("channel_post")
    if post and post.get("text"):
        chat_id = str(post["chat"]["id"])
        if not db.scalars(select(TelegramChannelPost).where(TelegramChannelPost.chat_id == chat_id,
                                                           TelegramChannelPost.message_id == post["message_id"])).first():
            db.add(TelegramChannelPost(chat_id=chat_id, message_id=post["message_id"], text_hash=ch_base.text_hash(post["text"]),
                                       posted_at=datetime.fromtimestamp(post["date"], timezone.utc).replace(tzinfo=None)))
    rc = update.get("message_reaction_count")
    if rc:
        d = db.scalars(select(Delivery).where(Delivery.channel == "telegram",
                                              Delivery.provider_message_id == str(rc["message_id"]))).first()
        if d:
            total = sum(int(r.get("total_count", 0)) for r in rc.get("reactions", []))
            db.add(MetricSnapshot(delivery_id=d.id, metric="reactions", value=total, source="telegram_webhook"))
    db.commit()
    return {"ok": True}


# ----------------------------------------------------------------- pages ---
def _deliveries_between(db: Session, start: datetime, end: datetime) -> list[Delivery]:
    return db.scalars(select(Delivery).where(Delivery.scheduled_at >= start, Delivery.scheduled_at < end,
                                             Delivery.status != "cancelled").order_by(Delivery.scheduled_at)).all()


@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    now = utcnow()
    attention = db.scalars(select(Delivery).where(Delivery.status.in_(
        ("failed", "blocked", "needs_review", "missed", "due_manual"))).order_by(Delivery.scheduled_at)).all()
    to_review = db.scalars(select(Post).where(Post.status == "draft", Post.current_revision_id.is_not(None))
                           .order_by(Post.created_at.desc()).limit(10)).all()
    upcoming = db.scalars(select(Delivery).where(Delivery.status.in_(("scheduled", "retry_wait")),
                                                 Delivery.scheduled_at >= now - timedelta(hours=1))
                          .order_by(Delivery.scheduled_at).limit(8)).all()
    month_start = datetime(now.year, now.month, 1)
    suggestions = planning.suggest_topics(db, month_start, month_start + timedelta(days=32))
    week_ago, week_ahead = now - timedelta(days=7), now + timedelta(days=7)
    stats = {
        "scheduled": db.scalar(select(func.count(Delivery.id)).where(
            Delivery.status.in_(("scheduled", "retry_wait", "due_manual")), Delivery.scheduled_at <= week_ahead)) or 0,
        "published": db.scalar(select(func.count(Delivery.id)).where(
            Delivery.status == "published", Delivery.published_at >= week_ago)) or 0,
        "attention": len(attention),
        "clicks": db.scalar(select(func.count(LinkClick.id)).where(LinkClick.clicked_at >= week_ago)) or 0,
        "drafts": db.scalar(select(func.count(Post.id)).where(Post.status == "draft", Post.current_revision_id.is_not(None))) or 0,
    }
    hour = to_local(now).hour
    greeting = "Good morning" if hour < 12 else ("Good afternoon" if hour < 17 else "Good evening")
    return templates.TemplateResponse(request, "home.html", _ctx(
        request, db, attention=attention, to_review=to_review, upcoming=upcoming, stats=stats, greeting=greeting,
        goals=planning.goal_status(db, now), suggestions=suggestions,
        pillars=db.scalars(select(Pillar)).all(), products=db.scalars(select(Product)).all()))


@app.get("/calendar", response_class=HTMLResponse)
def calendar_page(request: Request, view: str = "month", d: str = "", channel: str = "",
                  db: Session = Depends(get_db), user: str = Depends(require_user)):
    try:
        anchor = date.fromisoformat(d) if d else local_today()
    except ValueError:
        anchor = local_today()
    tz = config.settings.display_tz
    if view == "week":
        first = anchor - timedelta(days=anchor.weekday())
        days = [first + timedelta(days=i) for i in range(7)]
        prev_d, next_d = first - timedelta(days=7), first + timedelta(days=7)
    else:
        view = "month"
        first_of_month = anchor.replace(day=1)
        grid_start = first_of_month - timedelta(days=first_of_month.weekday())
        last = first_of_month.replace(day=cal.monthrange(anchor.year, anchor.month)[1])
        grid_end = last + timedelta(days=6 - last.weekday())
        days = [grid_start + timedelta(days=i) for i in range((grid_end - grid_start).days + 1)]
        prev_d = (first_of_month - timedelta(days=1)).replace(day=1)
        next_d = last + timedelta(days=1)
    start = datetime(days[0].year, days[0].month, days[0].day, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    end_day = days[-1] + timedelta(days=1)
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    items = _deliveries_between(db, start, end)
    if channel in CHANNELS:
        items = [i for i in items if i.channel == channel]
    by_day: dict[date, list] = {day: [] for day in days}
    for i in items:
        by_day.setdefault(to_local(i.scheduled_at).date(), []).append(i)
    if view == "month":
        m_start = datetime(anchor.year, anchor.month, 1, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
        m_end = datetime(next_d.year, next_d.month, 1, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    else:
        m_start, m_end = start, end
    return templates.TemplateResponse(request, "calendar.html", _ctx(
        request, db, pillars=db.scalars(select(Pillar)).all(), products=db.scalars(select(Product).order_by(Product.sku)).all(), view=view, anchor=anchor, days=days, by_day=by_day, prev_d=prev_d, next_d=next_d,
        today=local_today(), channel=channel, mix=planning.pillar_mix(db, m_start, m_end),
        title=anchor.strftime("%B %Y") if view == "month" else f"Week of {days[0]:%d %b %Y}"))


@app.get("/topics", response_class=HTMLResponse)
def topics_page(request: Request, pillar: str = "", q: str = "", db: Session = Depends(get_db), user: str = Depends(require_user)):
    qry = select(Topic).order_by(Topic.source.desc(), Topic.id.desc())
    if pillar:
        qry = qry.where(Topic.pillar == pillar)
    if q:
        qry = qry.where(Topic.title.ilike(f"%{q}%"))
    return templates.TemplateResponse(request, "topics.html", _ctx(
        request, db, topics=db.scalars(qry).all(), pillars=db.scalars(select(Pillar)).all(),
        products=db.scalars(select(Product).order_by(Product.sku)).all(), pillar=pillar, q=q,
        launch=db.scalars(select(Topic).where(Topic.campaign == planning.LAUNCH).order_by(Topic.suggested_at)).all()))


@app.get("/topics/{topic_id}", response_class=HTMLResponse)
def topic_page(topic_id: int, request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    t = db.get(Topic, topic_id)
    if t is None:
        raise HTTPException(404, "Topic not found")
    cards = []
    for p in t.posts:
        rev = db.get(Revision, p.current_revision_id) if p.current_revision_id else None
        cards.append({"post": p, "rev": rev, "check": check_revision(db, p, rev) if rev else None,
                      "rendered": render(p, rev.body) if rev else "", "d": p.delivery,
                      "auto": automation.eligibility(db, p, rev) if rev else None,
                      "attempts": p.delivery.attempt_log if p.delivery else [],
                      "perf": metrics.for_delivery(db, p.delivery) if p.delivery and p.delivery.status == "published" else None})
    suggested = to_local(t.suggested_at).strftime("%Y-%m-%dT%H:%M") if t.suggested_at else ""
    # The two real publishing channels by default, plus the pillar's hand-posted ones.
    default_channels = ["telegram", "email"] + [c for c in planning.PILLAR_CHANNELS.get(t.pillar, []) if c in MANUAL_CHANNELS]
    cap_prompt = request.session.pop("cap_prompt", None)
    return templates.TemplateResponse(request, "topic.html", _ctx(
        request, db, t=t, cards=cards, pillar=db.get(Pillar, t.pillar), suggested=suggested,
        default_channels=default_channels, cap_prompt=cap_prompt,
        in10=(to_local(utcnow()) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M"),
        product=db.get(Product, t.product_sku) if t.product_sku else None))


@app.get("/activity", response_class=HTMLResponse)
def activity_page(request: Request, status: str = "", db: Session = Depends(get_db), user: str = Depends(require_user)):
    qry = select(Delivery).order_by(Delivery.scheduled_at.desc()).limit(200)
    if status:
        qry = qry.where(Delivery.status == status)
    alerts = db.scalars(select(Alert).order_by(Alert.created_at.desc()).limit(50)).all()
    return templates.TemplateResponse(request, "activity.html", _ctx(
        request, db, deliveries=db.scalars(qry).all(), status=status, alerts=alerts))


@app.get("/performance", response_class=HTMLResponse)
def performance_page(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    rows = []
    for d in db.scalars(select(Delivery).where(Delivery.status == "published").order_by(Delivery.published_at.desc()).limit(200)):
        rows.append({"d": d, "m": metrics.for_delivery(db, d)})
    ranked = sorted([r for r in rows if r["m"]["score"] is not None], key=lambda r: r["m"]["score"], reverse=True)
    by_pillar: dict[str, dict] = {}
    for r in rows:
        b = by_pillar.setdefault(r["d"].post.topic.pillar, {"posts": 0, "clicks": 0})
        b["posts"] += 1
        b["clicks"] += r["m"]["clicks"] or 0
    return templates.TemplateResponse(request, "performance.html", _ctx(
        request, db, rows=rows, top=ranked[:5], by_pillar=by_pillar))


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    states = {c: db.get(ChannelState, c) for c in API_CHANNELS}
    configured = {c: PUBLISHERS[c].configured() for c in API_CHANNELS}
    return templates.TemplateResponse(request, "settings.html", _ctx(
        request, db, states=states, configured=configured, autopilot=automation.enabled(db),
        subscribers=db.scalars(select(Subscriber).order_by(Subscriber.id)).all(),
        last_tick=db.get(Setting, "last_tick_at"), alert_email=config.settings.alert_email,
        llm=f"{config.settings.llm_provider} ({config.settings.ollama_model if config.settings.llm_provider == 'ollama' else config.settings.llm_model})",
        webhook_url=f"{config.settings.public_base_url}/webhooks/telegram/<secret>"))


# ------------------------------------------------------------------- API ---
@app.get("/api/topics")
def api_topics(db: Session = Depends(get_db), user: str = Depends(require_user)):
    return [{"id": t.id, "code": t.code, "title": t.title, "pillar": t.pillar, "product_sku": t.product_sku,
             "source": t.source, "posts": [p.id for p in t.posts]} for t in db.scalars(select(Topic).order_by(Topic.id))]


@app.post("/api/topics")
async def api_create_topic(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    try:
        t = services.create_topic(db, str(data.get("title", "")), str(data.get("pillar", "")),
                                  str(data.get("notes", "")), str(data.get("product_sku") or "") or None)
    except services.WorkflowError as e:
        return _fail(request, is_form, data, e, "/topics")
    if is_form:
        _flash(request, "ok", "Topic added. Pick channels and generate drafts.")
        return RedirectResponse(f"/topics/{t.id}", status_code=303)
    return JSONResponse({"id": t.id, "title": t.title}, status_code=201)


@app.post("/api/topics/{topic_id}/generate")
async def api_generate(topic_id: int, request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    t = db.get(Topic, topic_id)
    if t is None:
        raise HTTPException(404, "Topic not found")
    chans = data.get("channels") or []
    if isinstance(chans, str):
        chans = [chans]
    try:
        # The model call can take seconds (Gemini) or minutes (local model):
        # run it off the event loop so the scheduler tick is never blocked.
        posts = await run_in_threadpool(services.generate, db, t, list(chans))
    except services.WorkflowError as e:
        return _fail(request, is_form, data, e, f"/topics/{topic_id}")
    errors = [f"{CHANNEL_LABELS[p.channel]}: {p.generation_error}" for p in posts if p.generation_error]
    if is_form:
        if errors:
            _flash(request, "error", "Some drafts failed. " + " ".join(errors))
        auto = [p for p in posts if p.approved_by == "autopilot"]
        _flash(request, "ok", f"{len(posts) - len(errors)} draft(s) ready to review."
               + (f" Autopilot approved and scheduled {len(auto)} low-risk post(s)." if auto else ""))
        return RedirectResponse(f"/topics/{topic_id}", status_code=303)
    return JSONResponse({"posts": [_post_json(db, p) for p in posts]})


@app.get("/api/posts/{post_id}")
def api_post(post_id: int, db: Session = Depends(get_db), user: str = Depends(require_user)):
    return _post_json(db, _get_post(db, post_id))


@app.post("/api/posts/{post_id}/revisions")
async def api_edit(post_id: int, request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    p = _get_post(db, post_id)
    back = f"/topics/{p.topic_id}#post-{p.id}"
    try:
        services.save_edit(db, p, str(data.get("body", "")),
                           uses_customer_content=str(data.get("uses_customer_content", "")).lower() in ("1", "true", "on", "yes"),
                           permission_ref=str(data.get("permission_ref", "")),
                           subject=data.get("subject"), visual_idea=data.get("visual_idea"))
    except services.WorkflowError as e:
        return _fail(request, is_form, data, e, back)
    return _done(request, is_form, data, _post_json(db, p), "Saved as a new version.", back)


@app.post("/api/posts/{post_id}/approve")
async def api_approve(post_id: int, request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    p = _get_post(db, post_id)
    back = f"/topics/{p.topic_id}#post-{p.id}"
    try:
        services.approve(db, p, int(data.get("revision_id") or 0))
    except (services.WorkflowError, ValueError) as e:
        return _fail(request, is_form, data, e if isinstance(e, services.WorkflowError) else services.WorkflowError(str(e)), back)
    return _done(request, is_form, data, _post_json(db, p), "Approved this exact version.", back)


@app.post("/api/posts/{post_id}/schedule")
async def api_schedule(post_id: int, request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    p = _get_post(db, post_id)
    back = f"/topics/{p.topic_id}#post-{p.id}"
    data["post_id"] = p.id
    try:
        when = utcnow() if str(data.get("now", "")) in ("1", "true", "on") else _parse_when(str(data.get("at", "")))
        d = services.schedule(db, p, when, override_cap=str(data.get("override_cap", "")).lower() in ("1", "true", "on"))
    except services.WorkflowError as e:
        return _fail(request, is_form, data, e, back)
    return _done(request, is_form, data, _post_json(db, p),
                 f"Scheduled for {fmt(d.scheduled_at)} ({config.settings.display_tz_name}). It will go out even if you close the browser.", back)


@app.post("/api/posts/{post_id}/cancel")
async def api_cancel(post_id: int, request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    p = _get_post(db, post_id)
    back = f"/topics/{p.topic_id}#post-{p.id}"
    try:
        services.cancel(db, p)
    except services.WorkflowError as e:
        return _fail(request, is_form, data, e, back)
    return _done(request, is_form, data, _post_json(db, p), "Cancelled. Nothing will be sent.", back)


def _delivery_or_404(db: Session, delivery_id: int) -> Delivery:
    d = db.get(Delivery, delivery_id)
    if d is None:
        raise HTTPException(404, "Delivery not found")
    return d


@app.post("/api/deliveries/{delivery_id}/{action}")
async def api_delivery_action(delivery_id: int, action: str, request: Request, db: Session = Depends(get_db),
                              user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    d = _delivery_or_404(db, delivery_id)
    back = f"/topics/{d.post.topic_id}#post-{d.post_id}"
    try:
        if action == "retry":
            services.retry(db, d)
            msg = "Queued for another try within a minute."
        elif action == "mark-live":
            services.mark_live(db, d, str(data.get("url", "")))
            msg = "Marked as live."
        elif action == "mark-posted":
            services.mark_posted(db, d, str(data.get("url", "")))
            msg = "Marked as posted."
        else:
            raise HTTPException(404, "Unknown action")
    except services.WorkflowError as e:
        return _fail(request, is_form, data, e, back)
    return _done(request, is_form, data, _delivery_json(d), msg, back)


@app.get("/api/calendar")
def api_calendar(start: str = "", end: str = "", db: Session = Depends(get_db), user: str = Depends(require_user)):
    """Deliveries between start and end (local times or ISO with Z). Defaults to the current local month."""
    if start and end:
        s, e = _parse_when(start), _parse_when(end)
    else:
        today = to_local(utcnow()).date()
        first = today.replace(day=1)
        nxt = (first.replace(year=first.year + 1, month=1) if first.month == 12 else first.replace(month=first.month + 1))
        s, e = local_input_to_utc(f"{first}T00:00"), local_input_to_utc(f"{nxt}T00:00")
    return [{**_delivery_json(d), "topic": d.post.topic.title, "pillar": d.post.topic.pillar,
             "local_time": fmt(d.scheduled_at)} for d in _deliveries_between(db, s, e)]


@app.get("/api/performance")
def api_performance(db: Session = Depends(get_db), user: str = Depends(require_user)):
    out = []
    for d in db.scalars(select(Delivery).where(Delivery.status == "published").order_by(Delivery.published_at.desc())):
        m = metrics.for_delivery(db, d)
        m.pop("reactions_at", None)
        if m.get("email"):
            m["email"].pop("at", None)
        out.append({"delivery": _delivery_json(d), "topic": d.post.topic.title, "metrics": m})
    return out


@app.get("/api/alerts")
def api_alerts(db: Session = Depends(get_db), user: str = Depends(require_user)):
    return [{"id": a.id, "level": a.level, "channel": a.channel, "delivery_id": a.delivery_id, "message": a.message,
             "created_at": a.created_at.isoformat() + "Z", "resolved": a.resolved_at is not None}
            for a in db.scalars(select(Alert).order_by(Alert.created_at.desc()).limit(100))]


@app.post("/api/alerts/{alert_id}/dismiss")
async def api_dismiss(alert_id: int, request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    a = db.get(Alert, alert_id)
    if a and a.resolved_at is None:
        a.resolved_at = utcnow()
        db.commit()
    return _done(request, is_form, data, {"ok": True}, "Dismissed.", "/")


@app.post("/api/settings/check-connections")
async def api_check(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    out = {}
    for c in API_CHANNELS:
        res = PUBLISHERS[c].check_connection()
        dispatcher.set_channel_state(db, c, res.status, res.detail)
        out[c] = {"ok": res.ok, "status": res.status, "detail": res.detail}
    db.commit()
    return _done(request, is_form, data, out, "Checked all channel connections.", "/settings")


@app.post("/api/settings/telegram-webhook")
async def api_tg_webhook(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    s = config.settings
    ok, desc = tg.register_webhook(f"{s.public_base_url}/webhooks/telegram/{s.telegram_webhook_secret}", s.telegram_webhook_secret)
    if not ok:
        return _fail(request, is_form, data, services.WorkflowError(f"Telegram refused the webhook: {desc}"), "/settings")
    return _done(request, is_form, data, {"ok": True}, "Telegram webhook registered: reactions and channel posts will flow in.", "/settings")


@app.post("/api/settings/autopilot")
async def api_autopilot(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    on = str(data.get("enabled", "")).lower() in ("1", "true", "on")
    automation.set_enabled(db, on)
    return _done(request, is_form, data, {"enabled": on}, f"Autopilot {'on' if on else 'off'}.", "/settings")


@app.post("/api/subscribers")
async def api_add_sub(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    try:
        sub = services.add_subscriber(db, str(data.get("email", "")), str(data.get("name", "")))
    except services.WorkflowError as e:
        return _fail(request, is_form, data, e, "/settings")
    return _done(request, is_form, data, {"id": sub.id, "email": sub.email}, f"{sub.email} is on the test list.", "/settings")


@app.post("/api/subscribers/{sub_id}/remove")
async def api_remove_sub(sub_id: int, request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    sub = db.get(Subscriber, sub_id)
    if sub:
        sub.status = "unsubscribed"
        db.commit()
    return _done(request, is_form, data, {"ok": True}, "Removed from the list.", "/settings")


@app.post("/api/campaigns/launch")
async def api_launch(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    data, is_form = await _payload(request)
    topics = planning.create_launch_campaign(db)
    return _done(request, is_form, data, {"topics": [t.id for t in topics]},
                 "Ragi Choco launch plan created: 4 topics with suggested dates. Open each to generate drafts.", "/topics")


@app.post("/api/tick-now")
async def api_tick_now(request: Request, db: Session = Depends(get_db), user: str = Depends(require_user)):
    """Run the scheduler once from the UI (useful for 'Send now' demos)."""
    data, is_form = await _payload(request)
    summary = await run_in_threadpool(dispatcher.tick, db)
    return _done(request, is_form, data, summary, f"Scheduler ran: {summary['published']} published, {summary['failed']} failed.",
                 str(data.get("next") or "/"))
