"""Rendering and checking a revision exactly as it will be sent."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import brand, config
from app.models import Post, Product, Revision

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
    )
