import re
from datetime import datetime
from pathlib import Path

from fastapi.templating import Jinja2Templates

from server import db


BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _ordinal_suffix(n):
    if 11 <= (n % 100) <= 13:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _format_date(value):
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value)) if not isinstance(value, datetime) else value
        suffix = _ordinal_suffix(dt.day)
        return f"{dt.strftime('%B')} {dt.day}{suffix}, {dt.year}"
    except Exception:
        return str(value)


templates.env.filters["format_date"] = _format_date


def _strip_style_blocks(value):
    """Remove <style> and <script> blocks before striptags so their text content isn't shown in previews."""
    if not value:
        return value
    value = re.sub(r"<style[^>]*>.*?</style>", "", value, flags=re.DOTALL | re.IGNORECASE)
    value = re.sub(r"<script[^>]*>.*?</script>", "", value, flags=re.DOTALL | re.IGNORECASE)
    return value


templates.env.filters["strip_style_blocks"] = _strip_style_blocks


def collapse_batches(items, cap=1, min_run=2):
    """Collapse all items from the same source into one card per source.

    Groups items by source_id (not just consecutive runs). Sources appear in
    the order of their most-recent item (input is already fetched_at DESC).
    Within each group, the most recent item is shown and the rest collapse
    to a "+N more from X" link. Only call in multi-source views — on
    per-source pages the collapse target is the same view we're rendering.
    """
    groups = {}
    order = []
    for item in items:
        sid = item["source_id"]
        if sid not in groups:
            groups[sid] = []
            order.append(sid)
        groups[sid].append(item)

    rows = []
    for sid in order:
        group = groups[sid]
        if len(group) >= min_run:
            for item in group[:cap]:
                rows.append({"kind": "item", "item": item})
            rows.append({
                "kind": "batch_more",
                "source_id": sid,
                "source_name": group[0]["source_name"],
                "count": len(group) - cap,
            })
        else:
            for item in group:
                rows.append({"kind": "item", "item": item})
    return rows


def sidebar_context(conn, selected_source_id=None, view="all"):
    from server.fetchers import dispatcher, gmail, youtube

    return {
        "sources": db.get_sources(conn, view=view, must_read=(view == "must_read")),
        "view": view,
        "has_sources": bool(db.get_sources(conn)),
        "selected_source_id": selected_source_id,
        "fetch_state": dispatcher.get_fetch_state(),
        # OAuth is account-wide: surface a broken token once here rather than as
        # per-source degraded state (see gmail-global-auth-banner spec). Gmail and
        # YouTube share the Google token but use distinct scopes, so they can
        # diverge — flag each independently.
        "gmail_needs_reauth": gmail.get_auth_state() == "needs_auth",
        "youtube_needs_reauth": youtube.get_auth_state() == "needs_reauth",
    }


def page_context(request, conn, selected_source_id=None, view="all", **kwargs):
    context = {"request": request}
    context.update(sidebar_context(conn, selected_source_id=selected_source_id, view=view))
    context.update(kwargs)
    return context
