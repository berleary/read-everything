"""Vector search index — Qdrant, embeddings via the gateway.

SQLite stays the source of truth; this is a disposable index keyed by item id.
Indexing is a batch job (see scheduler) that embeds items where `embedded = 0`,
so it also backfills existing rows on first runs. Search embeds the query and
returns ranked item ids; the router hydrates from SQLite and unions with keyword
matches.
"""
import logging

import requests

from server import config, db, llm
from server.textclean import clean_text

logger = logging.getLogger(__name__)

_EMBED_CHARS = 4000  # title + lead is plenty; embed context is limited and CPU gateways are modest
_TIMEOUT = 120


def _cfg():
    return config.load()["search"]


def _base():
    return _cfg()["qdrant_url"].rstrip("/")


def _coll():
    return _cfg()["collection"]


def _qd(method, path, payload=None, timeout=_TIMEOUT):
    resp = requests.request(method, f"{_base()}{path}", json=payload, timeout=timeout)
    resp.raise_for_status()
    return resp.json() if resp.content else {}


def _item_text(item):
    return f"{item.get('title') or ''}. {clean_text(item.get('content') or '')}"[:_EMBED_CHARS]


def ensure_collection(dim):
    """Create the collection if absent (idempotent)."""
    try:
        requests.get(f"{_base()}/collections/{_coll()}", timeout=30).raise_for_status()
        return
    except requests.HTTPError:
        pass
    _qd("PUT", f"/collections/{_coll()}", {"vectors": {"size": dim, "distance": "Cosine"}})
    logger.info("search_index: created Qdrant collection %s (dim %d)", _coll(), dim)


def index_pending():
    """Embed + upsert all items where embedded=0, up to the per-run cap. Returns count indexed.

    Runs in a scheduler thread. Tolerant of gateway/Qdrant being down (logs and bails).
    """
    cfg = _cfg()
    batch, cap = cfg["index_batch"], cfg["index_max_per_run"]
    conn = db.get_connection()
    indexed = 0
    try:
        while indexed < cap:
            items = db.get_unembedded_items(conn, min(batch, cap - indexed))
            if not items:
                break
            texts = [_item_text(it) for it in items]
            try:
                vectors = llm.embed(texts)
            except Exception as exc:
                logger.warning("search_index: embed failed, stopping run: %s", exc)
                break
            ensure_collection(len(vectors[0]))
            points = [{"id": it["id"], "vector": v, "payload": {"item_id": it["id"]}}
                      for it, v in zip(items, vectors)]
            try:
                _qd("PUT", f"/collections/{_coll()}/points?wait=true", {"points": points})
            except Exception as exc:
                logger.warning("search_index: upsert failed, stopping run: %s", exc)
                break
            with conn:
                db.mark_items_embedded(conn, [it["id"] for it in items])
            indexed += len(items)
        if indexed:
            logger.info("search_index: indexed %d items (%d still pending)", indexed, db.count_unembedded(conn))
        return indexed
    finally:
        conn.close()


def search_ids(query_text, limit=None):
    """Embed the query and return ranked item ids from Qdrant. Raises on transport error
    (caller falls back to keyword search)."""
    limit = limit or _cfg()["top_n"]
    vector = llm.embed([query_text])[0]
    res = _qd("POST", f"/collections/{_coll()}/points/search",
              {"vector": vector, "limit": limit, "with_payload": True})
    return [hit["payload"]["item_id"] for hit in res.get("result", [])]
