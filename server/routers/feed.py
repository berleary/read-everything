from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from server import db, ui


router = APIRouter()


@router.get("/feed", response_class=HTMLResponse)
async def feed(request: Request, view: str = Query(default="all")):
    conn = db.get_connection()
    try:
        items = db.get_all_items(conn, view=view)
        rows = ui.collapse_batches(items)
        if request.headers.get("HX-Request") == "true":
            return ui.templates.TemplateResponse(
                "partials/feed_content.html",
                ui.page_context(request, conn, view=view, rows=rows, has_items=bool(items), suppress_feed_oob=False),
            )

        return ui.templates.TemplateResponse(
            "feed.html",
            ui.page_context(request, conn, view=view, rows=rows, has_items=bool(items)),
        )
    finally:
        conn.close()
