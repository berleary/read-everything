import logging

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from server import db, search_index, ui

logger = logging.getLogger(__name__)
router = APIRouter()


def _hybrid_search(conn, q):
    """Semantic ranking (Qdrant) unioned with keyword (LIKE) matches.

    Semantic hits lead (ordered by similarity); keyword-only matches follow so exact
    term/name lookups still surface. Falls back to keyword-only if the gateway/Qdrant
    is unavailable — search never hard-fails.
    """
    semantic = []
    try:
        ids = search_index.search_ids(q)
        semantic = db.get_items_by_ids(conn, ids)  # ranked; stale ids dropped at hydration
    except Exception as exc:
        logger.warning("search: semantic path failed, keyword-only: %s", exc)

    keyword = db.search_items(conn, q)
    seen = {it["id"] for it in semantic}
    return semantic + [it for it in keyword if it["id"] not in seen]


@router.get("/search", response_class=HTMLResponse)
async def search(request: Request, q: str = Query(default="")):
    q = q.strip()
    conn = db.get_connection()
    try:
        items = _hybrid_search(conn, q) if q else []
        rows = [{"kind": "item", "item": item} for item in items]
        context = ui.page_context(
            request,
            conn,
            view="all",
            rows=rows,
            has_items=bool(items),
            search_q=q,
            suppress_feed_oob=False,
        )
        if request.headers.get("HX-Request") == "true":
            return ui.templates.TemplateResponse("partials/feed_content.html", context)
        return ui.templates.TemplateResponse("feed.html", context)
    finally:
        conn.close()
