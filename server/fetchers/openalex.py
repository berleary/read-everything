import html
import json
import logging
import math
from datetime import UTC, datetime, timedelta
from urllib import error, parse, request

from server import config, db, llm


logger = logging.getLogger(__name__)

_API_BASE = "https://api.openalex.org/works"
_USER_AGENT = "ReadEverything/1.0 (personal-aggregator)"
_RANK_CHARS = 2000  # title + abstract slice fed to the embedder


def _reconstruct_abstract(inverted_index):
    if not inverted_index:
        return ""
    word_at = {}
    for word, positions in inverted_index.items():
        for pos in positions:
            word_at[pos] = word
    return " ".join(word_at[i] for i in sorted(word_at))


def _paper_url(paper):
    loc = paper.get("primary_location") or {}
    if loc.get("landing_page_url"):
        return loc["landing_page_url"]
    oa = paper.get("open_access") or {}
    if oa.get("oa_url"):
        return oa["oa_url"]
    doi = paper.get("doi") or ""
    if doi:
        return doi if doi.startswith("http") else f"https://doi.org/{doi}"
    return ""


def _paper_id(paper):
    """Stable cross-day dedup key — the OpenAlex work id (falls back to DOI / norm title)."""
    if paper.get("id"):
        return paper["id"]
    if paper.get("doi"):
        return paper["doi"]
    return "openalex-title:" + "".join(c for c in (paper.get("title") or "").lower() if c.isalnum() or c == " ").strip()


def _fetch_works(query, days_back, per_page=75):
    from_date = (datetime.now(UTC) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    filter_str = (
        f"abstract.search:{query},"
        f"from_publication_date:{from_date},"
        f"to_publication_date:{today},"
        f"open_access.is_oa:true,"
        f"primary_location.is_oa:true,"
        f"language:en,"
        f"type:article"
    )
    params = parse.urlencode({
        "filter": filter_str,
        "sort": "relevance_score:desc",
        "per_page": str(per_page),
        "select": "id,title,publication_date,primary_location,abstract_inverted_index,open_access,doi,relevance_score",
    })
    req = request.Request(f"{_API_BASE}?{params}", headers={"User-Agent": _USER_AGENT})
    with request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _rank_papers(papers, keep_top_n):
    """Rank candidates by max cosine similarity to the reader's interest anchors; keep top-N.

    Returns a list of (paper, score, interest_label). Falls back to OpenAlex relevance order
    (gateway-optional) so a fetch never hard-fails on an embedding outage.
    """
    anchors = config.load()["openalex"].get("interest_anchors") or {}
    if not anchors or not papers:
        return [(p, None, None) for p in papers[:keep_top_n]]

    labels, phrases = list(anchors.keys()), list(anchors.values())
    texts = [f"{p.get('title') or ''}. {_reconstruct_abstract(p.get('abstract_inverted_index'))}"[:_RANK_CHARS]
             for p in papers]
    try:
        anchor_vecs = llm.embed(phrases)
        paper_vecs = llm.embed(texts)
    except Exception as exc:
        logger.warning("openalex: ranking unavailable (%s); falling back to relevance order", exc)
        return [(p, None, None) for p in papers[:keep_top_n]]

    scored = []
    for paper, pv in zip(papers, paper_vecs):
        best_sim, best_label = max((_cosine(pv, av), lab) for av, lab in zip(anchor_vecs, labels))
        scored.append((paper, round(best_sim, 3), best_label))
    scored.sort(key=lambda t: t[1], reverse=True)
    return scored[:keep_top_n]


def _paper_card_html(paper, interest):
    """Single-paper content card (full abstract, journal, date, matched interest)."""
    title = html.escape(paper.get("title") or "(untitled)")
    url = html.escape(_paper_url(paper))
    loc = paper.get("primary_location") or {}
    src = loc.get("source") or {}
    journal = html.escape(src.get("display_name") or "")
    pub_date = html.escape(paper.get("publication_date") or "")
    abstract = _reconstruct_abstract(paper.get("abstract_inverted_index"))

    meta_parts = [p for p in [journal, pub_date] if p]
    if interest:
        meta_parts.append(f"matched: {html.escape(interest)}")
    meta_str = " &middot; ".join(meta_parts)

    parts = ['<div class="openalex-paper">']
    if meta_str:
        parts.append(f'  <p class="paper-meta">{meta_str}</p>')
    if abstract:
        parts.append(f'  <p class="paper-abstract">{html.escape(abstract)}</p>')
    parts.append("</div>")
    return "\n".join(parts)


def _norm_title(title):
    return "".join(c for c in (title or "").lower() if c.isalnum() or c == " ").strip()


def _fetch_all_terms(terms, days_back, per_page):
    # Dedup by normalised title — collapses the same paper appearing under different work
    # ids/DOIs (preprint vs published, Zenodo versions). Keeps the first (highest relevance).
    seen = {}
    total_found = 0
    for term in terms:
        try:
            data = _fetch_works(term, days_back, per_page=per_page)
        except Exception as exc:
            logger.warning("openalex: failed to fetch query %r: %s", term, exc)
            continue
        works = data.get("results") or []
        total_found += len(works)
        for w in works:
            if not w.get("title") or not w.get("abstract_inverted_index"):
                continue
            seen.setdefault(_norm_title(w["title"]), w)
    return list(seen.values()), total_found


def fetch(source, db_conn, summarize=False):
    cfg = source["config_data"]
    query = (cfg.get("query") or "").strip()
    days_back = int(cfg.get("days_back", 2))

    if not query:
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": "no query"}

    terms = [t.strip() for t in query.split(",") if t.strip()]
    oa_cfg = config.load()["openalex"]
    per_page = int(oa_cfg.get("per_page", 75))
    keep_top_n = int(oa_cfg.get("keep_top_n", 10))

    today = datetime.now(UTC)
    # Once-per-day guard (these are daily paper digests, fetched on the hourly cycle).
    day_guid = f"openalex-day:{query}:{today.strftime('%Y-%m-%d')}"
    if db.item_seen(db_conn, day_guid, source["id"]):
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": None}

    papers, total_found = _fetch_all_terms(terms, days_back, per_page)
    ranked = _rank_papers(papers, keep_top_n)  # [(paper, score, interest), ...]

    items_new = 0
    fetched_at = today.replace(microsecond=0).isoformat(sep=" ")
    with db_conn:
        for paper, score, interest in ranked:
            guid = _paper_id(paper)  # work id — stable cross-day dedup
            if db.item_seen(db_conn, guid, source["id"]):
                continue
            db.insert_item(
                db_conn, source["id"], paper.get("title") or "(untitled)",
                _paper_url(paper), _paper_card_html(paper, interest), guid, fetched_at=fetched_at,
            )
            db.mark_seen(db_conn, guid, source["id"])
            items_new += 1
        db.mark_seen(db_conn, day_guid, source["id"])  # mark today's run done
        db.update_source_fetched(db_conn, source["id"])
        db.log_fetch(db_conn, source["id"], total_found, items_new, None)

    logger.info("openalex: %s — %d candidates, %d ranked, %d new items",
                source["name"], total_found, len(ranked), items_new)
    return {"source_id": source["id"], "items_found": total_found, "items_new": items_new, "error": None}
