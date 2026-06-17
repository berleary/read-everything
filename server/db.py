import json
import os
import sqlite3
from datetime import datetime, UTC
from pathlib import Path


DATABASE_NAME = "sources.db"

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS sources (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        name         TEXT NOT NULL,
        type         TEXT NOT NULL,
        config       TEXT NOT NULL DEFAULT '{}',
        fetch_method TEXT NOT NULL DEFAULT 'rss',
        enabled      BOOLEAN NOT NULL DEFAULT 1,
        fetch_count  INTEGER NOT NULL DEFAULT 0,
        read_count   INTEGER NOT NULL DEFAULT 0,
        last_fetched DATETIME,
        summarize    BOOLEAN NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS items (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id  INTEGER NOT NULL REFERENCES sources(id),
        title      TEXT NOT NULL,
        url        TEXT,
        content    TEXT,
        summary    TEXT,
        fetched_at DATETIME NOT NULL,
        read       BOOLEAN NOT NULL DEFAULT 0,
        saved      BOOLEAN NOT NULL DEFAULT 0,
        guid       TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS seen_guids (
        guid      TEXT PRIMARY KEY,
        source_id INTEGER NOT NULL,
        seen_at   DATETIME NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fetch_log (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id  INTEGER NOT NULL,
        fetched_at DATETIME NOT NULL,
        items_found INTEGER NOT NULL DEFAULT 0,
        items_new  INTEGER NOT NULL DEFAULT 0,
        error      TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS gmail_blocklist (
        sender_email TEXT PRIMARY KEY,
        sender_name  TEXT NOT NULL DEFAULT '',
        blocked_at   DATETIME NOT NULL
    )
    """,
    # Rendered daily digest snapshot, keyed by local date. Stored independently of
    # live item rows so a digest survives item retention (trim_items). See
    # docs/specs/active/daily-digest.md.
    """
    CREATE TABLE IF NOT EXISTS digests (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        digest_date  TEXT NOT NULL UNIQUE,
        generated_at DATETIME NOT NULL,
        window_start DATETIME NOT NULL,
        window_end   DATETIME NOT NULL,
        item_count   INTEGER NOT NULL,
        payload      TEXT NOT NULL
    )
    """,
)

# DDL migrations — safe to re-run; errors are swallowed (column already exists / already dropped)
_DDL_MIGRATIONS = (
    "ALTER TABLE sources ADD COLUMN score INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sources ADD COLUMN must_read BOOLEAN NOT NULL DEFAULT 0",
    "ALTER TABLE items ADD COLUMN summary TEXT",
    "ALTER TABLE items ADD COLUMN detailed_summary TEXT",
    "ALTER TABLE sources ADD COLUMN fetch_method TEXT NOT NULL DEFAULT 'rss'",
    "ALTER TABLE sources DROP COLUMN category",
    "ALTER TABLE items ADD COLUMN saved_path TEXT",
    "ALTER TABLE items ADD COLUMN digest_meta TEXT",
    # Vector-index flag for semantic search (docs/specs/active/semantic-search.md).
    # Default 0 → existing rows auto-queue for one-time backfill into Qdrant.
    "ALTER TABLE items ADD COLUMN embedded INTEGER NOT NULL DEFAULT 0",
)


# Maps the sidebar view value to the DB `source.type` values it should include.
# Keys are tab labels in the URL; values are tuples of DB types. "sites" intentionally
# merges rss + web since they're the same shape to the user.
VIEW_TYPE_GROUPS = {
    "sites": ("rss", "web"),
    "email": ("gmail",),
    "video": ("youtube",),
    "reddit": ("reddit",),
    "papers": ("openalex",),
}

# Data migrations — must run exactly once; tracked with PRAGMA user_version.
# New entries go at the end. Never remove or reorder existing entries.
_DATA_MIGRATIONS = (
    "UPDATE sources SET fetch_method = 'web' WHERE type = 'web'",
    "UPDATE sources SET score = 50 WHERE score = 0",
    "UPDATE sources SET score = 0",
)


def _database_path():
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / DATABASE_NAME


def _utc_now():
    return datetime.now(UTC).replace(microsecond=0).isoformat(sep=" ")


def _source_from_row(row):
    if row is None:
        return None

    source = dict(row)
    config = json.loads(source["config"] or "{}")
    if source.get("fetch_method") and "fetch_method" not in config:
        config["fetch_method"] = source["fetch_method"]
    source["config_data"] = config
    source["config_url"] = config.get("url") or config.get("subreddit") or config.get("query") or ""
    source["degraded"] = bool(source.get("degraded"))
    return source


def get_connection():
    connection = sqlite3.connect(_database_path(), check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def init():
    connection = get_connection()
    try:
        for statement in SCHEMA:
            connection.execute(statement)

        for statement in _DDL_MIGRATIONS:
            try:
                connection.execute(statement)
            except Exception:
                pass

        # Data migrations tracked by PRAGMA user_version so they run exactly once.
        # On bootstrap (user_version=0), skip all: the old migration path already ran
        # them, and new databases have no rows so they would be no-ops anyway.
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            connection.execute(f"PRAGMA user_version = {len(_DATA_MIGRATIONS)}")
        else:
            for i, statement in enumerate(_DATA_MIGRATIONS):
                if i >= version:
                    connection.execute(statement)
                    connection.execute(f"PRAGMA user_version = {i + 1}")

        connection.commit()
    finally:
        connection.close()


def get_sources(conn, enabled_only=False, view=None, must_read=False):
    conditions = []
    params = []

    if enabled_only:
        conditions.append("s.enabled = 1")
    if must_read:
        conditions.append("s.must_read = 1")
    elif view and view in VIEW_TYPE_GROUPS:
        types = VIEW_TYPE_GROUPS[view]
        placeholders = ",".join("?" * len(types))
        conditions.append(f"s.type IN ({placeholders})")
        params.extend(types)

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    rows = conn.execute(
        f"""
        SELECT
            s.*,
            COALESCE(SUM(CASE WHEN i.read = 0 THEN 1 ELSE 0 END), 0) AS unread_count,
            (
              SELECT CASE WHEN COUNT(*) >= 3 THEN 1 ELSE 0 END
              FROM (
                SELECT error FROM fetch_log
                WHERE source_id = s.id
                ORDER BY fetched_at DESC
                LIMIT 3
              ) recent
              WHERE error IS NOT NULL AND error != ''
            ) AS degraded
        FROM sources s
        LEFT JOIN items i ON i.source_id = s.id
        {where_clause}
        GROUP BY s.id
        ORDER BY (CASE WHEN unread_count > 0 THEN 0 ELSE 1 END) ASC, s.must_read DESC, s.name COLLATE NOCASE ASC
        """,
        params,
    ).fetchall()
    return [_source_from_row(row) for row in rows]


def get_source(conn, source_id):
    row = conn.execute(
        """
        SELECT
            s.*,
            COALESCE(SUM(CASE WHEN i.read = 0 THEN 1 ELSE 0 END), 0) AS unread_count,
            (
              SELECT CASE WHEN COUNT(*) >= 3 THEN 1 ELSE 0 END
              FROM (
                SELECT error FROM fetch_log
                WHERE source_id = s.id
                ORDER BY fetched_at DESC
                LIMIT 3
              ) recent
              WHERE error IS NOT NULL AND error != ''
            ) AS degraded
        FROM sources s
        LEFT JOIN items i ON i.source_id = s.id
        WHERE s.id = ?
        GROUP BY s.id
        """,
        (source_id,),
    ).fetchone()
    return _source_from_row(row)


def insert_source(conn, name, type_, config_json, fetch_method=None):
    stored_fetch_method = fetch_method or ("web" if type_ == "web" else "rss")
    cursor = conn.execute(
        """
        INSERT INTO sources (name, type, config, fetch_method, score)
        VALUES (?, ?, ?, ?, 0)
        """,
        (name, type_, config_json, stored_fetch_method),
    )
    return cursor.lastrowid


def update_source(conn, source_id, name, config_json, enabled, must_read):
    conn.execute(
        """
        UPDATE sources
        SET name = ?, config = ?, enabled = ?, must_read = ?
        WHERE id = ?
        """,
        (name, config_json, enabled, 1 if must_read else 0, source_id),
    )


def delete_source(conn, source_id):
    conn.execute("DELETE FROM items WHERE source_id = ?", (source_id,))
    # seen_guids are deleted with the source by design: if a source is re-added later,
    # it should start fresh rather than silently skip items it saw under the old source.
    conn.execute("DELETE FROM seen_guids WHERE source_id = ?", (source_id,))
    conn.execute("DELETE FROM fetch_log WHERE source_id = ?", (source_id,))
    conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))


def add_to_gmail_blocklist(conn, sender_email, sender_name):
    conn.execute(
        "INSERT OR REPLACE INTO gmail_blocklist (sender_email, sender_name, blocked_at) VALUES (?, ?, ?)",
        (sender_email.strip().lower(), sender_name or "", _utc_now()),
    )


def is_gmail_blocklisted(conn, sender_email):
    row = conn.execute(
        "SELECT 1 FROM gmail_blocklist WHERE sender_email = ?",
        (sender_email.strip().lower(),),
    ).fetchone()
    return row is not None


def get_gmail_blocklist(conn):
    return conn.execute(
        "SELECT sender_email, sender_name, blocked_at FROM gmail_blocklist ORDER BY blocked_at DESC"
    ).fetchall()


def remove_from_gmail_blocklist(conn, sender_email):
    conn.execute(
        "DELETE FROM gmail_blocklist WHERE sender_email = ?",
        (sender_email.strip().lower(),),
    )


def toggle_source(conn, source_id):
    conn.execute(
        "UPDATE sources SET enabled = CASE enabled WHEN 1 THEN 0 ELSE 1 END WHERE id = ?",
        (source_id,),
    )
    return get_source(conn, source_id)


def item_seen(conn, guid, source_id):
    row = conn.execute(
        "SELECT 1 FROM seen_guids WHERE guid = ?",
        (guid,),
    ).fetchone()
    return row is not None


def insert_item(conn, source_id, title, url, content, guid, fetched_at=None):
    cursor = conn.execute(
        """
        INSERT INTO items (source_id, title, url, content, fetched_at, guid)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (source_id, title, url, content, fetched_at or _utc_now(), guid),
    )
    return cursor.lastrowid


def mark_seen(conn, guid, source_id):
    conn.execute(
        "INSERT OR IGNORE INTO seen_guids (guid, source_id, seen_at) VALUES (?, ?, ?)",
        (guid, source_id, _utc_now()),
    )


def get_items(conn, source_id, limit=50):
    rows = conn.execute(
        """
        SELECT i.*, s.name AS source_name, s.type AS source_type
        FROM items i
        JOIN sources s ON s.id = i.source_id
        WHERE i.source_id = ?
        ORDER BY i.read ASC, i.fetched_at DESC
        LIMIT ?
        """,
        (source_id, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def get_all_items(conn, view=None, limit=100):
    conditions = ["i.read = 0"]
    params = []

    if view == "must_read":
        conditions.append("s.must_read = 1")
    elif view and view in VIEW_TYPE_GROUPS:
        types = VIEW_TYPE_GROUPS[view]
        placeholders = ",".join("?" * len(types))
        conditions.append(f"s.type IN ({placeholders})")
        params.extend(types)

    where_clause = f"WHERE {' AND '.join(conditions)}"
    rows = conn.execute(
        f"""
        SELECT i.*, s.name AS source_name, s.type AS source_type, s.score AS source_score, s.must_read AS source_must_read
        FROM items i
        JOIN sources s ON s.id = i.source_id
        {where_clause}
        ORDER BY i.fetched_at DESC
        LIMIT ?
        """,
        params + [limit],
    ).fetchall()
    return [dict(row) for row in rows]


def search_items(conn, q, limit=100):
    pattern = f"%{q}%"
    rows = conn.execute(
        """
        SELECT i.*, s.name AS source_name, s.type AS source_type, s.score AS source_score, s.must_read AS source_must_read
        FROM items i
        JOIN sources s ON s.id = i.source_id
        WHERE i.title LIKE ? OR i.content LIKE ?
        ORDER BY i.fetched_at DESC
        LIMIT ?
        """,
        (pattern, pattern, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def get_items_by_ids(conn, ids):
    """Hydrate items for the given ids, returned in the order ids are passed.
    Missing ids (e.g. trimmed since indexing) are silently skipped — this is how
    semantic search tolerates stale Qdrant points."""
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""
        SELECT i.*, s.name AS source_name, s.type AS source_type, s.score AS source_score, s.must_read AS source_must_read
        FROM items i
        JOIN sources s ON s.id = i.source_id
        WHERE i.id IN ({placeholders})
        """,
        list(ids),
    ).fetchall()
    by_id = {row["id"]: dict(row) for row in rows}
    return [by_id[i] for i in ids if i in by_id]


def get_unembedded_items(conn, limit=64):
    """Items not yet indexed into the vector store, oldest first."""
    rows = conn.execute(
        "SELECT id, title, content FROM items WHERE embedded = 0 ORDER BY id ASC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def mark_items_embedded(conn, ids):
    if not ids:
        return
    placeholders = ",".join("?" * len(ids))
    conn.execute(f"UPDATE items SET embedded = 1 WHERE id IN ({placeholders})", list(ids))


def count_unembedded(conn):
    return conn.execute("SELECT COUNT(*) FROM items WHERE embedded = 0").fetchone()[0]


def get_item(conn, item_id):
    row = conn.execute(
        """
        SELECT i.*, s.name AS source_name, s.type AS source_type
        FROM items i
        JOIN sources s ON s.id = i.source_id
        WHERE i.id = ?
        """,
        (item_id,),
    ).fetchone()
    return dict(row) if row else None


def mark_saved(conn, item_id, path=None):
    result = conn.execute(
        "UPDATE items SET saved = 1, saved_path = ? WHERE id = ? AND saved = 0",
        (str(path) if path is not None else None, item_id),
    )
    if result.rowcount:
        row = conn.execute("SELECT source_id FROM items WHERE id = ?", (item_id,)).fetchone()
        if row:
            apply_signal(conn, row["source_id"], 10)


def get_poor_sources(conn):
    return conn.execute(
        "SELECT id, name, type, score FROM sources WHERE score < 0 ORDER BY score ASC"
    ).fetchall()


def apply_signal(conn, source_id, delta):
    conn.execute(
        "UPDATE sources SET score = score + ? WHERE id = ?",
        (delta, source_id),
    )
    conn.execute(
        "UPDATE sources SET must_read = 1 WHERE id = ? AND score >= 50 AND must_read = 0",
        (source_id,),
    )


def set_must_read(conn, source_id, value):
    conn.execute("UPDATE sources SET must_read = ? WHERE id = ?", (1 if value else 0, source_id))


def mark_read(conn, item_id):
    result = conn.execute(
        "UPDATE items SET read = 1 WHERE id = ? AND read = 0",
        (item_id,),
    )
    if result.rowcount:
        row = conn.execute("SELECT source_id FROM items WHERE id = ?", (item_id,)).fetchone()
        if row:
            conn.execute(
                "UPDATE sources SET read_count = read_count + 1 WHERE id = ?",
                (row["source_id"],),
            )


def mark_all_read(conn, source_id=None, view=None):
    if source_id is not None:
        counts = conn.execute(
            "SELECT COUNT(*) FROM items WHERE source_id = ? AND read = 0", (source_id,)
        ).fetchone()[0]
        conn.execute("UPDATE items SET read = 1 WHERE source_id = ? AND read = 0", (source_id,))
        if counts:
            conn.execute(
                "UPDATE sources SET read_count = read_count + ? WHERE id = ?", (counts, source_id)
            )
        return

    if view == "must_read":
        rows = conn.execute(
            """SELECT i.source_id, COUNT(*) AS cnt FROM items i
               JOIN sources s ON s.id = i.source_id
               WHERE i.read = 0 AND s.must_read = 1
               GROUP BY i.source_id""",
        ).fetchall()
        conn.execute(
            """UPDATE items SET read = 1 WHERE read = 0 AND source_id IN (
               SELECT id FROM sources WHERE must_read = 1
            )"""
        )
    elif view and view in VIEW_TYPE_GROUPS:
        types = VIEW_TYPE_GROUPS[view]
        placeholders = ",".join("?" * len(types))
        rows = conn.execute(
            f"""SELECT i.source_id, COUNT(*) AS cnt FROM items i
                JOIN sources s ON s.id = i.source_id
                WHERE i.read = 0 AND s.type IN ({placeholders})
                GROUP BY i.source_id""",
            types,
        ).fetchall()
        conn.execute(
            f"""UPDATE items SET read = 1 WHERE read = 0 AND source_id IN (
                SELECT id FROM sources WHERE type IN ({placeholders})
            )""",
            types,
        )
    else:
        rows = conn.execute(
            "SELECT source_id, COUNT(*) AS cnt FROM items WHERE read = 0 GROUP BY source_id"
        ).fetchall()
        conn.execute("UPDATE items SET read = 1 WHERE read = 0")

    for row in rows:
        conn.execute(
            "UPDATE sources SET read_count = read_count + ? WHERE id = ?",
            (row["cnt"], row["source_id"]),
        )


def get_db_size_mb(conn):
    pc = conn.execute("PRAGMA page_count").fetchone()[0]
    ps = conn.execute("PRAGMA page_size").fetchone()[0]
    return round(pc * ps / 1024 / 1024, 1)


def trim_items(conn):
    conn.execute(
        "DELETE FROM items WHERE fetched_at < datetime('now', '-7 days')"
    )
    conn.execute("""
        DELETE FROM items
        WHERE read = 1
        AND id NOT IN (
            SELECT id FROM (
                SELECT id,
                       ROW_NUMBER() OVER (PARTITION BY source_id ORDER BY fetched_at DESC) AS rn
                FROM items
                WHERE read = 1
            )
            WHERE rn <= 5
        )
    """)


def trim_fetch_log(conn, days=7):
    conn.execute(
        "DELETE FROM fetch_log WHERE fetched_at < datetime('now', ?)",
        (f"-{days} days",),
    )


def log_fetch(conn, source_id, items_found, items_new, error=None):
    conn.execute(
        """
        INSERT INTO fetch_log (source_id, fetched_at, items_found, items_new, error)
        VALUES (?, ?, ?, ?, ?)
        """,
        (source_id, _utc_now(), items_found, items_new, error),
    )


def promote_to_playwright_if_degraded(conn, source_id):
    """If the last 3 fetches all errored, escalate fetch_method to playwright.

    Also writes a neutral fetch_log entry to reset the error streak so the
    degraded UI doesn't fire before the sidecar has had a chance to run.

    Returns True if promotion happened, False otherwise.
    """
    row = conn.execute(
        """
        SELECT CASE WHEN COUNT(*) >= 3 THEN 1 ELSE 0 END AS all_errors
        FROM (
            SELECT error FROM fetch_log
            WHERE source_id = ?
            ORDER BY fetched_at DESC
            LIMIT 3
        ) recent
        WHERE error IS NOT NULL AND error != ''
        """,
        (source_id,),
    ).fetchone()

    if not row or not row["all_errors"]:
        return False

    source = conn.execute("SELECT config, fetch_method FROM sources WHERE id = ?", (source_id,)).fetchone()
    if source is None:
        return False

    config = json.loads(source["config"] or "{}")
    if config.get("fetch_method") == "playwright":
        return False

    config["fetch_method"] = "playwright"
    conn.execute(
        "UPDATE sources SET config = ?, fetch_method = 'playwright' WHERE id = ?",
        (json.dumps(config), source_id),
    )
    conn.execute(
        """
        INSERT INTO fetch_log (source_id, fetched_at, items_found, items_new, error)
        VALUES (?, ?, 0, 0, NULL)
        """,
        (source_id, _utc_now()),
    )
    return True


def get_recent_fetch_errors(conn, limit=20):
    return conn.execute(
        """
        SELECT fl.fetched_at, fl.error, s.name AS source_name
        FROM fetch_log fl
        LEFT JOIN sources s ON s.id = fl.source_id
        WHERE fl.error IS NOT NULL AND fl.error != ''
        ORDER BY fl.fetched_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def get_last_fetched(conn):
    row = conn.execute("SELECT MAX(last_fetched) FROM sources").fetchone()
    if row and row[0]:
        try:
            return datetime.fromisoformat(row[0]).replace(tzinfo=UTC)
        except Exception:
            pass
    return None


def update_source_fetched(conn, source_id):
    conn.execute(
        """
        UPDATE sources
        SET last_fetched = ?, fetch_count = fetch_count + 1
        WHERE id = ?
        """,
        (_utc_now(), source_id),
    )


def set_item_summary(conn, item_id, summary):
    conn.execute("UPDATE items SET summary = ? WHERE id = ?", (summary, item_id))


def set_item_detailed_summary(conn, item_id, text):
    conn.execute("UPDATE items SET detailed_summary = ? WHERE id = ?", (text, item_id))


# --- Daily digest (see docs/specs/active/daily-digest.md) ---

def get_items_for_digest(conn, since):
    """Items fetched at/after `since` (a 'YYYY-MM-DD HH:MM:SS' UTC string),
    joined with the source signals the digest ranks on."""
    rows = conn.execute(
        """
        SELECT i.id, i.title, i.url, i.content, i.summary, i.detailed_summary,
               i.digest_meta, i.saved, i.fetched_at,
               s.name AS source_name, s.type AS source_type,
               s.score AS source_score, s.must_read AS source_must_read
        FROM items i
        JOIN sources s ON s.id = i.source_id
        WHERE i.fetched_at >= ?
        ORDER BY i.fetched_at DESC
        """,
        (since,),
    ).fetchall()
    return [dict(row) for row in rows]


def set_item_digest_meta(conn, item_id, meta_json):
    conn.execute("UPDATE items SET digest_meta = ? WHERE id = ?", (meta_json, item_id))


def insert_or_replace_digest(conn, digest_date, generated_at, window_start, window_end, item_count, payload):
    conn.execute(
        """
        INSERT INTO digests (digest_date, generated_at, window_start, window_end, item_count, payload)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(digest_date) DO UPDATE SET
            generated_at = excluded.generated_at,
            window_start = excluded.window_start,
            window_end   = excluded.window_end,
            item_count   = excluded.item_count,
            payload      = excluded.payload
        """,
        (digest_date, generated_at, window_start, window_end, item_count, payload),
    )


def get_digest(conn, digest_date):
    row = conn.execute(
        "SELECT * FROM digests WHERE digest_date = ?", (digest_date,)
    ).fetchone()
    return dict(row) if row else None


def get_latest_digest(conn):
    row = conn.execute(
        "SELECT * FROM digests ORDER BY digest_date DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def get_recent_digests(conn, limit=60):
    """Recent digests, newest first — for the archive list. Retained indefinitely
    (like sources); no trim job."""
    rows = conn.execute(
        "SELECT digest_date, generated_at, item_count, payload FROM digests ORDER BY digest_date DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]
