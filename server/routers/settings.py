from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from server import db, ui


router = APIRouter()


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    conn = db.get_connection()
    try:
        context = ui.page_context(request, conn, view="all")
        context["fetch_errors"] = db.get_recent_fetch_errors(conn)
        context["gmail_blocklist"] = db.get_gmail_blocklist(conn)
        context["db_size_mb"] = db.get_db_size_mb(conn)
        return ui.templates.TemplateResponse("settings.html", context)
    finally:
        conn.close()


@router.get("/settings/gmail-blocklist", response_class=HTMLResponse)
async def gmail_blocklist_partial(request: Request):
    conn = db.get_connection()
    try:
        return ui.templates.TemplateResponse(
            "partials/gmail_blocklist.html",
            {"request": request, "gmail_blocklist": db.get_gmail_blocklist(conn)},
        )
    finally:
        conn.close()


@router.get("/settings/poor-sources", response_class=HTMLResponse)
async def poor_sources_partial(request: Request):
    conn = db.get_connection()
    try:
        return ui.templates.TemplateResponse(
            "partials/poor_sources.html",
            {"request": request, "poor_sources": db.get_poor_sources(conn)},
        )
    finally:
        conn.close()


@router.delete("/settings/poor-sources/{source_id}", response_class=HTMLResponse)
async def delete_poor_source(request: Request, source_id: int):
    conn = db.get_connection()
    try:
        source = db.get_source(conn, source_id)
        with conn:
            if source and source["type"] == "gmail":
                sender_email = (source["config_data"].get("email") or "").strip().lower()
                if sender_email:
                    db.add_to_gmail_blocklist(conn, sender_email, source["name"])
            db.delete_source(conn, source_id)
        return ui.templates.TemplateResponse(
            "partials/poor_sources.html",
            {"request": request, "poor_sources": db.get_poor_sources(conn)},
        )
    finally:
        conn.close()


@router.delete("/settings/gmail-blocklist/{sender_email:path}", response_class=HTMLResponse)
async def unblock_gmail_sender(request: Request, sender_email: str):
    conn = db.get_connection()
    try:
        with conn:
            db.remove_from_gmail_blocklist(conn, sender_email)
        return ui.templates.TemplateResponse(
            "partials/gmail_blocklist.html",
            {"request": request, "gmail_blocklist": db.get_gmail_blocklist(conn)},
        )
    finally:
        conn.close()
