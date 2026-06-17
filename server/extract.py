"""Shared article-body extraction via trafilatura.

Used by both the on-demand item-save flow (`url_save.py`, render=True) and the fetchers
(rss/web/sitemap, static-only). The fetcher-facing helpers return None on failure
rather than raising — a fetch must never lose an item over a failed extraction.
"""

import logging
import re
from urllib.parse import urlparse

import requests

from server import config


logger = logging.getLogger(__name__)

# trafilatura's html output wraps the fragment in <html><body>…</body></html>;
# strip it so the detail view (renders content with | safe) gets a clean fragment.
_HTML_WRAPPER = re.compile(r"^\s*<html>\s*<body>\s*(.*?)\s*</body>\s*</html>\s*$", re.DOTALL)

# Browser UA for the Playwright render path only (JS sites block non-browser UAs).
_RENDER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
_DEFAULT_UA = "read-everything/1.0 (+https://github.com/berleary/read-everything)"


def _settings():
    cfg = config.load().get("extract", {}) or {}
    return cfg.get("user_agent") or _DEFAULT_UA, int(cfg.get("static_timeout", 15))


def enabled():
    return bool((config.load().get("extract", {}) or {}).get("enabled", True))


def extract_from_html(html, url, *, output_format="html"):
    """Extract an article body from pre-downloaded HTML (no network).

    Returns {title, content, source_name} or None. Never raises. `output_format`
    defaults to "html" for in-app display; the item-save flow passes "markdown".
    """
    try:
        return _extract(html, url, output_format)
    except Exception as exc:
        logger.warning("extract: parse failed for %s: %s", url, exc)
        return None


def extract_body(url, *, render=False, timeout=None, output_format="html"):
    """Fetch + extract an article body. Returns {title, content, source_name} or None.

    render=False → static fetch (no browser). render=True → Playwright render, with a
    static fallback. Never raises — the fetch path must keep existing content on failure.
    `output_format` defaults to "html" for display; the item-save flow passes "markdown".
    """
    ua, default_timeout = _settings()
    timeout = timeout or default_timeout
    html = None
    if render:
        try:
            html = _render_html(url, timeout_ms=timeout * 1000)
        except Exception as exc:
            logger.warning("extract: render failed for %s, falling back to static: %s", url, exc)
    if html is None:
        html = _static_fetch(url, ua, timeout)
    return extract_from_html(html, url, output_format=output_format)


def _extract(html, url, output_format="html"):
    import trafilatura

    if not html:
        return None
    body = trafilatura.extract(
        html,
        output_format=output_format,
        include_links=True,
        include_images=False,
        favor_recall=True,
    )
    if not body or not body.strip():
        return None
    if output_format == "html":
        m = _HTML_WRAPPER.match(body)
        if m:
            body = m.group(1).strip()
    metadata = trafilatura.extract_metadata(html)
    title = (metadata.title if metadata else None) or _fallback_title(url)
    source_name = metadata.sitename if metadata and metadata.sitename else urlparse(url).netloc
    return {"title": title, "content": body, "source_name": source_name}


def _static_fetch(url, user_agent, timeout):
    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": user_agent})
        resp.raise_for_status()
        return resp.text
    except Exception as exc:
        logger.warning("extract: static fetch failed for %s: %s", url, exc)
        return None


def _render_html(url, timeout_ms=30000):
    """Fetch URL with JS rendering via Playwright. Returns rendered HTML."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(user_agent=_RENDER_UA)
            page = ctx.new_page()
            page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            return page.content()
        finally:
            browser.close()


def _fallback_title(url):
    path = urlparse(url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1]
    return slug.replace("-", " ").replace("_", " ").title() or url
