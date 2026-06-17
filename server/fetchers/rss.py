import feedparser

from server import config, db, extract, summarizer
from server.textclean import clean_text


def _entry_content(entry):
    content_blocks = entry.get("content") or []
    if content_blocks:
        first_block = content_blocks[0]
        if isinstance(first_block, dict):
            return first_block.get("value", "")
        return getattr(first_block, "value", "")
    return entry.get("summary", "")


_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:124.0) Gecko/20100101 Firefox/124.0"


def fetch(source, db_conn, summarize=False):
    parsed = feedparser.parse(source["config_url"], agent=_USER_AGENT)
    entries = parsed.entries or []
    items_new = 0
    bozo = getattr(parsed, "bozo", 0)
    bozo_exc = str(parsed.bozo_exception) if bozo else None
    error = bozo_exc if (bozo and not entries) else None
    new_items = []

    ex_cfg = config.load().get("extract", {}) or {}
    extract_enabled = ex_cfg.get("enabled", True) and (source.get("config_data") or {}).get("extract_full", True)
    rss_min_words = int(ex_cfg.get("rss_min_words", 120))
    max_extract = int(ex_cfg.get("max_per_fetch", 10))
    extracted = 0

    with db_conn:
        for entry in entries:
            guid = entry.get("id") or entry.get("link")
            if not guid or db.item_seen(db_conn, guid, source["id"]):
                continue

            content = _entry_content(entry)
            link = entry.get("link")
            # Thin feed entry → follow the link and pull the full body (sanity-guarded).
            cur_words = len(clean_text(content).split())
            if extract_enabled and link and extracted < max_extract and cur_words < rss_min_words:
                richer = extract.extract_body(link)
                if richer and richer.get("content") and \
                        len(clean_text(richer["content"]).split()) > cur_words:
                    content = richer["content"]
                    extracted += 1

            item_id = db.insert_item(
                db_conn,
                source["id"],
                entry.get("title") or entry.get("link") or guid,
                entry.get("link"),
                content,
                guid,
            )
            db.mark_seen(db_conn, guid, source["id"])
            new_items.append((item_id, content))
            items_new += 1

        db.update_source_fetched(db_conn, source["id"])
        db.log_fetch(db_conn, source["id"], len(entries), items_new, error)

    if summarize:
        for item_id, content in new_items:
            summary = summarizer.summarize(content, label=f"item:{item_id}")
            if summary:
                with db_conn:
                    db.set_item_summary(db_conn, item_id, summary)

    return {"source_id": source["id"], "items_found": len(entries), "items_new": items_new, "error": error}
