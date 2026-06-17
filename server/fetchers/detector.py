from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import feedparser
import requests
from bs4 import BeautifulSoup

from server.fetchers import web


_FEED_DISCOVERY_TIMEOUT = 8
_STATIC_CHECK_TIMEOUT = 10
_FEED_PATHS = (
    "/feed",
    "/feed.xml",
    "/rss",
    "/rss.xml",
    "/atom.xml",
    "/feeds/posts/default",
)
_FEED_TYPES = {"application/rss+xml", "application/atom+xml"}


def detect(url: str) -> dict:
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return {"feed_url": None, "fetch_method": "playwright"}

    feed_url = _detect_feed(url, parsed)
    if feed_url:
        return {"feed_url": feed_url, "fetch_method": "rss"}

    sitemap_url = _detect_news_sitemap(parsed)
    if sitemap_url:
        return {"feed_url": sitemap_url, "fetch_method": "sitemap"}

    if _supports_static_scrape(url):
        return {"feed_url": None, "fetch_method": "web"}

    return {"feed_url": None, "fetch_method": "playwright"}


def _detect_feed(url, parsed):
    root_url = f"{parsed.scheme}://{parsed.netloc}"
    candidates = {urljoin(root_url, path) for path in _FEED_PATHS}
    candidates.update(_alternate_feed_links(url))

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = {executor.submit(_probe_feed, candidate): candidate for candidate in candidates}
        for future in as_completed(futures):
            candidate = futures[future]
            try:
                if future.result():
                    return candidate
            except Exception:
                continue

    return None


def _alternate_feed_links(url):
    raw = _fetch(url, _FEED_DISCOVERY_TIMEOUT)
    if not raw:
        return set()

    soup = BeautifulSoup(raw, "html.parser")
    head = soup.head
    if head is None:
        return set()

    results = set()
    for tag in head.find_all("link", href=True):
        rel = {value.lower() for value in tag.get("rel") or []}
        type_ = (tag.get("type") or "").strip().lower()
        if "alternate" not in rel or type_ not in _FEED_TYPES:
            continue
        results.add(urljoin(url, tag["href"].strip()))
    return results


def _probe_feed(url):
    raw = _fetch(url, _FEED_DISCOVERY_TIMEOUT)
    if not raw:
        return False

    parsed = feedparser.parse(raw)
    return bool(parsed.entries)


def _detect_news_sitemap(parsed):
    sitemap_url = f"{parsed.scheme}://{parsed.netloc}/sitemap.xml"
    root = _fetch_xml(sitemap_url, _FEED_DISCOVERY_TIMEOUT)
    if root is None:
        return None

    if _tag_name(root) == "sitemapindex":
        for child_url in _sitemap_urls(root):
            if "news" not in child_url.lower():
                continue
            news_root = _fetch_xml(child_url, _FEED_DISCOVERY_TIMEOUT)
            if news_root is not None and _has_news_entries(news_root):
                return child_url
        return None

    if _tag_name(root) == "urlset" and _has_news_entries(root):
        return sitemap_url

    return None


def _supports_static_scrape(url):
    raw = _fetch(url, _STATIC_CHECK_TIMEOUT)
    if not raw:
        return False
    return len(web._extract_article_urls(raw, url)) >= 3


def _fetch(url, timeout):
    try:
        response = requests.get(url, timeout=timeout, headers={"User-Agent": web._USER_AGENT})
        response.raise_for_status()
        return response.content
    except Exception:
        return None


def _fetch_xml(url, timeout):
    raw = _fetch(url, timeout)
    if not raw:
        return None

    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        return None


def _sitemap_urls(root):
    results = []
    for child in root:
        if _tag_name(child) != "sitemap":
            continue
        for grandchild in child:
            if _tag_name(grandchild) == "loc" and (grandchild.text or "").strip():
                results.append(grandchild.text.strip())
    return results


def _has_news_entries(root):
    return any(_tag_name(node) == "news" for node in root.iter())


def _tag_name(node):
    return node.tag.rsplit("}", 1)[-1]
