"""Load the supplied Millet Mama pack (data/) into the database. Idempotent."""
from __future__ import annotations

import csv
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CHANNELS, ChannelState, Pillar, Product, Topic

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

# Seed topics that name one product explicitly. Others stay product-agnostic;
# the founder can attach a product when generating.
TOPIC_PRODUCT = {
    "T24": "MM-RCC-05",  # Launching Ragi Choco Cookies
    "T26": "MM-JPF-02",  # Restock: Masala Jowar Puffs
    "T28": "MM-GFT-08",  # Gift box for Makar Sankranti
    "T08": "MM-KDS-07",  # Tiffin ideas kids actually finish
    "T30": "MM-RCH-01",  # Why we bake instead of fry (Ragi Chips are the baked SKU)
}


def _rows(name: str) -> list[dict]:
    with open(DATA_DIR / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def seed(db: Session) -> None:
    for r in _rows("products.csv"):
        if db.get(Product, r["sku"]) is None:
            db.add(Product(
                sku=r["sku"], name=r["name"], price_inr=int(r["price_inr"]),
                pack_size=r["pack_size"], key_facts=r["key_facts"],
                sweetened_with=r["sweetened_with"],
            ))
    for r in _rows("content_pillars.csv"):
        if db.get(Pillar, r["pillar"]) is None:
            db.add(Pillar(
                name=r["pillar"], description=r["description"],
                share_pct=int(r["share_of_posts"].rstrip("%")),
                best_channels=r["best_channels"],
            ))
    db.flush()
    existing = set(db.scalars(select(Topic.code).where(Topic.code.is_not(None))))
    for r in _rows("topics.csv"):
        if r["topic_id"] not in existing:
            db.add(Topic(
                code=r["topic_id"], pillar=r["pillar"], title=r["topic"],
                product_sku=TOPIC_PRODUCT.get(r["topic_id"]), source="seed",
            ))
    for ch in CHANNELS:
        if db.get(ChannelState, ch) is None:
            db.add(ChannelState(channel=ch))
    db.commit()


def brand_voice_text() -> str:
    return (DATA_DIR / "brand_voice.md").read_text(encoding="utf-8")


def company_profile_text() -> str:
    return (DATA_DIR / "company_profile.md").read_text(encoding="utf-8")
