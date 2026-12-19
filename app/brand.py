"""Deterministic brand and channel checks.

The LLM is told the rules, but the LLM is not the guard. Every revision is
checked here when it is saved, approved, and again right before it is sent.
Anything with severity "block" can never reach a provider API.

Rule sources: data/brand_voice.md (hard rules, avoided words, channel notes)
and data/products.csv (product facts). Codes map to coordination/REQUIREMENTS.md.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

BLOCK = "block"
WARN = "warn"

# Provider limits (official docs) and our editorial targets per channel.
CHANNEL_RULES = {
    "telegram": {"max_chars": 4096, "words": (15, 80), "max_hashtags": 3, "hinglish": True},
    "discord": {"max_chars": 2000, "words": (40, 150), "max_hashtags": 2, "hinglish": False},
    # brand_voice.md: one main story, one product highlight, one recipe or tip.
    "email": {"max_chars": 20000, "words": (120, 450), "max_hashtags": 0, "hinglish": False},
    # brand_voice.md: founder's voice, first person, 120-250 words (inclusive).
    "linkedin": {"max_chars": 3000, "words": (120, 250), "max_hashtags": 3, "hinglish": False},
    # brand_voice.md: caption under 150 words, 3-5 hashtags, soft CTA at the end.
    "instagram": {"max_chars": 2200, "words": (20, 149), "max_hashtags": 5, "min_hashtags": 3, "hinglish": True},
}
HINGLISH = re.compile(r"\b(?:ka|ki|hai|hain|yaar|kya|nahi|bhi|toh|mein|accha|achha|chalo|kuch|abhi|sabse|bas|ekdum)\b", re.I)
FIRST_PERSON = re.compile(r"\b(?:I|I'm|I’ve|I've|my|me)\b")

# How each product is usually written in copy.
PRODUCT_ALIASES: dict[str, list[str]] = {
    "MM-RCH-01": ["ragi chips"],
    "MM-JPF-02": ["jowar puffs", "masala jowar"],
    "MM-BCK-03": ["bajra jaggery cookies", "jaggery cookies", "bajra cookies"],
    "MM-FMX-04": ["breakfast mix", "foxtail millet breakfast", "foxtail mix"],
    "MM-RCC-05": ["ragi choco", "choco cookies", "chocolate cookies", "choco cookie"],
    "MM-MXN-06": ["namkeen"],
    "MM-KDS-07": ["kids tiffin pack", "tiffin pack"],
    "MM-GFT-08": ["gift box", "sankranti box"],
}
SKU_NAMES = {"MM-RCH-01": "Ragi Chips", "MM-JPF-02": "Masala Jowar Puffs", "MM-BCK-03": "Bajra Jaggery Cookies",
             "MM-FMX-04": "Foxtail Millet Breakfast Mix", "MM-RCC-05": "Ragi Choco Cookies", "MM-MXN-06": "Millet Namkeen Mix",
             "MM-KDS-07": "Kids Tiffin Pack", "MM-GFT-08": "Sankranti Gift Box"}


def _names(skus) -> str:
    return ", ".join(SKU_NAMES.get(s, s) for s in skus)


BAKED_SKUS = {"MM-RCH-01"}               # the only SKU whose facts say "Baked"
NO_MAIDA_SKUS = {"MM-RCH-01", "MM-RCC-05"}  # the SKUs whose facts say "no maida"
NO_MAIDA = re.compile(r"\bno maida\b|\bmaida[- ]free\b|\bwithout (?:any )?maida\b|\bzero maida\b", re.I)
PROTEIN_CLAIM = re.compile(r"\bhigh[- ]protein\b|\bprotein[- ](?:rich|packed)\b|\bpacked with protein\b|\bloaded with protein\b|\bgreat source of protein\b", re.I)
NO_REFINED_SUGAR_SKUS = {"MM-BCK-03"}     # the only SKU whose facts say this
SWEETENED_SKUS = {"MM-BCK-03", "MM-RCC-05", "MM-GFT-08"}

COMPETITORS = [
    "haldiram", "haldirams", "haldiram's", "lay's", "kurkure",
    "uncle chipps", "pringles", "doritos", "cheetos", "too yumm", "britannia",
    "parle", "sunfeast", "pepsico", "balaji wafers", "bikaji", "yoga bar",
    "yogabar", "slurrp farm", "soulfull", "tata soulfull", "the whole truth",
    "snackible", "farmley", "happilo", "true elements",
    "kellogg", "kellogg's", "bagrry's", "saffola", "quaker", "oreo", "act ii",
    "go desi", "beyond snack", "4700bc", "wingreens", "tagz", "jus amazin",
]
# Brand names that are also ordinary English ("Priya lays out the mix",
# "let's try this", "an open secret"). Only a brand when written as a name
# and followed by a snack word.
SNACK_WORDS = r"(?:chips|crisps|snacks?|namkeen|wafers?|puffs?|packets?|bars?|biscuits?|cookies|products?|brand|flavou?rs?|magic masala|classic salted|cream & onion)"
AMBIGUOUS_COMPETITORS = [
    re.compile(rf"\bLays\b(?:\s+\S+){{0,2}}\s+{SNACK_WORDS}\b", re.I),
    re.compile(rf"\bBingo\b(?:\s+\S+){{0,2}}\s+{SNACK_WORDS}\b"),
    re.compile(rf"\bLet[’']s Try\b(?:\s+\S+){{0,2}}\s+{SNACK_WORDS}\b"),
    re.compile(rf"\bOpen Secret\b(?:\s+\S+){{0,2}}\s+{SNACK_WORDS}\b"),
]

# Names that are ours, so a quote attributed to them is not customer content.
TEAM_NAMES = {"priya", "millet mama"}

CONDITIONS = (
    r"diabet\w*|blood[- ]sugar|sugar levels?|glucose|insulin|pcos|pcod|"
    r"cholesterol|blood[- ]pressure|\bbp\b|hypertension|heart (?:disease|health)|"
    r"thyroid|obesity|cancer|diseases?|illness(?:es)?|medical conditions?|"
    r"immunity|immune system|inflammation|an(?:a)?emia|acidity|constipation|"
    r"bloating|digestion|gut health|metabolism|hormon\w*"
)
HEALTH_VERBS = (
    r"cures?|cured|curing|treats?|treating|heals?|healing|prevents?|preventing|"
    r"fights?|fighting|reverses?|manages?|managing|controls?|controlling|"
    r"lowers?|lowering|reduces?|reducing|regulates?|regulating|balances?|"
    r"boosts?|boosting|improves?|improving|protects? against|good for|"
    r"great for|safe for|ideal for|perfect for|recommended for|helps?(?: with| in| to)?|"
    r"keeps? .{0,15}in check|better for"
)
HEALTH_PATTERNS = [
    re.compile(rf"\b(?:{HEALTH_VERBS})\b.{{0,40}}\b(?:{CONDITIONS})", re.I),
    re.compile(rf"\b(?:{CONDITIONS})\b.{{0,25}}\b(?:friendly|safe|approved|control|management|relief|support|check|stable|steady)\b", re.I),
    re.compile(rf"\b(?:safe|fine|okay|ok|suitable|good|great|perfect|ideal|best)\b.{{0,25}}\b(?:if you(?:'re| are)?|when you|for (?:anyone|people|those|someone) (?:with|who)|with)\b.{{0,25}}\b(?:{CONDITIONS})", re.I),
    re.compile(rf"\b(?:people|those|anyone|someone|families|kids) (?:with|living with|managing)\b.{{0,15}}\b(?:{CONDITIONS})", re.I),
    re.compile(r"\bfor diabetics\b|\blow[- ]?(?:gi|glyc[ae]mic)\b|\bdoctor[- ](?:recommended|approved)\b|"
               r"\bclinically\b|\bmedicinal\b|\bheart[- ]healthy\b|\bkeeps? the doctor away\b", re.I),
]
WEIGHT_PATTERNS = [
    re.compile(
        r"\blos(?:e|ing) (?:some |the )?(?:weight|belly fat|fat|kilos?|kgs?|pounds|inches)\b|"
        r"\bweight[- ]?(?:loss|management|control)\b|\bslim(?:ming)?(?: down)?\b|\bget slim\b|"
        r"\bshed(?:ding)? (?:a few |some |the )?(?:kilos?|kgs?|pounds|weight|fat|inches)\b|"
        r"\b(?:drop(?:ped|ping)?|lost|los(?:e|ing)|shed(?:ding)?)\s+(?:a|one|two|three|a few|\d+(?:\.\d+)?)\s?(?:kilos?|kgs?|lbs?|pounds|sizes?|inches)\b|"
        r"\bburns? (?:belly )?fat\b|\bfat[- ]?(?:burn\w*|loss)\b|\blose \d+ ?(?:kg|kgs|kilos)\b|"
        r"\bflat (?:tummy|belly|stomach)\b|\bstay slim\b|\bmelts? (?:the )?fat\b|\bguilt-?free weight\b",
        re.I,
    ),
]
SUGAR_FREE = re.compile(
    r"\bsugar[- ]?free\b|\bzero[- ](?:added )?sugar\b|\bno (?:added )?sugar\b|\bsugarless\b|"
    r"\bwithout (?:any )?sugar\b|\b(?:0|zero) ?(?:g|gm|gms|grams?)\b (?:of )?sugar\b|\bunsweetened\b|"
    r"\bno sugar at all\b|\bsugar content of (?:0|zero)\b",
    re.I,
)
NO_REFINED_SUGAR = re.compile(r"\bno refined sugar\b|\bwithout refined sugar\b|\brefined[- ]sugar[- ]free\b", re.I)
CUSTOMER_PATTERNS = [
    re.compile(r"\bcustomer (?:review|story|photo|feedback)s?\b|\breview from\b|\btestimonials?\b|"
               r"\bone of our customers\b|\bour customer [A-Z]\w+|\b5[- ]star\b|★|\brated us\b", re.I),
    re.compile(r"\b(?:says|said|writes|wrote|told us|messaged us)\s+[A-Z][a-z]+"),
    re.compile(r"[\"“][^\"”]{8,}[\"”]\s*[-—–]\s*([A-Z][a-z]+)"),
    re.compile(r"\b([A-Z][a-z]+) from [A-Z][a-z]+ (?:says|writes|told|loves)\b"),
    re.compile(r"\b([A-Z][a-z]+),\s+(?:a|an|one of our|our)\s+(?:[\w’'-]+\s+){0,3}"
               r"(?:regulars?|customers?|fans?|buyers?|subscribers?|shoppers?|community members?|members?)\b"),
    re.compile(r"\b(?:our|a) (?:regular|loyal|longtime|long-time) (?:customer|buyer|shopper|fan)s?,?\s+([A-Z][a-z]+)\b"),
]
AVOID_WORDS = re.compile(r"\bguilt[- ]?free\b|\bsuperfoods?\b|\bmiracle\w*\b|\bdetox\w*\b|\bclean eating\b", re.I)
COMPARISON = re.compile(r"\b(?:unlike|better than|healthier than) (?:other|those|regular|most|typical) \w+", re.I)
PRICE = re.compile(r"(?:₹|\bRs\.?|\bINR)\s?(\d[\d,]*)", re.I)
DISCOUNT = re.compile(r"\b\d+\s?% ?off\b|\bdiscount\w*\b|\bflat (?:₹|rs\.?)\s?\d+|\bbuy \d+ get \d+\b|\bcoupon\b|\bpromo code\b|\bcashback\b", re.I)
YEAR = re.compile(r"\b20\d\d\b")
PLACEHOLDER = re.compile(r"\[\[[^\]]*\]\]")
HASHTAG = re.compile(r"(?<![\w#])#[A-Za-z][\w]*")
WORD = re.compile(r"[A-Za-z0-9₹][\w'’-]*")
EMOJI = re.compile(
    "[\U0001F300-\U0001FAFF\U0001F000-\U0001F2FF\u2600-\u27BF\u2B50\u2B55\u2190-\u21FF]",
    re.UNICODE,
)
ALLCAPS_OK = {"SKU", "IST", "GST", "FAQ", "MRP", "DM", "OK", "UPI", "COD"}


@dataclass
class Issue:
    code: str
    severity: str
    message: str
    excerpt: str = ""

    def as_dict(self) -> dict:
        return {"code": self.code, "severity": self.severity, "message": self.message, "excerpt": self.excerpt}


@dataclass
class CheckResult:
    issues: list[Issue] = field(default_factory=list)
    products_mentioned: list[str] = field(default_factory=list)
    word_count: int = 0

    @property
    def blocked(self) -> bool:
        return any(i.severity == BLOCK for i in self.issues)

    @property
    def blocks(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == BLOCK]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == WARN]

    def as_dict(self) -> dict:
        return {
            "blocked": self.blocked,
            "issues": [i.as_dict() for i in self.issues],
            "products_mentioned": self.products_mentioned,
            "word_count": self.word_count,
        }


def _excerpt(text: str, m: re.Match, pad: int = 24) -> str:
    """The match with a little context, cut at word boundaries."""
    start, end = max(0, m.start() - pad), min(len(text), m.end() + pad)
    if start > 0:
        sp = text.find(" ", start, m.start())
        start = sp + 1 if sp != -1 else start
    if end < len(text):
        sp = text.rfind(" ", m.end(), end)
        end = sp if sp != -1 else end
    out = text[start:end].replace("\n", " ").strip()
    return ("…" if start > 0 else "") + out + ("…" if end < len(text) else "")


def products_in(text: str) -> list[str]:
    low = text.lower()
    found = []
    for sku, aliases in PRODUCT_ALIASES.items():
        if sku.lower() in low or any(a in low for a in aliases):
            found.append(sku)
    return found


def _baked_target(low: str) -> str | None:
    """Which product the word "baked" describes, when the sentence says so
    plainly: "<product> is/are baked" or "baked <product>"."""
    for m in re.finditer(r"\bbaked\b", low):
        before = low[max(0, m.start() - 45):m.start()]
        for sku, aliases in PRODUCT_ALIASES.items():
            for a in aliases:
                if re.search(rf"{re.escape(a)}\s+(?:is|are|were|was|come|comes|get|gets)\s+(?:\w+\s+)?$", before):
                    return sku
        after = low[m.end():m.end() + 45]
        best = None
        for sku, aliases in PRODUCT_ALIASES.items():
            for a in aliases:
                i = after.find(a)
                gap = after[:i]
                # Only adjectives between: no comma, no "and/with/or".
                if i != -1 and re.fullmatch(r"[\s\w'’-]{0,25}", gap) and not re.search(r"\b(?:and|with|or|than|plus)\b", gap) \
                        and (best is None or i < best[0]):
                    best = (i, sku)
        if best:
            return best[1]
    return None


def count_words(text: str) -> int:
    return len(WORD.findall(text))


def check(
    text: str,
    channel: str,
    *,
    product_prices: dict[str, int] | None = None,
    topic_product: str | None = None,
    founder_facts: str = "",
    uses_customer_content: bool = False,
    permission_ref: str = "",
    subject: str = "",
) -> CheckResult:
    """Check one rendered post. `founder_facts` is text the founder typed as
    topic notes; numbers, offers and years that appear there count as sourced."""
    res = CheckResult()
    add = res.issues.append
    if channel == "email":
        subj = (subject or "").strip()
        if not subj:
            add(Issue("EMAIL_SUBJECT_MISSING", BLOCK, "The newsletter needs a subject line."))
        elif len(subj) >= 50:
            add(Issue("B11_SUBJECT_LENGTH", BLOCK, f"Subject is {len(subj)} characters. The brand guide wants it under 50."))
        # Hard rules apply to the subject too: check it as part of the text.
        text = f"{subj}\n\n{text or ''}"
    body = text or ""
    low = body.lower()
    facts_low = (founder_facts or "").lower()
    res.word_count = count_words(body)
    mentioned = products_in(body)
    if topic_product and topic_product not in mentioned and re.search(r"\b(?:it|this|these|our new)\b", low):
        # Copy often says "it" for the topic's product; treat it as mentioned for fact checks.
        mentioned.append(topic_product)
    res.products_mentioned = mentioned

    if not body.strip():
        add(Issue("EMPTY", BLOCK, "The post is empty."))
        return res
    raw = body
    # Hard rules read the text as one line, so a claim split across a line
    # break ("help lower\nblood sugar") is still one claim.
    body = re.sub(r"\s+", " ", body)
    low = body.lower()

    # ---- Hard rules (brand_voice.md "Never say") -------------------------
    for pat in HEALTH_PATTERNS:
        m = pat.search(body)
        if m:
            add(Issue("B04_HEALTH_CLAIM", BLOCK,
                      "Health or medical claim. Millet Mama never says a product cures, treats, prevents or helps with any condition.",
                      _excerpt(body, m)))
            break
    for pat in WEIGHT_PATTERNS:
        m = pat.search(body)
        if m:
            add(Issue("B05_WEIGHT_LOSS", BLOCK, "Weight-loss promise. Never promise weight loss.", _excerpt(body, m)))
            break
    m = SUGAR_FREE.search(body)
    if m:
        add(Issue("B06_SUGAR_FREE", BLOCK,
                  "Sugar-free style claim. No product is documented as sugar-free, and the cookies and gift box contain jaggery or cane sugar.",
                  _excerpt(body, m)))
    m = NO_REFINED_SUGAR.search(body)
    if m:
        sweet = set(mentioned) & SWEETENED_SKUS
        if not sweet or not sweet <= NO_REFINED_SUGAR_SKUS:
            add(Issue("B06_REFINED_SUGAR", BLOCK,
                      "\"No refined sugar\" is only documented for Bajra Jaggery Cookies (MM-BCK-03). Ragi Choco Cookies use cane sugar.",
                      _excerpt(body, m)))
    customer_hit = None
    for pat in CUSTOMER_PATTERNS:
        for m in pat.finditer(body):
            name = (m.group(1) if m.groups() else "") or ""
            # A named pattern is judged by the name alone ("Ananya, a Millet
            # Mama regular" is a customer even though our brand is in it).
            if (name.lower() in TEAM_NAMES) if name else any(t in m.group(0).lower() for t in TEAM_NAMES):
                continue
            customer_hit = m
            break
        if customer_hit:
            break
    if (uses_customer_content or customer_hit) and not permission_ref.strip():
        add(Issue("B07_CUSTOMER_CONTENT", BLOCK,
                  "Customer name, photo, quote or review without a written-permission reference. Add the permission reference or remove it.",
                  _excerpt(body, customer_hit) if customer_hit else ""))
    elif uses_customer_content or customer_hit:
        add(Issue("B07_PERMISSION_ON_FILE", WARN, f"Uses customer content. Written permission recorded: {permission_ref.strip()}"))
    comp_hit = None
    for comp in COMPETITORS:
        comp_hit = re.search(rf"(?<![\w]){re.escape(comp)}(?![\w])", low)
        if comp_hit:
            break
    if not comp_hit:
        for pat in AMBIGUOUS_COMPETITORS:
            comp_hit = pat.search(body)
            if comp_hit:
                break
    if comp_hit:
        add(Issue("B08_COMPETITOR", BLOCK, "Mentions another brand's product. Never post about competitors.", _excerpt(body, comp_hit)))

    # ---- Product facts (products.csv) -------------------------------------
    m = re.search(r"\bbaked\b", low)
    if m:
        if re.search(r"\b(?:all|every(?:thing)?|each) (?:of )?(?:our|we make|we sell|snacks?|products?)\b.{0,30}\bbaked\b|\bbaked\b.{0,20}\b(?:all|every) ", low):
            add(Issue("FACT_BAKED", BLOCK, "Only Ragi Chips are documented as baked. Puffs are puffed and the namkeen is roasted.", _excerpt(body, m)))
        else:
            others = [s for s in mentioned if s not in BAKED_SKUS]
            target = _baked_target(low)
            if target and target not in BAKED_SKUS:
                add(Issue("FACT_BAKED", BLOCK, f"\"Baked\" describes {_names([target])}, which is not documented as baked. Only Ragi Chips are.", _excerpt(body, m)))
            elif target:
                pass
            elif others and not (set(mentioned) & BAKED_SKUS):
                add(Issue("FACT_BAKED", BLOCK, f"\"Baked\" used for {_names(others)}, which are not documented as baked. Only Ragi Chips are.", _excerpt(body, m)))
            elif others:
                add(Issue("FACT_BAKED_CHECK", WARN, "\"Baked\" appears next to products that are not baked. Make sure it only describes Ragi Chips.", _excerpt(body, m)))
    m = NO_MAIDA.search(body)
    if m:
        others = [s for s in mentioned if s not in NO_MAIDA_SKUS]
        if others and not (set(mentioned) & NO_MAIDA_SKUS):
            add(Issue("FACT_NO_MAIDA", BLOCK, f"\"No maida\" is only documented for Ragi Chips and Ragi Choco Cookies, not {_names(others)}.", _excerpt(body, m)))
        elif others:
            add(Issue("FACT_NO_MAIDA_CHECK", WARN, "\"No maida\" appears next to products where it isn't documented. Make sure it only describes Ragi Chips or Ragi Choco Cookies.", _excerpt(body, m)))
        elif not mentioned and re.search(r"\b(?:all|every(?:thing)?|our snacks|our products)\b", low):
            add(Issue("FACT_NO_MAIDA", BLOCK, "\"No maida\" is only documented for Ragi Chips and Ragi Choco Cookies, not every product.", _excerpt(body, m)))
    m = PROTEIN_CLAIM.search(body)
    if m:
        add(Issue("FACT_PROTEIN", BLOCK, "Protein claim beyond the data. Only Ragi Chips list a fact: 5 g protein per pack.", _excerpt(body, m)))
    prices = product_prices or {}
    # A price must belong to a product the post mentions (or any product if it
    # names none), or be written in the founder's topic notes.
    scope = [s for s in mentioned if s in prices] or list(prices)
    valid_prices = {str(prices[s]) for s in scope}
    for m in PRICE.finditer(body):
        amount = m.group(1).replace(",", "")
        if amount not in valid_prices and amount not in facts_low:
            add(Issue("FACT_PRICE", BLOCK, f"Price ₹{amount} does not match the product list for the products in this post, or the topic notes.", _excerpt(body, m)))
            break
    for m in DISCOUNT.finditer(body):
        if m.group(0).lower() not in facts_low:
            add(Issue("FACT_OFFER", BLOCK, "Discount or offer terms that are not in the topic notes. Add the real offer to the topic notes first.", _excerpt(body, m)))
            break
    for m in YEAR.finditer(body):
        if m.group(0) not in facts_low:
            add(Issue("FACT_YEAR", BLOCK, f"Year {m.group(0)} is not in the source data or topic notes.", _excerpt(body, m)))
            break
    m = PLACEHOLDER.search(body)
    if m:
        add(Issue("PLACEHOLDER", BLOCK, "Fill in or remove the [[...]] placeholder before publishing.", m.group(0)))

    # ---- Style (brand_voice.md "avoid") -----------------------------------
    m = AVOID_WORDS.search(body)
    if m:
        add(Issue("B03_AVOID_WORD", WARN, f"\"{m.group(0)}\" is on the avoid list.", _excerpt(body, m)))
    m = COMPARISON.search(body)
    if m:
        add(Issue("B03_COMPARISON", WARN, "Comparison with other brands. Talk about our snacks, not theirs.", _excerpt(body, m)))
    caps = [w for w in re.findall(r"\b[A-Z]{4,}\b", body) if w not in ALLCAPS_OK]
    if caps:
        add(Issue("B03_ALL_CAPS", WARN, f"ALL CAPS shouting: {', '.join(caps[:3])}"))
    emojis = len(EMOJI.findall(body))
    if emojis > 2:
        add(Issue("B03_EMOJIS", WARN, f"{emojis} emojis. The brand guide allows at most 2."))
    tags = HASHTAG.findall(body)
    if len(tags) > 5:
        add(Issue("B03_HASHTAGS", WARN, f"{len(tags)} hashtags. The brand guide allows at most 5."))

    # ---- Channel format ---------------------------------------------------
    rules = CHANNEL_RULES.get(channel)
    if rules:
        if len(raw) > rules["max_chars"]:
            add(Issue("CH_TOO_LONG", BLOCK, f"{len(raw)} characters. {channel.title()} accepts at most {rules['max_chars']}."))
        lo, hi = rules["words"]
        if res.word_count < lo:
            add(Issue("CH_SHORT", WARN, f"{res.word_count} words. Aim for {lo}-{hi} on {channel.title()}."))
        elif res.word_count > hi:
            add(Issue("CH_LONG", WARN, f"{res.word_count} words. Aim for {lo}-{hi} on {channel.title()}."))
        if len(tags) > rules["max_hashtags"] and len(tags) <= 5:
            add(Issue("CH_HASHTAGS", WARN, f"{len(tags)} hashtags. Keep at most {rules['max_hashtags']} on {channel.title()}."))
        if len(tags) < rules.get("min_hashtags", 0):
            add(Issue("B09_HASHTAGS", WARN, f"{len(tags)} hashtags. Instagram captions should have 3 to 5."))
        if not rules["hinglish"]:
            m = HINGLISH.search(body)
            if m:
                add(Issue("B01_HINGLISH", WARN, f"Hinglish (\"{m.group(0)}\") is not used on {channel.title()}. Keep it to simple English.", _excerpt(body, m)))
        if channel == "linkedin" and not FIRST_PERSON.search(body):
            add(Issue("B10_FIRST_PERSON", WARN, "LinkedIn posts are in Priya's own voice: write in the first person."))
        if channel == "email" and not re.search(r"\b(?:recipes?|tips?|how to|snack idea|try (?:this|mixing|pairing|adding|it|them|making)|pair (?:it|them) with)\b", low):
            add(Issue("B11_SECTIONS", WARN, "The newsletter should include one recipe or tip."))
    return res


def summarize(issues: Iterable[Issue]) -> str:
    return "; ".join(f"{i.code}: {i.message}" for i in issues)
