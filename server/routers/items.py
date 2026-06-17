import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from server import db, saver, summarizer, ui, url_save
from server.fetchers import dispatcher


logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/items/{item_id}", response_class=HTMLResponse)
async def item_detail(request: Request, item_id: int):
    conn = db.get_connection()
    try:
        item = db.get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Item not found")
        return ui.templates.TemplateResponse("partials/item_detail.html", {"request": request, "item": item})
    finally:
        conn.close()


@router.post("/items/{item_id}/read", response_class=HTMLResponse)
async def mark_item_read(request: Request, item_id: int):
    conn = db.get_connection()
    try:
        item = db.get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Item not found")
        with conn:
            db.mark_read(conn, item_id)
        source = db.get_source(conn, item["source_id"])
        return ui.templates.TemplateResponse(
            "partials/source_badge_oob.html", {"request": request, "source": source}
        )
    finally:
        conn.close()


@router.post("/items/{item_id}/save", response_class=HTMLResponse)
async def save_item(request: Request, item_id: int):
    conn = db.get_connection()
    try:
        item = db.get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Item not found")
        if not item["saved"]:
            if item.get("source_type") in ("rss", "web") and item.get("url"):
                try:
                    extracted = await asyncio.to_thread(url_save.extract_url, item["url"])
                    if extracted.get("content"):
                        item["content"] = extracted["content"]
                except Exception as exc:
                    logger.warning(
                        "items.save: re-extract failed for %s, using stored content: %s",
                        item["url"], exc,
                    )
            path = saver.save_item(item)
            with conn:
                db.mark_saved(conn, item_id, path=path)
            item = db.get_item(conn, item_id)
        return ui.templates.TemplateResponse("partials/item_detail.html", {"request": request, "item": item})
    finally:
        conn.close()


@router.post("/items/{item_id}/signal", response_class=HTMLResponse)
async def item_signal(request: Request, item_id: int, delta: int = Query(...)):
    conn = db.get_connection()
    try:
        item = db.get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Item not found")
        with conn:
            db.apply_signal(conn, item["source_id"], delta)
        item = db.get_item(conn, item_id)
        return ui.templates.TemplateResponse("partials/item_detail.html", {"request": request, "item": item})
    finally:
        conn.close()


@router.post("/items/{item_id}/detailed-summary", response_class=HTMLResponse)
async def item_detailed_summary(request: Request, item_id: int):
    conn = db.get_connection()
    try:
        item = db.get_item(conn, item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Item not found")
        content = item.get("content") or item.get("summary") or ""
        text = await asyncio.to_thread(summarizer.detailed_summarize, content)
        with conn:
            db.set_item_detailed_summary(conn, item_id, text)
        item = db.get_item(conn, item_id)
        if item.get("saved") and item.get("saved_path"):
            # Full rewrite — clobbers any external edits to the saved file by design.
            saver.save_item(item, existing_path=item["saved_path"])
        return ui.templates.TemplateResponse("partials/item_detail.html", {"request": request, "item": item})
    finally:
        conn.close()


@router.post("/items/mark-all-read", response_class=HTMLResponse)
async def mark_all_read(
    request: Request,
    source_id: Optional[int] = Form(default=None),
    view: Optional[str] = Form(default=None),
):
    conn = db.get_connection()
    try:
        with conn:
            db.mark_all_read(conn, source_id=source_id, view=view)

        if source_id is not None:
            source = db.get_source(conn, source_id)
            if source is None:
                raise HTTPException(status_code=404, detail="Source not found")
            items = db.get_items(conn, source_id)
            return ui.templates.TemplateResponse(
                "partials/item_cards.html",
                {"request": request, "source": source, "items": items, "fetch_state": dispatcher.get_fetch_state()},
            )

        items = db.get_all_items(conn, view=view)
        rows = ui.collapse_batches(items)
        return ui.templates.TemplateResponse(
            "partials/feed_content.html",
            ui.page_context(request, conn, view=view or "all", rows=rows, has_items=bool(items), suppress_feed_oob=False),
        )
    finally:
        conn.close()
