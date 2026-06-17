import html
import json
import logging
import re
from datetime import UTC, datetime, timedelta

import feedparser

from server import db, summarizer
from server.fetchers import gmail


logger = logging.getLogger(__name__)

_YOUTUBE_FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
_VIDEO_ID_PATTERN = re.compile(r"[?&]v=([a-zA-Z0-9_-]{11})")
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
_DURATION_PATTERN = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")
_MIN_DURATION_SECONDS = 300
_AUTH_ERROR_MSG = "YouTube authorisation expired — reconnect on Settings"


def _has_youtube_scope(token_data):
    scopes = token_data.get("scopes")
    if isinstance(scopes, list):
        values = scopes
    else:
        values = [token_data.get("scope", "")]
    return any(gmail.YOUTUBE_SCOPE in (value or "") for value in values)


def get_auth_state():
    if not gmail.client_secret_path().exists():
        return "not_connected"
    if not gmail.token_path().exists():
        return "not_connected"

    try:
        token_data = json.loads(gmail.token_path().read_text(encoding="utf-8"))
    except Exception:
        return "needs_reauth"

    if not _has_youtube_scope(token_data):
        return "needs_reauth"

    credentials = gmail.load_credentials(refresh=False)
    if credentials and (credentials.valid or (credentials.expired and credentials.refresh_token)):
        return "connected"
    return "needs_reauth"


def _entry_published_at(entry):
    parsed = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
    if not parsed:
        return None
    return datetime(*parsed[:6], tzinfo=UTC)


def _video_id(entry):
    value = getattr(entry, "yt_videoid", None)
    if value:
        return value

    link = entry.get("link") or ""
    match = _VIDEO_ID_PATTERN.search(link)
    if match:
        return match.group(1)
    return None


def _strip_html(value):
    plain = _HTML_TAG_PATTERN.sub(" ", value or "")
    return re.sub(r"\s+", " ", plain).strip()


def _word_count(value):
    return len((value or "").split())


def _text_to_html(value):
    text = (value or "").strip()
    if not text:
        return ""
    blocks = [block.strip() for block in re.split(r"\n\s*\n", text) if block.strip()]
    if not blocks:
        blocks = [text]
    return "\n".join(f"<p>{html.escape(block)}</p>" for block in blocks)


def _parse_iso_duration(value):
    m = _DURATION_PATTERN.fullmatch(value or "")
    if not m:
        return 0
    h, mn, s = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mn * 60 + s


def _build_youtube_service():
    credentials = gmail.load_credentials(refresh=True)
    if credentials is None:
        return None
    from googleapiclient.discovery import build

    return build("youtube", "v3", credentials=credentials, cache_discovery=False)


def _video_durations(service, video_ids):
    if not service or not video_ids:
        return {}
    result = {}
    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i : i + 50]
        try:
            resp = service.videos().list(part="contentDetails", id=",".join(chunk)).execute()
        except Exception as exc:
            logger.warning("youtube: videos.list failed: %s", exc)
            return result
        for item in resp.get("items") or []:
            vid = item.get("id")
            dur = (item.get("contentDetails") or {}).get("duration", "")
            result[vid] = _parse_iso_duration(dur)
    return result


def _fetch_transcript(video_id):
    try:
        from youtube_transcript_api import YouTubeTranscriptApi

        api = YouTubeTranscriptApi()
        fetched = api.fetch(video_id, languages=["en", "en-US", "en-GB"])
        return " ".join(snippet.text for snippet in fetched)
    except Exception as exc:
        logger.debug("No transcript for %s: %s", video_id, exc)
        return None


def _build_video_html(video_id, description, transcript):
    parts = []
    parts.append(
        f'<div class="video-embed" style="position:relative;padding-bottom:56.25%;height:0;overflow:hidden;">'
        f'<iframe src="https://www.youtube.com/embed/{html.escape(video_id)}" '
        f'style="position:absolute;top:0;left:0;width:100%;height:100%;" '
        f'frameborder="0" allowfullscreen loading="lazy"></iframe></div>'
    )
    if description:
        parts.append(_text_to_html(description))
    if transcript:
        parts.append('<h2 class="transcript-heading">Video transcript</h2>')
        parts.append(_text_to_html(transcript))
    return "\n".join(parts)


def fetch(source, db_conn, summarize=False, youtube_service=None):
    if youtube_service is None and get_auth_state() != "connected":
        # Global OAuth failure — account-wide, not per-source. Surfaced once via
        # the sidebar banner; don't log it against this source (would falsely mark
        # a healthy source degraded). See gmail-global-auth-banner spec.
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": _AUTH_ERROR_MSG}

    channel_id = (source["config_data"].get("channel_id") or "").strip()
    if not channel_id:
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": "no channel_id"}

    parsed = feedparser.parse(_YOUTUBE_FEED_URL.format(channel_id=channel_id))
    entries = parsed.entries or []
    cutoff = datetime.now(UTC) - timedelta(days=7)
    items_new = 0
    new_items = []

    candidates = []
    for entry in entries:
        published_at = _entry_published_at(entry)
        if published_at and published_at < cutoff:
            continue
        video_id = _video_id(entry)
        if not video_id or db.item_seen(db_conn, video_id, source["id"]):
            continue
        candidates.append((entry, video_id))

    if youtube_service is None:
        youtube_service = _build_youtube_service()
    durations = _video_durations(youtube_service, [vid for _, vid in candidates])

    with db_conn:
        for entry, video_id in candidates:
            duration = durations.get(video_id)
            if duration is None or duration <= 0:
                # Duration lookup failed (no service, API error, or video missing
                # from response). Skip without marking seen so we retry next cycle
                # rather than silently letting a possible Short through.
                continue
            if duration < _MIN_DURATION_SECONDS:
                db.mark_seen(db_conn, video_id, source["id"])
                continue

            description = _strip_html(entry.get("summary", ""))
            transcript = (_fetch_transcript(video_id) or "").strip()

            if not description and _word_count(transcript) < 50:
                continue

            content = _build_video_html(video_id, description, transcript)
            summary_source = transcript or description

            item_id = db.insert_item(
                db_conn,
                source["id"],
                entry.get("title") or video_id,
                f"https://www.youtube.com/watch?v={video_id}",
                content,
                video_id,
            )
            db.mark_seen(db_conn, video_id, source["id"])
            new_items.append((item_id, summary_source))
            items_new += 1

        db.update_source_fetched(db_conn, source["id"])
        db.log_fetch(db_conn, source["id"], len(entries), items_new, None)

    for item_id, content in new_items:
        # Every YouTube video gets a detailed summary up front — watching is a
        # high time-cost, so we triage from the feed instead. This runs by default,
        # independent of the global summarize_on_fetch flag (which gates only the
        # cheap card-preview summary below). detailed_summarize raises on failure;
        # isolate it so one bad video never aborts the loop (✨ button = manual retry).
        try:
            detailed = summarizer.detailed_summarize(content)
        except Exception as exc:
            logger.warning("youtube: detailed summary failed for item %s: %s", item_id, exc)
            detailed = ""
        if detailed:
            with db_conn:
                db.set_item_detailed_summary(db_conn, item_id, detailed)

        # Cheap card-preview summary only when summaries-on-fetch is enabled.
        if summarize:
            summary = summarizer.summarize(content, label=f"item:{item_id}")
            if summary:
                with db_conn:
                    db.set_item_summary(db_conn, item_id, summary)

    return {"source_id": source["id"], "items_found": len(entries), "items_new": items_new, "error": None}


def _sync_subscriptions(db_conn):
    credentials = gmail.load_credentials(refresh=True)
    if credentials is None:
        return 0

    from googleapiclient.discovery import build

    service = build("youtube", "v3", credentials=credentials, cache_discovery=False)
    existing_channel_ids = {
        source["config_data"].get("channel_id")
        for source in db.get_sources(db_conn)
        if source["type"] == "youtube" and source["config_data"].get("channel_id")
    }

    created = 0
    request = service.subscriptions().list(part="snippet", mine=True, maxResults=50)
    while request is not None:
        response = request.execute()
        for item in response.get("items") or []:
            snippet = item.get("snippet") or {}
            channel_id = (((snippet.get("resourceId") or {}).get("channelId")) or "").strip()
            if not channel_id or channel_id in existing_channel_ids:
                continue

            title = (snippet.get("title") or channel_id).strip()
            with db_conn:
                db.insert_source(
                    db_conn,
                    title,
                    "youtube",
                    json.dumps({"channel_id": channel_id}),
                    "news",
                )
            existing_channel_ids.add(channel_id)
            created += 1

        request = service.subscriptions().list_next(request, response)

    return created


def fetch_all_youtube(db_conn, summarize=False):
    if get_auth_state() != "connected":
        logger.debug("youtube: token missing or missing youtube.readonly scope; skipping fetch")
        # Global OAuth failure — surfaced via the sidebar banner, not logged
        # per-source (see gmail-global-auth-banner spec).
        sources = [s for s in db.get_sources(db_conn, enabled_only=True) if s["type"] == "youtube"]
        return [{"source_id": s["id"], "items_found": 0, "items_new": 0, "error": _AUTH_ERROR_MSG} for s in sources]

    try:
        _sync_subscriptions(db_conn)
    except Exception as exc:
        logger.warning("youtube: subscription sync failed: %s", exc)
    youtube_service = _build_youtube_service()
    results = []
    for source in db.get_sources(db_conn, enabled_only=True):
        if source["type"] != "youtube":
            continue
        results.append(fetch(source, db_conn, summarize=summarize, youtube_service=youtube_service))
    return results
