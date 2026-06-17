import html
import logging
import xml.etree.ElementTree as ET
from urllib.parse import urlparse, urlunparse

import requests

from server import db, extract, summarizer
from server.fetchers import web


logger = logging.getLogger(__name__)

_TIMEOUT = 15
_MAX_ARTICLES_PER_FETCH = 10


def fetch(source, db_conn, summarize=False):
    source_id = source["id"]
    cfg = source["config_data"]
    sitemap_url = (cfg.get("url") or "").strip()

    result = {"source_id": source_id, "items_found": 0, "items_new": 0, "error": None}

    if not sitemap_url:
        err = "Sitemap source has no url in config"
        result["error"] = err
        with db_conn:
            db.update_source_fetched(db_conn, source_id)
            db.log_fetch(db_conn, source_id, 0, 0, err)
        return result

    try:
        raw = _fetch(sitemap_url)
        if not raw:
            raise ValueError("Could not fetch %s" % sitemap_url)

        entries = _extract_entries(raw)
        result["items_found"] = len(entries)

        items_new = 0
        new_items = []
        extract_full = extract.enabled() and (cfg or {}).get("extract_full", True)

        for article_url, sitemap_title in entries:
            if items_new >= _MAX_ARTICLES_PER_FETCH:
                break

            canonical_url = _canonical_url(article_url)
            if not canonical_url or db.item_seen(db_conn, canonical_url, source_id):
                continue

            article_raw = _fetch(canonical_url)
            if not article_raw:
                continue

            title = (sitemap_title or "").strip() or web._extract_title(article_raw, canonical_url)
            content = None
            if extract_full:
                extracted = extract.extract_from_html(article_raw, canonical_url)
                if extracted and extracted.get("content"):
                    content = extracted["content"] + "\n" + web._read_original_link(canonical_url)
            if content is None:
                content = _build_content(web._extract_description(article_raw), canonical_url)

            with db_conn:
                item_id = db.insert_item(db_conn, source_id, title, canonical_url, content, canonical_url)
                db.mark_seen(db_conn, canonical_url, source_id)

            new_items.append((item_id, content))
            items_new += 1

        result["items_new"] = items_new

        with db_conn:
            db.update_source_fetched(db_conn, source_id)
            db.log_fetch(db_conn, source_id, len(entries), items_new, None)

        if summarize:
            for item_id, content in new_items:
                summary = summarizer.summarize(content, label=f"item:{item_id}")
                if summary:
                    with db_conn:
                        db.set_item_summary(db_conn, item_id, summary)

    except Exception as exc:
        logger.exception("sitemap: error fetching %s", source["name"])
        result["error"] = str(exc)
        with db_conn:
            db.update_source_fetched(db_conn, source_id)
            db.log_fetch(db_conn, source_id, 0, 0, str(exc))

    return result


def _fetch(url):
    try:
        response = requests.get(url, timeout=_TIMEOUT, headers={"User-Agent": web._USER_AGENT})
        response.raise_for_status()
        return response.content
    except Exception as exc:
        logger.warning("sitemap: fetch failed for %s: %s", url, exc)
        return None


def _extract_entries(raw):
    root = ET.fromstring(raw)
    results = []

    for node in root:
        if _tag_name(node) != "url":
            continue

        loc = None
        news_title = None

        for child in node:
            tag = _tag_name(child)
            if tag == "loc" and (child.text or "").strip():
                loc = child.text.strip()
            elif tag == "news":
                for grandchild in child.iter():
                    if _tag_name(grandchild) == "title" and (grandchild.text or "").strip():
                        news_title = grandchild.text.strip()
                        break

        if loc and any(_tag_name(child) == "news" for child in node):
            results.append((loc, news_title))

    return results


def _build_content(description, url):
    parts = []
    if description:
        parts.append("<p>%s</p>" % html.escape(description))
    parts.append(
        '<p><a href="%s" target="_blank" rel="noopener">Read original →</a></p>'
        % html.escape(url)
    )
    return "\n".join(parts)


def _canonical_url(url):
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return None
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))


def _tag_name(node):
    return node.tag.rsplit("}", 1)[-1]
