import json
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from server import db, digest as digest_mod, ui

logger = logging.getLogger(__name__)

router = APIRouter()


def _render(request, conn, row, is_today, needs_generation, is_latest, partial):
    payload = json.loads(row["payload"]) if row else None
    context = ui.page_context(
        request, conn, view="digest",
        digest=payload,
        digest_date=row["digest_date"] if row else None,
        generated_at=row["generated_at"] if row else None,
        is_today=is_today,
        needs_generation=needs_generation,
        is_latest=is_latest,
    )
    template = "partials/digest_content.html" if partial else "digest.html"
    return ui.templates.TemplateResponse(template, context)


@router.get("/digest", response_class=HTMLResponse)
async def view_digest(request: Request, date: str | None = Query(default=None)):
    conn = db.get_connection()
    try:
        today = datetime.now(UTC).date().isoformat()
        latest = db.get_latest_digest(conn)
        if date:
            # Viewing a specific archived digest.
            row = db.get_digest(conn, date) or latest
        else:
            # Today's if present, else the most recent.
            row = db.get_digest(conn, today) or latest

        is_today = bool(row and row["digest_date"] == today)
        is_latest = bool(row and latest and row["digest_date"] == latest["digest_date"])
        needs_generation = (not date) and (not is_today) and bool(row)
        partial = request.headers.get("HX-Request") == "true"
        return _render(request, conn, row, is_today, needs_generation, is_latest, partial)
    finally:
        conn.close()


@router.get("/digest/archive", response_class=HTMLResponse)
async def archive(request: Request):
    conn = db.get_connection()
    try:
        today = datetime.now(UTC).date().isoformat()
        entries = []
        for row in db.get_recent_digests(conn):
            try:
                payload = json.loads(row["payload"])
            except (TypeError, json.JSONDecodeError):
                payload = {}
            idea = payload.get("idea_of_the_day") or {}
            counts = payload.get("counts") or {}
            entries.append({
                "digest_date": row["digest_date"],
                "is_today": row["digest_date"] == today,
                "idea_title": idea.get("title") or "",
                "ideas": counts.get("ideas", 0),
                "themes": len(payload.get("themes") or []),
                "set_aside": counts.get("set_aside", 0),
                "item_count": row["item_count"],
            })
        partial = request.headers.get("HX-Request") == "true"
        context = ui.page_context(request, conn, view="digest", entries=entries)
        template = "partials/digest_archive_content.html" if partial else "digest_archive.html"
        return ui.templates.TemplateResponse(template, context)
    finally:
        conn.close()


@router.post("/digest/regenerate", response_class=HTMLResponse)
async def regenerate_digest(request: Request):
    conn = db.get_connection()
    try:
        today = datetime.now(UTC).date().isoformat()
        try:
            digest_mod.generate_daily(force=True)
        except Exception as exc:
            logger.warning("digest: regenerate failed: %s", exc)
        row = db.get_digest(conn, today)
        return _render(request, conn, row, is_today=row is not None,
                       needs_generation=row is None, is_latest=True, partial=True)
    finally:
        conn.close()
