"""Daily digest pipeline.

Idea-centric, not a news ticker: each item's thesis is extracted once (cached on
the item), items are grouped by concept and ranked by learning value, and one
compose call writes the human-facing copy. All LLM work goes through `summarizer`
(in-process, via the gateway) — this module never calls a model directly.
"""
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from server import config, db, summarizer
from server.textclean import clean_text

logger = logging.getLogger(__name__)

_SET_ASIDE = {"promo", "skip"}
_IN_LANE = {"idea", "deeper"}


def _now_dt():
    return datetime.now(UTC).replace(microsecond=0)


def _stamp(dt):
    """Match the 'YYYY-MM-DD HH:MM:SS+00:00' format db._utc_now() writes."""
    return dt.isoformat(sep=" ")


def _plain(content):
    """Strip HTML to readable plaintext (shared cleaner — strips invisible spacer spam)."""
    return clean_text(content)


def _item_text(item):
    """Best available text for enrichment, in priority order."""
    return (item.get("detailed_summary") or item.get("summary") or _plain(item.get("content")) or "").strip()


def _learning_score(item, meta):
    score = (item.get("source_score") or 0) * 0.5
    if item.get("source_must_read"):
        score += 30
    if item.get("detailed_summary"):
        score += 10
    if item.get("source_type") in ("youtube", "gmail"):
        score += 5
    if item.get("saved"):
        score += 20
    return score


_KNOWN_KLASSES = _SET_ASIDE | _IN_LANE | {"outside"}


def _effective_klass(meta):
    """Trust the LLM's klass — it already judges idea/deeper/outside/promo/skip,
    with `outside` meaning off the reader's core interests. Unknown values surface
    as `outside` rather than being hidden."""
    klass = (meta.get("klass") or "skip").strip().lower()
    return klass if klass in _KNOWN_KLASSES else "outside"


def _render_item(item, meta):
    return {
        "item_id": item["id"],
        "title": item["title"],
        "source": item.get("source_name") or "",
        "thesis": (meta.get("thesis") or "").strip(),
        "tags": [t.lower() for t in (meta.get("tags") or [])],
        "url": item.get("url") or "",
        "in_app_url": f"/items/{item['id']}",
        "must_read": bool(item.get("source_must_read")),
    }


def _enrich(conn, items):
    """Compute (cached) digest_meta for each item; attach effective klass + score.
    Returns the list of enriched items (those whose extraction succeeded)."""
    enriched = []
    for item in items:
        meta = None
        raw = item.get("digest_meta")
        if raw:
            try:
                meta = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                meta = None
        if meta is None:
            text = _item_text(item)
            if not text:
                continue
            try:
                meta = summarizer.digest_extract(
                    item["title"], item.get("source_name") or "",
                    item.get("source_score") or 0, bool(item.get("source_must_read")), text,
                )
            except Exception as exc:
                logger.warning("digest: extract failed for item %s: %s", item["id"], exc)
                continue
            with conn:
                db.set_item_digest_meta(conn, item["id"], json.dumps(meta, ensure_ascii=False))

        rendered = _render_item(item, meta)
        rendered["_klass"] = _effective_klass(meta)
        rendered["_score"] = _learning_score(item, meta)
        rendered["_meta_tags"] = rendered["tags"]
        rendered["reason"] = (meta.get("reason") or "").strip()
        enriched.append(rendered)
    return enriched


def _split_enriched(enriched):
    """Separate enriched items into idea-of-the-day, themeable candidates (in-lane),
    outside, and set-aside. Grouping itself is done by the compose LLM."""
    set_aside = [e for e in enriched if e["_klass"] in _SET_ASIDE]
    in_lane = [e for e in enriched if e["_klass"] in _IN_LANE]
    outside = sorted((e for e in enriched if e["_klass"] == "outside"),
                     key=lambda e: e["_score"], reverse=True)

    idea_of_day = None
    ideas = sorted((e for e in in_lane if e["_klass"] == "idea"), key=lambda e: e["_score"], reverse=True)
    if ideas:
        idea_of_day = ideas[0]

    candidates = sorted((e for e in in_lane if e is not idea_of_day),
                        key=lambda e: e["_score"], reverse=True)
    return idea_of_day, candidates, outside, set_aside


def _strip_internal(entry):
    """Drop the _-prefixed working fields before serialising to the payload."""
    return {k: v for k, v in entry.items() if not k.startswith("_")}


def _compose_copy(idea_of_day, candidates):
    """Ask the sidecar to write intro/idea-blurb AND cluster the candidate items into
    themes (by item_id). Returns the raw compose dict; falls back to an empty/no-theme
    structure on failure so the digest still renders (spec: compose never aborts the run)."""
    skeleton = {
        "idea_of_the_day": None if not idea_of_day else {
            "item_id": idea_of_day["item_id"], "title": idea_of_day["title"],
            "source": idea_of_day["source"], "thesis": idea_of_day["thesis"],
        },
        "items": [
            {"item_id": c["item_id"], "title": c["title"], "source": c["source"], "thesis": c["thesis"]}
            for c in candidates
        ],
    }
    try:
        return summarizer.digest_compose(skeleton)
    except Exception as exc:
        logger.warning("digest: compose failed, rendering without themes: %s", exc)
        return {
            "intro": "",
            "idea_of_the_day": {"blurb": idea_of_day["thesis"] if idea_of_day else ""},
            "themes": [],
        }


def generate_daily(force=False):
    """Generate (or return cached) today's digest. Returns the payload dict."""
    cfg = config.load()["digest"]
    conn = db.get_connection()
    try:
        now_dt = _now_dt()
        digest_date = now_dt.date().isoformat()
        existing = db.get_digest(conn, digest_date)
        if existing and not force:
            return json.loads(existing["payload"])

        if existing:
            window_start, window_end = existing["window_start"], existing["window_end"]
        else:
            latest = db.get_latest_digest(conn)
            window_start = latest["generated_at"] if latest else _stamp(
                now_dt - timedelta(hours=cfg.get("window_hours", 24))
            )
            window_end = _stamp(now_dt)

        rows = db.get_items_for_digest(conn, window_start)
        items = [r for r in rows if r["fetched_at"] <= window_end]

        enriched = _enrich(conn, items)
        idea_of_day, candidates, outside, set_aside = _split_enriched(enriched)
        copy = _compose_copy(idea_of_day, candidates)

        # Map the compose LLM's themes (by item_id) back to rendered items. Each item
        # lands in at most one theme; themes with <2 resolved members are dropped;
        # whatever isn't themed falls through to "Worth a deeper read".
        by_id = {c["item_id"]: c for c in candidates}
        themed = set()
        themes = []
        for ct in (copy.get("themes") or []):
            members = []
            for iid in ct.get("item_ids") or []:
                m = by_id.get(iid)
                if m is not None and m["item_id"] not in themed:
                    members.append(m)
            if len(members) < 2:
                continue
            for m in members:
                themed.add(m["item_id"])
            members.sort(key=lambda m: m["_score"], reverse=True)
            rank = sum(m["_score"] for m in members) + (100 if any(m["must_read"] for m in members) else 0)
            themes.append({
                "title": (ct.get("title") or "").strip() or "Theme",
                "note": (ct.get("note") or "").strip(),
                "items": members,
                "_rank": rank,
            })
        themes.sort(key=lambda t: t["_rank"], reverse=True)
        deeper = sorted((c for c in candidates if c["item_id"] not in themed),
                        key=lambda e: e["_score"], reverse=True)

        payload = {
            "intro": (copy.get("intro") or "").strip(),
            "idea_of_the_day": None,
            "themes": [
                {"title": t["title"], "note": t["note"], "items": [_strip_internal(m) for m in t["items"]]}
                for t in themes
            ],
            "deeper": [_strip_internal(e) for e in deeper],
            "outside": [_strip_internal(e) for e in outside],
            "set_aside": [
                {"item_id": e["item_id"], "title": e["title"], "source": e["source"], "reason": e["reason"]}
                for e in set_aside
            ],
            "counts": {
                "in": len(items),
                "ideas": len([e for e in enriched if e["_klass"] in _IN_LANE]),
                "set_aside": len(set_aside),
            },
        }
        if idea_of_day:
            blurb = ((copy.get("idea_of_the_day") or {}).get("blurb") or "").strip()
            entry = _strip_internal(idea_of_day)
            entry["blurb"] = blurb or idea_of_day["thesis"]
            payload["idea_of_the_day"] = entry

        with conn:
            db.insert_or_replace_digest(
                conn, digest_date, _stamp(now_dt), window_start, window_end,
                len(items), json.dumps(payload, ensure_ascii=False),
            )

        if cfg.get("export_markdown"):
            try:
                _export_markdown(cfg.get("export_dir", "/data/digests"), digest_date, payload)
            except Exception as exc:
                logger.warning("digest: markdown export failed: %s", exc)

        logger.info(
            "digest %s: %d in, %d ideas, %d themes, %d set aside",
            digest_date, payload["counts"]["in"], payload["counts"]["ideas"],
            len(payload["themes"]), payload["counts"]["set_aside"],
        )
        return payload
    finally:
        conn.close()


def _export_markdown(export_dir, digest_date, payload):
    lines = [f"# Daily digest — {digest_date}", ""]
    if payload.get("intro"):
        lines += [payload["intro"], ""]
    idea = payload.get("idea_of_the_day")
    if idea:
        lines += ["## Idea of the day", "", f"**[{idea['title']}]({idea['url'] or idea['in_app_url']})** — {idea['source']}", ""]
        if idea.get("blurb"):
            lines += [idea["blurb"], ""]
    for theme in payload.get("themes", []):
        lines += [f"## {theme['title']}", ""]
        if theme.get("note"):
            lines += [theme["note"], ""]
        for m in theme["items"]:
            lines.append(f"- [{m['title']}]({m['url'] or m['in_app_url']}) — {m['source']}: {m['thesis']}")
        lines.append("")
    if payload.get("deeper"):
        lines += ["## Worth a deeper read", ""]
        for m in payload["deeper"]:
            lines.append(f"- [{m['title']}]({m['url'] or m['in_app_url']}) — {m['source']}: {m['thesis']}")
        lines.append("")
    if payload.get("outside"):
        lines += ["## Outside your usual lanes", ""]
        for m in payload["outside"]:
            lines.append(f"- [{m['title']}]({m['url'] or m['in_app_url']}) — {m['source']}: {m['thesis']}")
        lines.append("")
    out_dir = Path(export_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{digest_date}.md").write_text("\n".join(lines), encoding="utf-8")
