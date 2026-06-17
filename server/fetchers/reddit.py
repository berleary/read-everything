import html
import json
import logging
from datetime import UTC, datetime
from urllib import error, parse, request

from server import db, summarizer


logger = logging.getLogger(__name__)

_USER_AGENT = "ReadEverything/1.0 (personal news reader)"
_LIST_MAX_POSTS = 50


def _request_json(url):
    req = request.Request(url, headers={"User-Agent": _USER_AGENT})
    with request.urlopen(req, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def _selftext_snippet(post):
    if not post.get("is_self"):
        return ""
    words = (post.get("selftext") or "").split()
    if not words:
        return ""
    return " ".join(words[:200])


def _build_prompt_posts(posts):
    lines = []
    for index, post in enumerate(posts, start=1):
        lines.append(f"{index}. {post.get('title') or '(untitled)'}")
        snippet = _selftext_snippet(post)
        if snippet:
            lines.append(snippet)
        lines.append("")
    return "\n".join(lines).strip()


def _select_posts(raw_posts, max_posts, summarize):
    if not summarize:
        logger.warning("reddit: missing api key; using unfiltered top posts")
        return [{"post": post, "summary": ""} for post in raw_posts[:max_posts]]

    system = (
        "You are filtering Reddit posts for a professional reader's daily digest.\n"
        "Remove posts that are clearly noise: memes, jokes, personal venting, rants,\n"
        "complaints, salary/hiring questions, and posts that are purely an emotional\n"
        "reaction rather than substantive content.\n"
        "Keep everything else — tips, tutorials, tool announcements, research, news,\n"
        "case studies, useful discussions, and anything informative.\n"
        "Return ONLY a JSON array of the post numbers to KEEP (1-indexed), no prose:\n"
        "[1, 3, 5, 7]"
    )

    try:
        payload = summarizer.complete(system, _build_prompt_posts(raw_posts), max_tokens=400, label="selection")
        keep_numbers = json.loads(payload)
    except Exception as exc:
        logger.warning("reddit: failed to parse selection JSON: %s", exc)
        return [{"post": post, "summary": ""} for post in raw_posts[:max_posts]]

    chosen = []
    for n in keep_numbers:
        try:
            index = int(n) - 1
        except Exception:
            continue
        if index < 0 or index >= len(raw_posts):
            continue
        chosen.append({"post": raw_posts[index], "summary": ""})
        if len(chosen) >= max_posts:
            break
    return chosen


def _digest_summary(summarize, subreddit, titles):
    if not summarize or not titles:
        return None

    system = "Write one sentence (max 20 words) summarising these Reddit post topics. No preamble."
    user_message = f"r/{subreddit}: " + "; ".join(title[:60] for title in titles[:5])
    try:
        return summarizer.complete(system, user_message, max_tokens=400, label="digest-summary")
    except Exception as exc:
        logger.warning("reddit: digest summary failed for r/%s: %s", subreddit, exc)
        return None


def _build_digest_html(subreddit, selected_posts, now):
    date_str = now.strftime("%a %d %b %Y")
    count = len(selected_posts)
    plural = "" if count == 1 else "s"
    post_ids = ",".join((entry["post"].get("id") or "").strip() for entry in selected_posts if entry["post"].get("id"))

    parts = [
        '<div class="reddit-digest">',
        f'  <p class="digest-meta">{html.escape(date_str)} &nbsp;&middot;&nbsp; {count} post{plural}</p>',
    ]

    for entry in selected_posts:
        post = entry["post"]
        permalink = post.get("permalink") or ""
        title = html.escape(post.get("title") or "(untitled)")
        summary = html.escape(entry.get("summary") or "")
        score = int(post.get("score") or 0)
        num_comments = int(post.get("num_comments") or 0)
        parts.extend(
            [
                '  <div class="post">',
                f'    <a href="https://www.reddit.com{html.escape(permalink)}" class="post-title" target="_blank" rel="noopener">{title}</a>',
                f'    <span class="post-meta">↑ {score} &nbsp;&middot;&nbsp; {num_comments} comments</span>',
                f'    <p class="post-summary">{summary}</p>',
                "  </div>",
            ]
        )

    parts.append("</div>")
    if post_ids:
        parts.append(f"<!-- reddit-post-ids: {html.escape(post_ids)} -->")
    return "\n".join(parts)


def fetch(source, db_conn, summarize=False):
    cfg = source["config_data"]
    subreddit = (cfg.get("subreddit") or "").strip()
    max_posts = int(cfg.get("max_posts", 50))
    time_window = (cfg.get("time_window") or "day").strip() or "day"

    if not subreddit:
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": "no subreddit"}

    today = datetime.now(UTC)
    guid = f"reddit:{subreddit}:{today.strftime('%Y-%m-%d')}"
    if db.item_seen(db_conn, guid, source["id"]):
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": None}

    url = (
        f"https://www.reddit.com/r/{parse.quote(subreddit)}/top.json?"
        f"t={parse.quote(time_window)}&limit={_LIST_MAX_POSTS}"
    )
    try:
        payload = _request_json(url)
    except error.HTTPError as exc:
        logger.warning("reddit: failed to fetch %s: %s", subreddit, exc)
        with db_conn:
            db.update_source_fetched(db_conn, source["id"])
            db.log_fetch(db_conn, source["id"], 0, 0, str(exc))
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": str(exc)}
    except Exception as exc:
        logger.warning("reddit: failed to fetch %s: %s", subreddit, exc)
        with db_conn:
            db.update_source_fetched(db_conn, source["id"])
            db.log_fetch(db_conn, source["id"], 0, 0, str(exc))
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": str(exc)}

    raw_posts = [(child.get("data") or {}) for child in ((payload.get("data") or {}).get("children") or [])]
    selected_posts = _select_posts(raw_posts, max_posts, summarize)
    if not selected_posts:
        with db_conn:
            db.update_source_fetched(db_conn, source["id"])
            db.log_fetch(db_conn, source["id"], len(raw_posts), 0, None)
        return {"source_id": source["id"], "items_found": len(raw_posts), "items_new": 0, "error": None}

    content = _build_digest_html(subreddit, selected_posts, today)
    title = f"r/{subreddit} — {today.strftime('%a %d %b %Y')}"

    with db_conn:
        item_id = db.insert_item(
            db_conn,
            source["id"],
            title,
            "",
            content,
            guid,
            fetched_at=today.replace(microsecond=0).isoformat(sep=" "),
        )
        db.mark_seen(db_conn, guid, source["id"])
        db.update_source_fetched(db_conn, source["id"])
        db.log_fetch(db_conn, source["id"], len(raw_posts), 1, None)

    summary = _digest_summary(summarize, subreddit, [entry["post"].get("title") or "" for entry in selected_posts])
    if summary:
        with db_conn:
            db.set_item_summary(db_conn, item_id, summary)

    return {"source_id": source["id"], "items_found": len(raw_posts), "items_new": 1, "error": None}
