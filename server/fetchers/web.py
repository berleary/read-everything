"""web.py — Monitor non-RSS web pages for new articles.

Scrapes an index/listing page, extracts article links, then fetches each new
article's <title> and meta description. Stores a short card (description +
link to original) rather than importing full content. Only works for
server-rendered sites; JS-rendered pages will return zero items.
"""

import html
import logging
import time
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

from server import db, extract, summarizer


logger = logging.getLogger(__name__)

_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
_TIMEOUT = 15
_MAX_ARTICLES_PER_FETCH = 10

_EXCLUDE_PREFIXES = (
    "/tag/", "/author/", "/search", "/login", "/register",
    "/subscribe", "/subscriptions", "/my-library", "/topic/",
    "/sponsored/", "/webinar", "/email-newsletter",
)


def fetch(source, db_conn, summarize=False):
    """Scrape index URL, find new article links, store title + meta description.

    Returns: {"source_id", "items_found", "items_new", "error"}
    """
    source_id = source["id"]
    cfg = source["config_data"]
    watch_url = (cfg.get("url") or "").strip()

    result = {"source_id": source_id, "items_found": 0, "items_new": 0, "error": None}

    if not watch_url:
        err = "Web source has no url in config"
        result["error"] = err
        with db_conn:
            db.update_source_fetched(db_conn, source_id)
            db.log_fetch(db_conn, source_id, 0, 0, err)
        return result

    try:
        index_raw = _fetch(watch_url)
        if not index_raw:
            raise ValueError("Could not fetch %s" % watch_url)

        article_urls = _extract_article_urls(index_raw, watch_url)
        result["items_found"] = len(article_urls)
        logger.debug("web: %s — %d candidate links", source["name"], len(article_urls))

        if not article_urls:
            logger.warning(
                "web: no article links found for %s — page may be JS-rendered", source["name"]
            )
            with db_conn:
                db.update_source_fetched(db_conn, source_id)
                db.log_fetch(db_conn, source_id, 0, 0, None)
            return result

        items_new = 0
        new_items = []
        extract_full = extract.enabled() and (cfg or {}).get("extract_full", True)

        for url in article_urls[:_MAX_ARTICLES_PER_FETCH]:
            if db.item_seen(db_conn, url, source_id):
                continue

            t0 = time.monotonic()
            article_raw = _fetch(url)
            elapsed = time.monotonic() - t0

            if not article_raw:
                logger.debug("web: could not fetch %s", url)
                continue

            title = _extract_title(article_raw, url)
            content = None
            if extract_full:
                # Reuse the already-fetched HTML — no extra GET.
                extracted = extract.extract_from_html(article_raw, url)
                if extracted and extracted.get("content"):
                    content = extracted["content"] + "\n" + _read_original_link(url)
            if content is None:
                content = _build_content(article_raw, url)  # stub fallback

            logger.debug("web: fetched %s in %.1fs", url, elapsed)

            with db_conn:
                item_id = db.insert_item(db_conn, source_id, title, url, content, url)
                db.mark_seen(db_conn, url, source_id)

            new_items.append((item_id, content))
            items_new += 1

        result["items_new"] = items_new

        with db_conn:
            db.update_source_fetched(db_conn, source_id)
            db.log_fetch(db_conn, source_id, len(article_urls), items_new, None)

        if summarize:
            for item_id, content in new_items:
                summary = summarizer.summarize(content, label=f"item:{item_id}")
                if summary:
                    with db_conn:
                        db.set_item_summary(db_conn, item_id, summary)

        logger.info("web: %s — %d candidates, %d new", source["name"], len(article_urls), items_new)

    except Exception as exc:
        logger.exception("web: error fetching %s", source["name"])
        result["error"] = str(exc)
        with db_conn:
            db.update_source_fetched(db_conn, source_id)
            db.log_fetch(db_conn, source_id, 0, 0, str(exc))

    return result


# ── Helpers ───────────────────────────────────────────────────────────────────

def _fetch(url):
    """Fetch URL and return raw bytes. Returns None on failure."""
    try:
        resp = requests.get(url, timeout=_TIMEOUT, headers={"User-Agent": _USER_AGENT})
        resp.raise_for_status()
        return resp.content
    except Exception as exc:
        logger.warning("web: fetch failed for %s: %s", url, exc)
        return None


def _extract_article_urls(raw_bytes, base_url):
    """Extract article-like links from index page, normalised and deduplicated."""
    base = urlparse(base_url)
    base_domain = base.netloc
    watch_path = base.path.rstrip("/")

    soup = BeautifulSoup(raw_bytes, "html.parser")
    seen = set()
    results = []

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        if not href or href.startswith(("#", "mailto:", "javascript:")):
            continue

        full = urljoin(base_url, href)
        parsed = urlparse(full)

        # Same domain only (allow www. prefix variants)
        if parsed.netloc.lstrip("www.") != base_domain.lstrip("www."):
            continue

        # Canonical URL — strip query string and fragment
        canonical = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))

        if canonical in seen:
            continue

        path = parsed.path

        # Must be at least 2 path segments deeper than the watch path
        if path.count("/") < watch_path.count("/") + 2:
            continue
        if watch_path and not path.startswith(watch_path + "/"):
            continue

        if path in ("/", ""):
            continue

        if any(path.startswith(p) for p in _EXCLUDE_PREFIXES):
            continue

        seen.add(canonical)
        results.append(canonical)

    return results


def _extract_title(raw_bytes, url):
    """Extract title from <title> tag; fall back to URL slug."""
    soup = BeautifulSoup(raw_bytes, "html.parser")
    tag = soup.find("title")
    if tag:
        raw = tag.get_text(strip=True)
        for sep in (" | ", " - ", " — ", " :: "):
            if sep in raw:
                raw = raw.split(sep)[0].strip()
                break
        if raw:
            return raw

    path = urlparse(url).path.rstrip("/")
    slug = path.split("/")[-1]
    return slug.replace("-", " ").title()


def _extract_description(raw_bytes):
    """Extract meta description from og:description, description, or twitter:description."""
    soup = BeautifulSoup(raw_bytes, "html.parser")
    for attrs in (
        {"property": "og:description"},
        {"name": "description"},
        {"name": "twitter:description"},
    ):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content", "").strip():
            return tag["content"].strip()
    return ""


def _read_original_link(url):
    return '<p><a href="%s" target="_blank" rel="noopener">Read original →</a></p>' % html.escape(url)


def _build_content(raw_bytes, url):
    """Stub fallback content: meta description paragraph + read-original link."""
    desc = _extract_description(raw_bytes)
    parts = []
    if desc:
        parts.append("<p>%s</p>" % html.escape(desc))
    parts.append(_read_original_link(url))
    return "\n".join(parts)
