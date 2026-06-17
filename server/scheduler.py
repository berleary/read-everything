import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from server import config, db
from server.fetchers import dispatcher

logger = logging.getLogger(__name__)


def _trim_housekeeping_job():
    conn = db.get_connection()
    try:
        with conn:
            db.trim_items(conn)
            db.trim_fetch_log(conn)
    finally:
        conn.close()


def _index_job():
    from server import search_index

    try:
        search_index.index_pending()
    except Exception as exc:
        logger.warning("scheduler: vector index job failed: %s", exc)


def _daily_digest_job():
    from server import digest

    cfg = config.load()["digest"]
    if not cfg.get("enabled", True):
        return
    try:
        digest.generate_daily()
    except Exception as exc:
        logger.warning("scheduler: daily digest job failed: %s", exc)
        return
    # Clean slate: once the morning digest captures the day's reading, clear the
    # feed so the user starts fresh. Only after a successful generate.
    if cfg.get("mark_read_after", True):
        conn = db.get_connection()
        try:
            with conn:
                db.mark_all_read(conn)
        finally:
            conn.close()


def start():
    scheduler = BackgroundScheduler()
    scheduler.add_job(
        dispatcher.run_fetch_all_job,
        IntervalTrigger(hours=1),
        id="fetch-all-sources",
        replace_existing=True,
    )
    scheduler.add_job(
        _trim_housekeeping_job,
        IntervalTrigger(hours=24),
        id="trim-fetch-log",
        replace_existing=True,
    )
    scheduler.add_job(
        _index_job,
        IntervalTrigger(minutes=config.load()["search"].get("index_interval_minutes", 15)),
        id="vector-index",
        replace_existing=True,
    )
    digest_cfg = config.load()["digest"]
    if digest_cfg.get("enabled", True):
        scheduler.add_job(
            _daily_digest_job,
            CronTrigger(
                hour=digest_cfg.get("run_hour", 7),
                minute=digest_cfg.get("run_minute", 30),
                timezone=digest_cfg.get("timezone", "Europe/Dublin"),
            ),
            id="daily-digest",
            replace_existing=True,
        )
    scheduler.start()
    return scheduler


def stop(scheduler):
    if scheduler is not None:
        scheduler.shutdown(wait=False)
