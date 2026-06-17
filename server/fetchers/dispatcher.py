import logging
import threading
from datetime import UTC, datetime

from server import config, db
from server.fetchers import gmail, openalex, reddit, rss, sitemap, web, youtube


logger = logging.getLogger(__name__)

_state_lock = threading.Lock()

def _init_last_fetched():
    try:
        conn = db.get_connection()
        try:
            return db.get_last_fetched(conn)
        finally:
            conn.close()
    except Exception:
        return None

_fetch_state = {"running": False, "last_fetched": _init_last_fetched(), "last_error": None}


def _format_last_fetched(value):
    if value is None:
        return "never"

    delta = datetime.now(UTC) - value
    seconds = int(delta.total_seconds())
    if seconds < 5:
        return "just now"
    if seconds < 60:
        return f"{seconds}s ago"

    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"

    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"

    days = hours // 24
    return f"{days}d ago"


def get_fetch_state():
    with _state_lock:
        state = dict(_fetch_state)

    state["last_fetched_label"] = _format_last_fetched(state["last_fetched"])
    return state


def _begin_run():
    with _state_lock:
        if _fetch_state["running"]:
            return False
        _fetch_state["running"] = True
        _fetch_state["last_error"] = None
    return True


def claim_run():
    return _begin_run()


def _finish_run(last_error=None):
    with _state_lock:
        _fetch_state["running"] = False
        _fetch_state["last_fetched"] = datetime.now(UTC)
        _fetch_state["last_error"] = last_error


def fetch_source(source_id, db_conn, summarize=False):
    source = db.get_source(db_conn, source_id)
    if source is None:
        return {"source_id": source_id, "items_found": 0, "items_new": 0, "error": "Source not found"}

    try:
        if source["type"] == "gmail":
            return gmail.fetch(source, db_conn, summarize=summarize)
        if source["type"] == "openalex":
            return openalex.fetch(source, db_conn, summarize=summarize)
        if source["type"] == "reddit":
            return reddit.fetch(source, db_conn, summarize=summarize)
        if source["type"] == "rss":
            return rss.fetch(source, db_conn, summarize=summarize)
        if source["type"] == "youtube":
            return youtube.fetch(source, db_conn, summarize=summarize)
        if source["type"] == "web":
            method = source["config_data"].get("fetch_method", "web")
            if method == "sitemap":
                return sitemap.fetch(source, db_conn, summarize=summarize)
            if method == "playwright":
                return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": None}
            result = web.fetch(source, db_conn, summarize=summarize)
            if result.get("error"):
                with db_conn:
                    promoted = db.promote_to_playwright_if_degraded(db_conn, source["id"])
                if promoted:
                    logger.info(
                        "dispatcher: promoted source %s (%s) to playwright after consecutive errors",
                        source["id"], source["name"],
                    )
            return result

        raise ValueError(f"Unsupported source type: {source['type']}")
    except Exception as exc:
        logger.exception("Fetch failed for source %s", source_id)
        with db_conn:
            db.log_fetch(db_conn, source_id, 0, 0, str(exc))
        return {"source_id": source_id, "items_found": 0, "items_new": 0, "error": str(exc)}


def fetch_all(db_conn, summarize=False):
    results = []
    for source in db.get_sources(db_conn, enabled_only=True):
        # gmail and youtube are handled by their dedicated orchestrators below;
        # skipping here prevents double-fetching and inflated fetch_count
        if source["type"] in ("gmail", "youtube"):
            continue
        results.append(fetch_source(source["id"], db_conn, summarize=summarize))
    results.extend(gmail.fetch_gmail_inbox(db_conn, summarize=summarize))
    results.extend(youtube.fetch_all_youtube(db_conn, summarize=summarize))
    return results


def run_fetch_all_job():
    if not _begin_run():
        return None

    return run_claimed_fetch_all_job()


def run_claimed_fetch_all_job():
    try:
        cfg = config.load()
        summarize = bool(cfg.get("summarize_on_fetch"))
        conn = db.get_connection()
        try:
            results = fetch_all(conn, summarize=summarize)
        finally:
            conn.close()

        errors = [result["error"] for result in results if result["error"]]
        _finish_run(errors[0] if errors else None)
        return results
    except Exception as exc:
        logger.exception("Fetch-all job failed")
        _finish_run(str(exc))
        return None
