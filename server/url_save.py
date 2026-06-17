"""Ad-hoc URL extraction for the on-demand item-save flow.

Fetches a single URL and returns an item-shaped dict ready for saver.save_item().
YouTube URLs get transcript extraction via the existing youtube fetcher helpers;
other URLs use trafilatura for article-body extraction.
"""

import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlparse


logger = logging.getLogger(__name__)

_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "youtu.be", "m.youtube.com"}
_YT_ID_PATTERN = re.compile(r"(?:v=|youtu\.be/|/embed/|/shorts/)([A-Za-z0-9_-]{11})")


def extract_url(url: str) -> dict:
    """Fetch URL and return {title, content, url, fetched_at, source_name}.

    Raises ValueError on extraction failure (unreachable URL, no extractable body,
    missing YouTube transcript, etc.).
    """
    fetched_at = datetime.now(timezone.utc).isoformat()
    if _is_youtube(url):
        return _extract_youtube(url, fetched_at)
    return _extract_article(url, fetched_at)


def _is_youtube(url: str) -> bool:
    return urlparse(url).netloc.lower() in _YOUTUBE_HOSTS


def _extract_youtube(url: str, fetched_at: str) -> dict:
    from server.fetchers import youtube as yt

    match = _YT_ID_PATTERN.search(url)
    if not match:
        raise ValueError(f"Could not extract YouTube video ID from {url}")
    video_id = match.group(1)

    transcript = yt._fetch_transcript(video_id)
    if not transcript:
        raise ValueError(f"No transcript available for YouTube video {video_id}")

    title = _youtube_title(video_id) or f"YouTube video {video_id}"
    content = yt._build_video_html(video_id, "", transcript)
    return {
        "title": title,
        "content": content,
        "url": url,
        "fetched_at": fetched_at,
        "source_name": "YouTube",
    }


def _youtube_title(video_id: str):
    import requests

    try:
        resp = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json().get("title")
    except Exception as exc:
        logger.warning("url_save: oembed failed for %s: %s", video_id, exc)
        return None


def _extract_article(url: str, fetched_at: str) -> dict:
    """Render + extract a full article body for the on-demand item-save flow.

    Delegates to the shared extractor (render=True). Unlike the fetch path, this
    surfaces failure to the user, so we raise on an empty extraction.
    """
    from server import extract

    result = extract.extract_body(url, render=True, output_format="markdown")
    if not result:
        raise ValueError(f"Could not extract article body from {url}")

    return {
        "title": result["title"],
        "content": result["content"],
        "url": url,
        "fetched_at": fetched_at,
        "source_name": result["source_name"],
    }
