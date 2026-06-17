"""Task facade for read-everything's AI features.

Owns prompts and per-task pre/post-processing (text capping, JSON retry, fallbacks);
delegates the actual model call to `server.llm`, which routes to the gateway.
Runs in-process in the app.
"""
import json
import logging
import re

from server import llm
from server.textclean import clean_text

logger = logging.getLogger(__name__)

_MIN_WORDS = 100
_MAX_WORDS = 3000

_SUMMARY_SYSTEM = (
    "Summarize the following article in 1-2 short sentences, 50-75 words maximum. "
    "Be specific and direct. No preamble."
)

_DETAIL_SYSTEM = (
    "Summarise the following article in detail. Cover the main argument, "
    "key points, and conclusions. Write 3-5 paragraphs. No preamble or sign-off."
)

_DIGEST_EXTRACT_SYSTEM = (
    "You triage a personal reading feed of thought leadership. Given ONE item, return a JSON "
    "object (and nothing else — no prose, no markdown fences) with these keys:\n"
    '- "klass": one of "idea" (a transferable insight), "deeper" (a substantial standalone '
    'essay/case study), "outside" (substantive but off the reader\'s core interests), "promo" '
    "(sales pitch / sponsored / 'download now' / 'book a call' / discount), \"skip\" (pure news "
    "rehash with no idea).\n"
    '- "thesis": the item\'s core takeaway rewritten as ONE plain-language claim the reader can '
    "learn from — NOT the headline, NOT a summary of what it covers.\n"
    '- "tags": an array of 2-3 lowercase-kebab tags naming the underlying concepts.\n'
    '- "reason": a short phrase (<=12 words) explaining the klass, shown when set aside.\n'
    "Honour the source priors you are given: a highly-trusted or must-read source rarely warrants "
    "promo/skip."
)

_DIGEST_COMPOSE_SYSTEM = (
    "You curate a personal daily reading digest of thought leadership. You are given JSON: an "
    '"idea_of_the_day" item and a list of "items" (each with "item_id", "title", "source", '
    '"thesis"). Cluster the items into themes where TWO OR MORE items genuinely share an '
    "underlying concept (independent authors converging on the same idea). Return a JSON object "
    "(and nothing else — no prose, no markdown fences) with these keys:\n"
    '- "intro": ONE sentence naming the day\'s strongest cross-cutting thread.\n'
    '- "idea_of_the_day": an object with "blurb" — 2-3 sentences on why the flagged idea is worth '
    "the reader's time.\n"
    '- "themes": an array of objects, each with "title" (a punchy concept title), "note" (one '
    'sentence tying the members together), and "item_ids" (an array of the member item_ids).\n'
    "Rules: only create a theme with >=2 members; never put an item in more than one theme; OMIT "
    "items that don't fit any theme (leave their id out entirely — do not force singletons). "
    "Order themes strongest-first. Be specific; do not invent items or facts beyond the theses given."
)


def _to_plain(content: str) -> str:
    return clean_text(content)


def _cap(plain: str) -> str:
    words = plain.split()
    return " ".join(words[:_MAX_WORDS]) if len(words) > _MAX_WORDS else plain


def summarize(content: str, label: str = "") -> str | None:
    """Cheap 50-75 word card summary. Returns None if too short; degrades to a text snippet on error."""
    plain = _to_plain(content)
    words = plain.split()
    if len(words) < _MIN_WORDS:
        logger.debug("summarizer: [%s] skipping — only %d words", label, len(words))
        return None
    try:
        return run_or_none("card_summary", _SUMMARY_SYSTEM, _cap(plain), label=label)
    except Exception as exc:
        logger.warning("summarizer error: %s", exc)
        fallback = " ".join(words[:75])
        return (fallback + "…") if len(words) > 75 else (fallback or None)


def run_or_none(task: str, system: str, user: str, label: str = "") -> str | None:
    text = llm.run_task(task, system, user, label=label)
    text = re.sub(r"^#+\s*summary[:\s]*", "", text, flags=re.IGNORECASE).strip()
    return text or None


def complete(system: str, user: str, max_tokens: int = 400, label: str = "") -> str:
    """Raw single-turn completion for bespoke prompts. Raises on failure."""
    return llm.run_task("generic", system, user, max_tokens=max_tokens, label=label)


def detailed_summarize(content: str, model: str | None = None) -> str:
    """Detailed 3-5 paragraph summary. Raises on failure.

    `model` overrides the configured model for this call (e.g. a higher-quality model
    for YouTube transcripts).
    """
    plain = _to_plain(content)
    if not plain.split():
        raise ValueError("No content to summarise")
    return llm.run_task("detailed_summary", _DETAIL_SYSTEM, _cap(plain), model=model, label="detailed")


def digest_extract(title: str, source_name: str, source_score: int, must_read: bool, text: str) -> dict:
    """Per-item digest triage. Returns the digest_meta dict. Retries parse once, then raises."""
    plain = _cap(_to_plain(text))
    trust = "must-read" if must_read else f"score {source_score}/100"
    user = (
        f"Source: {source_name} ({trust}; the reader trusts this source accordingly)\n"
        f"Title: {title}\n\n"
        f"Content:\n{plain}"
    )
    return _json_task("digest_extract", _DIGEST_EXTRACT_SYSTEM, user, "digest_extract")


def digest_compose(skeleton: dict) -> dict:
    """Compose the human-facing digest copy from a grouped/ranked skeleton. Retries parse once, then raises."""
    user = json.dumps(skeleton, ensure_ascii=False)
    return _json_task("digest_compose", _DIGEST_COMPOSE_SYSTEM, user, "digest_compose")


def _json_task(task: str, system: str, user: str, label: str) -> dict:
    """Run a JSON-returning task, tolerating fences/prose; retry parse once before raising."""
    last_exc = None
    for attempt in range(2):
        result = llm.run_task(task, system, user, label=label)
        try:
            return llm.parse_json_object(result)
        except json.JSONDecodeError as exc:
            last_exc = exc
            logger.warning("%s: unparseable JSON (attempt %d): %s", label, attempt + 1, result[:200])
    raise RuntimeError(f"{label}: model returned unparseable JSON twice ({last_exc})")
