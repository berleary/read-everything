import asyncio
import json
import re
from urllib.parse import urlparse

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from server import db, ui
from server.fetchers import detector, dispatcher


router = APIRouter()

_SUBREDDIT_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,21}$")


def _extract_subreddit(value):
    cleaned = (value or "").strip()
    if not cleaned:
        return None

    cleaned = re.sub(r"^(?:https?://)?(?:www\.)?reddit\.com/r/", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^r/", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.split("?", 1)[0].strip().strip("/")
    cleaned = cleaned.split("/", 1)[0].strip()
    if not _SUBREDDIT_PATTERN.fullmatch(cleaned):
        return None
    return cleaned


def _sidebar_response(request, conn, selected_source_id=None, view="all"):
    return ui.templates.TemplateResponse(
        "partials/sidebar_sources.html",
        {
            "request": request,
            **ui.sidebar_context(conn, selected_source_id=selected_source_id, view=view),
        },
    )


def _fetch_status_response(request, conn, selected_source_id=None, view="all"):
    return ui.templates.TemplateResponse(
        "partials/fetch_status.html",
        {
            "request": request,
            "view": view,
            "fetch_state": dispatcher.get_fetch_state(),
            "sidebar_context": ui.sidebar_context(
                conn,
                selected_source_id=selected_source_id,
                view=view,
            ),
        },
    )


def _render_items_response(request, conn, source):
    items = db.get_items(conn, source["id"])
    if request.headers.get("HX-Request") == "true":
        return ui.templates.TemplateResponse(
            "partials/item_cards.html",
            {"request": request, "source": source, "items": items, "fetch_state": dispatcher.get_fetch_state()},
        )

    context = ui.page_context(
        request,
        conn,
        selected_source_id=source["id"],
        source=source,
        items=items,
    )
    return ui.templates.TemplateResponse("index.html", context)


def _detected_message(value):
    return {
        "rss": "Auto-detected: RSS feed",
        "web": "Auto-detected: web scraping",
        "playwright": "Auto-detected: Playwright required (fetched separately)",
        "sitemap": "Auto-detected: news sitemap",
        "reddit": "Auto-detected: Reddit",
    }.get(value)


def _render_source_edit(request, conn, source, error=None):
    return ui.templates.TemplateResponse(
        "sources_edit.html",
        ui.page_context(
            request,
            conn,
            selected_source_id=source["id"],
            source=source,
            error=error,
            detected_message=_detected_message(request.query_params.get("detected")),
        ),
    )


@router.get("/sources", response_class=HTMLResponse)
async def sources_index(request: Request):
    return RedirectResponse(url="/feed", status_code=303)


@router.get("/sidebar/sources", response_class=HTMLResponse)
async def sidebar_sources(request: Request, view: str = "all"):
    conn = db.get_connection()
    try:
        return ui.templates.TemplateResponse(
            "partials/source_list.html",
            {
                "request": request,
                "sources": db.get_sources(conn, view=view, must_read=(view == "must_read")),
                "selected_source_id": None,
                "view": view,
                "suppress_view_tabs_oob": False,
            },
        )
    finally:
        conn.close()


@router.get("/sources/new", response_class=HTMLResponse)
async def sources_new(request: Request):
    conn = db.get_connection()
    try:
        return ui.templates.TemplateResponse(
            "sources_new.html",
            ui.page_context(request, conn),
        )
    finally:
        conn.close()


@router.post("/sources")
async def create_source(
    request: Request,
    name: str = Form(default=""),
    url: str = Form(default=""),
    type_: str = Form(default="", alias="type"),
):
    clean_name = name.strip()
    clean_url = url.strip()
    clean_type = type_.strip()

    conn = db.get_connection()
    try:
        error = None
        config_json = None
        fetch_method = None
        detected_label = None
        source_type = "web"

        if clean_type == "gmail":
            config_json = json.dumps({})
            source_type = "gmail"
        elif not clean_url:
            error = "A URL is required."
        else:
            subreddit = _extract_subreddit(clean_url)
            if subreddit is not None:
                source_type = "reddit"
                config_json = json.dumps({"subreddit": subreddit})
                detected_label = "reddit"
                if not clean_name:
                    clean_name = f"r/{subreddit}"
            elif clean_url.lower().startswith("openalex:"):
                query = clean_url[len("openalex:"):].strip()
                if not query:
                    error = "Enter a search query after 'openalex:' (e.g. openalex:artificial intelligence)."
                else:
                    source_type = "openalex"
                    config_json = json.dumps({"query": query})
                    if not clean_name:
                        clean_name = f"OpenAlex: {query}"
            elif not clean_url.startswith("http"):
                error = "Enter a valid URL starting with http."
            else:
                detected = await asyncio.to_thread(detector.detect, clean_url)
                fetch_method = detected["fetch_method"]
                stored_url = detected["feed_url"] or clean_url
                config_json = json.dumps({"url": stored_url, "fetch_method": fetch_method})
                source_type = "rss" if fetch_method == "rss" else "web"
                detected_label = fetch_method
                if not clean_name:
                    clean_name = urlparse(clean_url).netloc.lstrip("www.")

        if not error and not clean_name:
            error = "Could not determine a name — please enter one."

        if error:
            context = ui.page_context(request, conn)
            context.update({"name": clean_name, "url": clean_url, "error": error})
            return ui.templates.TemplateResponse("sources_new.html", context, status_code=400)

        with conn:
            source_id = db.insert_source(
                conn,
                clean_name,
                source_type,
                config_json,
                fetch_method=fetch_method,
            )

        redirect_url = f"/sources/{source_id}"
        if detected_label:
            redirect_url = f"{redirect_url}?detected={detected_label}"
        return RedirectResponse(url=redirect_url, status_code=303)
    finally:
        conn.close()


@router.delete("/sources/{source_id}", response_class=HTMLResponse)
async def delete_source(request: Request, source_id: int):
    conn = db.get_connection()
    try:
        source = db.get_source(conn, source_id)
        with conn:
            if source and source["type"] == "gmail":
                sender_email = (source["config_data"].get("email") or "").strip().lower()
                if sender_email:
                    db.add_to_gmail_blocklist(conn, sender_email, source["name"])
            db.delete_source(conn, source_id)
        return _sidebar_response(request, conn)
    finally:
        conn.close()


@router.get("/sources/{source_id}", response_class=HTMLResponse)
async def source_detail(request: Request, source_id: int):
    conn = db.get_connection()
    try:
        source = db.get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        return _render_source_edit(request, conn, source)
    finally:
        conn.close()


@router.get("/sources/{source_id}/edit", response_class=HTMLResponse)
async def edit_source(request: Request, source_id: int):
    conn = db.get_connection()
    try:
        source = db.get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        return _render_source_edit(request, conn, source)
    finally:
        conn.close()


@router.post("/sources/{source_id}/edit")
async def update_source(
    request: Request,
    source_id: int,
    name: str = Form(...),
    url: str = Form(default=""),
    enabled: str | None = Form(default=None),
    must_read: str | None = Form(default=None),
):
    clean_name = name.strip()
    clean_url = url.strip()

    conn = db.get_connection()
    try:
        source = db.get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")

        error = None
        config_json = source["config"]
        source_config_url = clean_url

        if not clean_name:
            error = "Name is required."
        elif source["type"] in ("youtube", "gmail"):
            source_config_url = source["config_url"]
        elif source["type"] == "reddit":
            subreddit = _extract_subreddit(clean_url)
            if subreddit is None:
                error = "Enter a subreddit name (letters, numbers, underscores only)."
            else:
                config_json = json.dumps({"subreddit": subreddit})
                source_config_url = subreddit
        elif source["type"] == "openalex":
            query = clean_url.strip()
            if not query:
                error = "Search query is required."
            else:
                config_json = json.dumps({"query": query})
                source_config_url = query
        else:
            if not clean_url or not clean_url.startswith("http"):
                error = "Name and a valid http URL are required."
            else:
                config_data = dict(source["config_data"])
                config_data["url"] = clean_url
                if source.get("fetch_method") and "fetch_method" not in config_data:
                    config_data["fetch_method"] = source["fetch_method"]
                config_json = json.dumps(config_data)

        if error:
            source = dict(source)
            source["name"] = clean_name
            source["config_url"] = source_config_url
            source["enabled"] = 1 if enabled else 0
            source["must_read"] = 1 if must_read else 0
            context = ui.page_context(
                request,
                conn,
                selected_source_id=source_id,
                source=source,
                error=error,
            )
            return ui.templates.TemplateResponse("sources_edit.html", context, status_code=400)

        with conn:
            db.update_source(
                conn,
                source_id,
                clean_name,
                config_json,
                1 if enabled else 0,
                bool(must_read),
            )
        return RedirectResponse(url=f"/sources/{source_id}/items", status_code=303)
    finally:
        conn.close()


@router.get("/sources/{source_id}/items", response_class=HTMLResponse)
async def source_items(request: Request, source_id: int):
    conn = db.get_connection()
    try:
        source = db.get_source(conn, source_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found")
        return _render_items_response(request, conn, source)
    finally:
        conn.close()


@router.post("/fetch/all", response_class=HTMLResponse)
async def fetch_all_sources(request: Request, view: str = Form(default="all")):
    if dispatcher.claim_run():
        request.app.state.fetch_task = asyncio.create_task(asyncio.to_thread(dispatcher.run_claimed_fetch_all_job))

    conn = db.get_connection()
    try:
        return _fetch_status_response(request, conn, view=view)
    finally:
        conn.close()


@router.get("/fetch/status", response_class=HTMLResponse)
async def fetch_status(request: Request, view: str = Query(default="all")):
    conn = db.get_connection()
    try:
        return _fetch_status_response(request, conn, view=view)
    finally:
        conn.close()
