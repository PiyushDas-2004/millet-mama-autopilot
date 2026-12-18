"""Rendering and checking a revision exactly as it will be sent."""
from __future__ import annotations

import html

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import brand, config
from app.models import Post, Product, Revision, Subscriber

LINK_TOKEN = "{{link}}"


def tracked_url(post: Post) -> str:
    return f"{config.settings.public_base_url}/r/{post.link_code}"


def render(post: Post, body: str) -> str:
    """The approved text plus the post's tracked link. Deterministic, so the
    preview the founder approves is byte-for-byte what gets sent."""
    return body.replace(LINK_TOKEN, tracked_url(post)).strip()


def product_prices(db: Session) -> dict[str, int]:
    return {p.sku: p.price_inr for p in db.scalars(select(Product))}


def check_revision(db: Session, post: Post, rev: Revision) -> brand.CheckResult:
    topic = post.topic
    return brand.check(
        render(post, rev.body),
        post.channel,
        product_prices=product_prices(db),
        topic_product=topic.product_sku,
        founder_facts=topic.notes or "",
        uses_customer_content=rev.uses_customer_content,
        permission_ref=rev.permission_ref or "",
        subject=rev.subject or "",
    )


def unsubscribe_url(sub: Subscriber) -> str:
    return f"{config.settings.public_base_url}/unsubscribe/{sub.unsubscribe_token}"


def email_html(text: str, unsub: str) -> str:
    parts = []
    for para in text.split("\n\n"):
        esc = html.escape(para.strip()).replace("\n", "<br>")
        for word in para.split():
            if word.startswith(config.settings.public_base_url + "/r/"):
                url = html.escape(word.rstrip(".,!)"))
                esc = esc.replace(url, f'<a href="{url}">{url}</a>')
        if esc:
            parts.append(f'<p style="margin:0 0 14px">{esc}</p>')
    return (
        '<div style="font-family:Georgia,serif;font-size:16px;line-height:1.55;color:#2b2118;max-width:560px;margin:auto">'
        + "".join(parts)
        + f'<hr style="border:none;border-top:1px solid #e8dccb;margin:24px 0">'
        f'<p style="font-size:12px;color:#7a6a58">You are on the Millet Mama test list. '
        f'<a href="{html.escape(unsub)}">Unsubscribe</a></p></div>'
    )


def build_payload(db: Session, post: Post, rev: Revision) -> dict:
    text = render(post, rev.body)
    payload = {"text": text}
    if post.channel == "email":
        payload["subject"] = rev.subject.strip()
        subs = db.scalars(select(Subscriber).where(Subscriber.status == "subscribed").order_by(Subscriber.id)).all()
        payload["recipients"] = [{
            "subscriber_id": s.id, "email": s.email, "unsubscribe_url": unsubscribe_url(s),
            "text": f"{text}\n\n--\nYou are on the Millet Mama test list. Unsubscribe: {unsubscribe_url(s)}",
            "html": email_html(text, unsubscribe_url(s)),
        } for s in subs]
    return payload
