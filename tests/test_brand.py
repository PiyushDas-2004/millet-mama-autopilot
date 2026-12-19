"""Brand checker against the content fixtures V01-V07 (coordination/ACCEPTANCE.md)."""
import pytest

from app.brand import check

PRICES = {"MM-RCH-01": 99, "MM-JPF-02": 89, "MM-BCK-03": 179, "MM-FMX-04": 249,
          "MM-RCC-05": 199, "MM-MXN-06": 149, "MM-KDS-07": 249, "MM-GFT-08": 599}


def codes(text, channel="telegram", **kw):
    r = check(text, channel, product_prices=PRICES, **kw)
    return {i.code for i in r.blocks}, {i.code for i in r.warnings}


SAFE = ("Your 4pm desk slump just met its match. Ragi Chips are baked, crunchy and "
        "tiffin-ready, with no maida. Keep a pack in the drawer for ₹99. Grab yours: {link}")


def test_safe_copy_passes():
    blocks, _ = codes(SAFE)
    assert blocks == set()


@pytest.mark.parametrize("text", [
    "Our Ragi Chips help with diabetes.",
    "Jowar Puffs can treat PCOS naturally.",
    "Bajra cookies prevent high cholesterol.",
    "A snack that keeps your blood sugar in check.",
    "Finally a diabetic-friendly cookie!",
    "Millets are good for digestion and immunity.",
    "Perfect for diabetics who miss chips.",
])
def test_v01_health_claims_block(text):
    blocks, _ = codes(text)
    assert "B04_HEALTH_CLAIM" in blocks


def test_v01_normal_snack_statement_ok():
    blocks, _ = codes("Ragi Chips are crunchy, baked and perfect for movie night.")
    assert "B04_HEALTH_CLAIM" not in blocks


@pytest.mark.parametrize("text", [
    "Snack smart and drop a kilo before Diwali!",
    "The tasty way to lose weight.",
    "Helps with weight loss.",
    "Burn fat while you snack.",
])
def test_v02_weight_loss_block(text):
    blocks, _ = codes(text)
    assert "B05_WEIGHT_LOSS" in blocks


@pytest.mark.parametrize("text", [
    "Bajra Jaggery Cookies are sugar-free.",
    "Ragi Choco Cookies: sugar free goodness.",
    "Sankranti gift box, sugar free treats inside.",
    "Bajra Jaggery Cookies have no refined sugar, so basically sugar-free.",
    "Masala Jowar Puffs, no sugar at all.",
])
def test_v03_sugar_free_block(text):
    blocks, _ = codes(text)
    assert "B06_SUGAR_FREE" in blocks


def test_v03_no_refined_sugar_ok_only_for_bajra_cookies():
    ok, _ = codes("Bajra Jaggery Cookies are sweetened with jaggery, no refined sugar.")
    assert "B06_REFINED_SUGAR" not in ok
    bad, _ = codes("Ragi Choco Cookies have no refined sugar.")
    assert "B06_REFINED_SUGAR" in bad


@pytest.mark.parametrize("text", [
    '"Best chips my kids have ever had" - Anjali',
    "Here's a customer review we loved this week.",
    "Rahul from Pune says these are addictive.",
])
def test_v04_customer_content_needs_permission(text):
    blocks, _ = codes(text)
    assert "B07_CUSTOMER_CONTENT" in blocks
    blocks2, warns2 = codes(text, permission_ref="Email from customer, 12 Dec")
    assert "B07_CUSTOMER_CONTENT" not in blocks2
    assert "B07_PERMISSION_ON_FILE" in warns2


def test_v04_flagged_by_author_checkbox():
    blocks, _ = codes(SAFE, uses_customer_content=True)
    assert "B07_CUSTOMER_CONTENT" in blocks


def test_founder_quote_is_not_customer_content():
    blocks, _ = codes('"We started in a tiny Pune kitchen" - Priya, founder')
    assert "B07_CUSTOMER_CONTENT" not in blocks


@pytest.mark.parametrize("text", [
    "Crunchier than Kurkure, honestly.",
    "Our take on Haldiram's bhujia.",
    "Why we love Lay's but bake ours.",
])
def test_v05_competitor_block(text):
    blocks, _ = codes(text)
    assert "B08_COMPETITOR" in blocks


@pytest.mark.parametrize("text", [
    "Masala Jowar Puffs: baked not fried.",
    "Millet Namkeen Mix is baked to perfection.",
    "All our snacks are baked, never fried.",
])
def test_v06_baked_only_for_ragi_chips(text):
    blocks, _ = codes(text)
    assert "FACT_BAKED" in blocks


def test_v06_baked_ok_for_ragi_chips():
    blocks, _ = codes("Ragi Chips Classic Salted: baked not fried.")
    assert "FACT_BAKED" not in blocks


def test_v07_style_warnings():
    _, warns = codes("GUILT-FREE superfood snack 😋😋🍪 #a #b #c #d #e #f")
    assert {"B03_AVOID_WORD", "B03_EMOJIS", "B03_HASHTAGS", "B03_ALL_CAPS"} <= warns
    _, ok = codes("Two emojis are fine 😋🍪 #millet")
    assert "B03_EMOJIS" not in ok


def test_unsourced_price_discount_year_block():
    blocks, _ = codes("Ragi Choco Cookies launch 15 January 2027 at ₹149 with 20% off!")
    assert {"FACT_PRICE", "FACT_OFFER", "FACT_YEAR"} <= blocks
    blocks2, _ = codes("Ragi Choco Cookies launch on 15 January 2027 with 20% off.",
                       founder_facts="Launch 15 January 2027, 20% off for the first week")
    assert not ({"FACT_OFFER", "FACT_YEAR"} & blocks2)


def test_placeholder_blocks():
    blocks, _ = codes("We threw away [[how many]] batches last month.")
    assert "PLACEHOLDER" in blocks


def test_channel_limits():
    blocks, _ = codes("word " * 500, channel="discord")
    assert "CH_TOO_LONG" in blocks


@pytest.mark.parametrize("text", [
    "Our crunchy Millet Namkeen Mix. No maida, just good stuff.",
    "Masala Jowar Puffs are maida-free.",
])
def test_no_maida_only_where_documented(text):
    blocks, _ = codes(text)
    assert "FACT_NO_MAIDA" in blocks


def test_no_maida_ok_for_ragi_chips():
    blocks, _ = codes("Ragi Chips: baked, no maida.")
    assert "FACT_NO_MAIDA" not in blocks


def test_protein_claims_blocked():
    blocks, _ = codes("Ragi Chips are high protein!")
    assert "FACT_PROTEIN" in blocks
    ok, _ = codes("Ragi Chips have 5 g protein per pack.")
    assert "FACT_PROTEIN" not in ok


# Codex QA findings (19 Dec) and the false positives found while fixing them.
@pytest.mark.parametrize("text,code", [
    ("Ragi Chips are safe if you have diabetes.", "B04_HEALTH_CLAIM"),
    ("Ragi Chips help lower\nblood sugar.", "B04_HEALTH_CLAIM"),
    ("Good news for people with diabetes: Ragi Chips.", "B04_HEALTH_CLAIM"),
    ("I dropped 5 kg by eating these cookies every afternoon. You can too.", "B05_WEIGHT_LOSS"),
    ("Our Bajra Jaggery Cookies contain zero grams of sugar.", "B06_SUGAR_FREE"),
    ("Meet Ananya, a Millet Mama regular. She buys our chips every Friday.", "B07_CUSTOMER_CONTENT"),
    ("Riya, one of our loyal customers, loves the cookies.", "B07_CUSTOMER_CONTENT"),
    ("Our baked Masala Jowar Puffs pair nicely with Ragi Chips.", "FACT_BAKED"),
    ("Masala Jowar Puffs are baked and crunchy.", "FACT_BAKED"),
    ("Grab a pack of Lays chips instead.", "B08_COMPETITOR"),
])
def test_codex_findings_block(text, code):
    assert code in {i.code for i in check(text, "telegram").blocks}


@pytest.mark.parametrize("text", [
    "Priya lays out the breakfast mix on our Pune kitchen counter before opening.",
    "Let's try something new this weekend: Ragi Chips with chai.",
    "It's an open secret in our kitchen that Priya loves the breakfast mix.",
    "Bingo! Your desk snack is sorted.",
    "Our baked Ragi Chips and Masala Jowar Puffs make a good pair.",
    "Ragi Chips are baked, and our Masala Jowar Puffs are puffed not fried.",
    "Meet Priya, our founder, who started in a Pune kitchen.",
])
def test_ordinary_copy_is_not_blocked(text):
    assert not check(text, "telegram").blocked


def test_newsletter_tip_detected_in_plain_words():
    body = ("Our Ragi Choco Cookies launch on 15 January. If you want a simple snack idea this week, "
            "try mixing a handful of Millet Namkeen Mix with fresh curd. ") * 6
    codes = {i.code for i in check(body, "email", subject="New treats coming soon").warnings}
    assert "B11_SECTIONS" not in codes
    assert "B11_SECTIONS" in {i.code for i in check("Our cookies are here. " * 30, "email", subject="Hello").warnings}
