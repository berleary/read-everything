# Writing a fetcher

A *fetcher* teaches ReadEverything how to pull a new kind of source. Each source type
(RSS, Reddit, YouTube, ...) is one module under [`server/fetchers/`](../server/fetchers),
and it owns its content format completely. The shared contract with the rest of the
system is deliberately tiny, so adding a type is a self-contained job: write one module,
register it in the dispatcher.

## The contract

A fetcher module exposes a single function:

```python
def fetch(source, db_conn, summarize=False) -> dict:
    ...
```

- **`source`** is the source row. The fields you will use:
  - `source["id"]` — the source's id (pass it to every DB call)
  - `source["config_url"]` — the URL/handle the user added
  - `source["config_data"]` — a dict of per-source settings you define
  - `source["name"]`, `source["enabled"]`
- **`db_conn`** is an open SQLite connection. Wrap writes in `with db_conn:`.
- **`summarize`** — when true, generate a card summary per new item (see below).

It returns a result dict:

```python
{"source_id": source["id"], "items_found": <int>, "items_new": <int>, "error": <str|None>}
```

## What `fetch` does

For each entry from upstream:

1. Compute a stable **guid** (a permalink or feed id — anything stable per item).
2. Skip if already seen: `if db.item_seen(db_conn, guid, source["id"]): continue`.
3. Insert it. `content` is an HTML blob you shape however suits this source type:
   ```python
   item_id = db.insert_item(db_conn, source["id"], title, link, content, guid)
   db.mark_seen(db_conn, guid, source["id"])
   ```
4. After the loop, record the run:
   ```python
   db.update_source_fetched(db_conn, source["id"])
   db.log_fetch(db_conn, source["id"], items_found, items_new, error)
   ```
5. If `summarize`, summarise each new item:
   ```python
   summary = summarizer.summarize(content, label=f"item:{item_id}")
   if summary:
       db.set_item_summary(db_conn, item_id, summary)
   ```

Never raise mid-loop in a way that loses already-inserted items: insert + mark_seen
inside `with db_conn:`, and surface upstream problems through the result dict's `error`
rather than by throwing. The dispatcher wraps your fetcher in a try/except as a backstop,
but graceful degradation is the fetcher's job.

## Registering it

Add the type to the dispatcher ([`server/fetchers/dispatcher.py`](../server/fetchers/dispatcher.py)):

```python
from server.fetchers import gmail, openalex, reddit, rss, sitemap, web, youtube, yourtype
...
def fetch_source(source_id, db_conn, summarize=False):
    ...
    if source["type"] == "yourtype":
        return yourtype.fetch(source, db_conn, summarize=summarize)
```

That is the only wiring the rest of the system needs. The feed, item views, digest,
search indexing and scheduler all work off the items you inserted, with no knowledge of
where they came from.

**Optional — auto-detection.** If a user should be able to add your source by pasting a
URL and having the type detected, extend [`server/fetchers/detector.py`](../server/fetchers/detector.py)
to return `{"feed_url": ..., "fetch_method": "yourtype"}`. If your type is always added
explicitly (a subreddit name, a search query), you can skip this.

## A minimal skeleton

```python
# server/fetchers/example.py
from server import db, summarizer


def fetch(source, db_conn, summarize=False):
    items_found = items_new = 0
    error = None
    new_items = []

    try:
        entries = _pull(source["config_url"])  # your upstream call
    except Exception as exc:
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": str(exc)}

    with db_conn:
        for entry in entries:
            items_found += 1
            guid = entry["id"]
            if db.item_seen(db_conn, guid, source["id"]):
                continue
            content = _to_html(entry)              # shape it however suits this type
            item_id = db.insert_item(db_conn, source["id"], entry["title"],
                                     entry.get("url"), content, guid)
            db.mark_seen(db_conn, guid, source["id"])
            new_items.append((item_id, content))
            items_new += 1

        db.update_source_fetched(db_conn, source["id"])
        db.log_fetch(db_conn, source["id"], items_found, items_new, error)

    if summarize:
        for item_id, content in new_items:
            summary = summarizer.summarize(content, label=f"item:{item_id}")
            if summary:
                with db_conn:
                    db.set_item_summary(db_conn, item_id, summary)

    return {"source_id": source["id"], "items_found": items_found,
            "items_new": items_new, "error": error}
```

[`server/fetchers/rss.py`](../server/fetchers/rss.py) is the clearest real example to read
alongside this.
