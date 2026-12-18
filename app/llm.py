"""Draft generation with Claude (Anthropic Python SDK, structured JSON output).

The model writes; app/brand.py decides what may be published. The prompt
carries the brand guide, the product table and the channel format, and tells
the model to leave unknown specifics as [[confirm: ...]] placeholders, which
the checker blocks until the founder fills them in.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

import anthropic

from app import config
from app.seed import brand_voice_text, company_profile_text

CHANNEL_SPECS = {
    "telegram": (
        "Telegram channel broadcast (stands in for the WhatsApp community; at most one post a week).\n"
        "- 30 to 70 words. Short, friendly, offer-led: one product as the hook.\n"
        "- Plain text, no markdown. At most 2 emojis, at most 2 hashtags.\n"
        "- One light Hinglish phrase is fine (the guide welcomes Hinglish on WhatsApp-style channels).\n"
        "- End with a one-line call to action that contains the literal token {{link}} exactly once."
    ),
    "discord": (
        "Discord community server update (our editorial format; the brand guide has no Discord section).\n"
        "- 60 to 130 words in simple English, no Hinglish.\n"
        "- Warm and conversational: share one idea, then invite replies or a reaction "
        "(for example 'React with 🍪 if ...').\n"
        "- Plain text, no headings, no hashtags. At most 2 emojis.\n"
        "- Include the literal token {{link}} once, only if a product is mentioned."
    ),
    "email": (
        "Fortnightly email newsletter to existing customers (goal: repeat purchase).\n"
        "- Subject line under 50 characters, no emojis, no ALL CAPS.\n"
        "- 180 to 350 words of plain text in simple English, no Hinglish, short paragraphs separated by blank lines.\n"
        "- Exactly three parts, in this order: one main story about the topic; one product highlight "
        "(name, price and facts from the table, ending with {{link}}); one simple recipe or tip using millets or our snacks.\n"
        "- Warm sign-off from Priya and the Millet Mama team."
    ),
    "linkedin": (
        "LinkedIn post in the founder's own voice (Priya, ex-dietitian turned founder).\n"
        "- 120 to 250 words, first person, simple English, no Hinglish.\n"
        "- A lesson or a story: startup journey, food science, or a lesson learned. No hard selling; at most one gentle product mention.\n"
        "- Short paragraphs, at most 3 hashtags at the end, at most 2 emojis. Do not include {{link}}.\n"
        "- Never invent events, numbers or quotes: use [[confirm: ...]] for specifics only Priya knows."
    ),
    "instagram": (
        "Instagram caption (visual-first).\n"
        "- Under 150 words. Hinglish phrases welcome. 3 to 5 hashtags at the end. At most 2 emojis.\n"
        "- End with a soft call to action (for example 'Tell us your chai pairing below'), not a hard sell. Do not include {{link}}.\n"
        "- Also fill visual_idea: a one-line brief for the part-time designer or a phone photo "
        "(what to shoot, setting, product, mood). No customer faces."
    ),
}

SCHEMA = {
    "type": "object",
    "properties": {
        "subject": {"type": "string", "description": "Email subject under 50 characters; empty string for other channels."},
        "body": {"type": "string", "description": "The post text, ready to publish except for {{link}} and any [[confirm: ...]] placeholders."},
        "visual_idea": {"type": "string", "description": "Instagram: one-line photo/design brief. Other channels: empty string."},
        "products_used": {"type": "array", "items": {"type": "string"}, "description": "SKUs mentioned."},
        "risk": {"type": "string", "enum": ["low", "medium", "high"]},
        "risk_reason": {"type": "string"},
        "needs_founder_input": {"type": "array", "items": {"type": "string"}, "description": "Facts the founder must confirm."},
    },
    "required": ["subject", "body", "visual_idea", "products_used", "risk", "risk_reason", "needs_founder_input"],
    "additionalProperties": False,
}

RULES = """Hard rules. Breaking any of these makes the post unusable:
1. No health or medical claims. Never say or imply that a product or millets cure, treat, prevent, manage or help with any disease or condition (diabetes, blood sugar, PCOS, cholesterol, BP, digestion, immunity, and so on). Do not use the founder's dietitian background to make such claims.
2. Never promise or hint at weight loss.
3. Never say sugar-free, no sugar or unsweetened. "No refined sugar" is only true for Bajra Jaggery Cookies (MM-BCK-03). Ragi Choco Cookies contain cane sugar; the Sankranti Gift Box contains jaggery items.
4. Never invent or use customer names, quotes, photos or reviews.
5. Never mention or compare with another brand or its products.
Facts:
- Use only facts from the product table and the founder's notes. Only Ragi Chips are baked; Masala Jowar Puffs are puffed; Millet Namkeen Mix is roasted.
- Use prices exactly as listed. Do not invent discounts, offers, stock levels, dates, years, numbers, events or stories.
- If the topic needs a specific you do not have (a number, what happened, a date), either write around it or insert a placeholder like [[confirm: what went wrong with the batch]].
Style: warm, a little cheeky, simple English, short sentences, one idea per post, proud of Indian grains without lecturing. Avoid: guilt-free, superfood, miracle, detox, clean eating, ALL CAPS, more than 2 emojis, more than 5 hashtags.
Risk label: "low" only for everyday content with no prices, offers, product claims beyond the table, or placeholders; "medium" for offers, prices or launches; "high" if anything touches health, customers or other sensitive ground."""


class LLMError(Exception):
    """Generation failed. The message is safe to show to the founder."""


@dataclass
class Draft:
    body: str
    products_used: list[str]
    risk: str
    risk_reason: str
    needs_founder_input: list[str]
    subject: str = ""
    visual_idea: str = ""


def _products_table(products) -> str:
    lines = ["sku | name | price | pack | facts | sweetened with"]
    for p in products:
        lines.append(f"{p.sku} | {p.name} | ₹{p.price_inr} | {p.pack_size} | {p.key_facts} | {p.sweetened_with}")
    return "\n".join(lines)


def build_prompt(topic, pillar, channel: str, products, focus_product=None) -> tuple[str, str]:
    system = (
        "You write social posts for Millet Mama, a fictional six-person millet snack startup in Pune. "
        "Write exactly one post for the channel described, as JSON matching the schema.\n\n"
        f"## Brand guide\n{brand_voice_text()}\n\n## Company profile\n{company_profile_text()}\n\n## Rules\n{RULES}"
    )
    user = (
        f"Channel format:\n{CHANNEL_SPECS[channel]}\n\n"
        f"Content pillar: {pillar.name} ({pillar.description})\n"
        f"Topic: {topic.title}\n"
        + (f"Focus product: {focus_product.sku} {focus_product.name}\n" if focus_product else "")
        + (f"Founder's notes (facts you may use): {topic.notes}\n" if topic.notes else "Founder's notes: none\n")
        + f"\nProduct table (the only product facts you may use):\n{_products_table(products)}\n"
    )
    return system, user


def _client() -> anthropic.Anthropic:
    if not config.settings.anthropic_api_key:
        raise LLMError("Draft generation is not configured (ANTHROPIC_API_KEY is missing).")
    return anthropic.Anthropic(api_key=config.settings.anthropic_api_key, timeout=90.0, max_retries=2)


def _call(client: anthropic.Anthropic, system: str, user: str, with_fallbacks: bool):
    kwargs = dict(
        model=config.settings.llm_model,
        max_tokens=16000,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
    )
    if with_fallbacks:
        return client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
    return client.messages.create(**kwargs)


def generate(topic, pillar, channel: str, products, focus_product=None) -> Draft:
    system, user = build_prompt(topic, pillar, channel, products, focus_product)
    client = _client()
    try:
        try:
            resp = _call(client, system, user, with_fallbacks=True)
        except anthropic.BadRequestError as e:
            if "fallback" not in str(e).lower():
                raise
            resp = _call(client, system, user, with_fallbacks=False)
    except anthropic.AuthenticationError:
        raise LLMError("The AI provider rejected the API key. Check ANTHROPIC_API_KEY.")
    except anthropic.RateLimitError:
        raise LLMError("The AI provider is rate limiting us. Try again in a minute.")
    except anthropic.APIStatusError as e:
        raise LLMError(f"The AI provider returned an error ({e.status_code}). Try again.")
    except anthropic.APIConnectionError:
        raise LLMError("Could not reach the AI provider. Try again.")
    if resp.stop_reason == "refusal":
        raise LLMError("The AI declined to write this post. Rephrase the topic and try again.")
    if resp.stop_reason == "max_tokens":
        raise LLMError("The AI response was cut off. Try again.")
    text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), "")
    try:
        data = json.loads(text)
        draft = Draft(
            body=str(data["body"]).strip(),
            products_used=[str(x) for x in data.get("products_used", [])],
            risk=str(data.get("risk", "high")),
            risk_reason=str(data.get("risk_reason", "")),
            needs_founder_input=[str(x) for x in data.get("needs_founder_input", [])],
            subject=str(data.get("subject", "")).strip() if channel == "email" else "",
            visual_idea=str(data.get("visual_idea", "")).strip() if channel == "instagram" else "",
        )
    except (ValueError, KeyError, TypeError):
        raise LLMError("The AI returned something we could not read. Try again.")
    if not draft.body:
        raise LLMError("The AI returned an empty post. Try again.")
    if draft.risk not in ("low", "medium", "high"):
        draft.risk = "high"
    return draft
