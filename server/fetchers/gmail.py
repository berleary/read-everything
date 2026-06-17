import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

from server import config, db, summarizer


logger = logging.getLogger(__name__)

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
YOUTUBE_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
GOOGLE_SCOPES = [GMAIL_SCOPE, YOUTUBE_SCOPE]
MAX_RESULTS = 50
MIN_WORDS = 100
HOUSEKEEPING_PATTERNS = (
    "verify",
    "confirm your",
    "login code",
    "sign-in code",
    "security alert",
    "otp",
    "reset your password",
    "your code is",
    "action required",
    "account confirmation",
    "2-step",
    "two-factor",
    "unusual sign",
)
PROMO_PATTERNS = (
    "% off",
    "sale ",
    " sale",
    "coupon",
    "register now",
    "join us live",
    "webinar",
    "free trial",
    "limited time",
    "last chance",
    "don't miss",
    "early access",
    "exclusive offer",
    "flash sale",
    "save up to",
)


def _config_dir():
    return Path(os.environ.get("CONFIG_DIR", "/config"))


def _base_query() -> str:
    """Gmail search for newsletter messages, scoped to the configured label.

    Pulls only mail the user has filed under `gmail.label` (default "newsletters"),
    so a dedicated inbox account is not required. Configure the label and lookback
    window in config.yaml under the `gmail` block.
    """
    cfg = config.load().get("gmail", {})
    label = (cfg.get("label") or "newsletters").strip()
    days = cfg.get("lookback_days", 7)
    return f"label:{label} newer_than:{days}d"


def client_secret_path():
    return _config_dir() / "gmail-client-secret.json"


def token_path():
    return _config_dir() / "gmail-token.json"


def get_redirect_uri(request=None):
    if request is not None:
        # Derive from the incoming request so the flow works from any hostname
        # the user actually browses to (Tailscale MagicDNS, localhost, LAN IP, etc.).
        # Requires uvicorn --proxy-headers so request.url.scheme reflects
        # X-Forwarded-Proto when a TLS-terminating proxy (Tailscale Serve) is in front.
        return f"{request.url.scheme}://{request.url.netloc}/auth/gmail/callback"
    cfg = config.load()
    return cfg.get("gmail_redirect_uri") or config.DEFAULT_CONFIG["gmail_redirect_uri"]


def _google_request():
    from google.auth.transport.requests import Request

    return Request()


def _google_credentials_class():
    from google.oauth2.credentials import Credentials

    return Credentials


def _gmail_service(credentials):
    from googleapiclient.discovery import build

    return build("gmail", "v1", credentials=credentials, cache_discovery=False)


def _http_status(exc):
    response = getattr(exc, "resp", None)
    return getattr(response, "status", None)


def _write_credentials(credentials):
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(credentials.to_json(), encoding="utf-8")


def load_credentials(refresh=False):
    path = token_path()
    if not path.exists():
        return None

    try:
        credentials = _google_credentials_class().from_authorized_user_file(str(path), GOOGLE_SCOPES)
    except Exception as exc:
        logger.warning("gmail: failed to load token: %s", exc)
        return None

    if refresh and not credentials.valid:
        if credentials.expired and credentials.refresh_token:
            try:
                credentials.refresh(_google_request())
                _write_credentials(credentials)
            except Exception as exc:
                logger.warning("gmail: failed to refresh token: %s", exc)
                return None
        else:
            return None

    return credentials


def get_auth_state():
    if not client_secret_path().exists():
        return "not_configured"

    credentials = load_credentials(refresh=False)
    if credentials and (credentials.valid or (credentials.expired and credentials.refresh_token)):
        return "connected"

    return "needs_auth"


def _pkce_state_path():
    return _config_dir() / "gmail-oauth-state.json"


def _pkce_pair():
    code_verifier = secrets.token_urlsafe(96)
    digest = hashlib.sha256(code_verifier.encode()).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return code_verifier, code_challenge


def build_authorization_url(request=None):
    from google_auth_oauthlib.flow import Flow

    flow = Flow.from_client_secrets_file(str(client_secret_path()), scopes=GOOGLE_SCOPES)
    redirect_uri = get_redirect_uri(request)
    flow.redirect_uri = redirect_uri
    code_verifier, code_challenge = _pkce_pair()
    authorization_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
        code_challenge=code_challenge,
        code_challenge_method="S256",
    )
    # Persist the exact redirect_uri sent to Google — token exchange must
    # use the same string byte-for-byte.
    _pkce_state_path().write_text(json.dumps({
        "code_verifier": code_verifier,
        "state": state,
        "redirect_uri": redirect_uri,
    }))
    return authorization_url


def exchange_code_for_token(code, request=None):
    from google_auth_oauthlib.flow import Flow

    code_verifier = None
    stored_redirect_uri = None
    pkce_path = _pkce_state_path()
    if pkce_path.exists():
        try:
            data = json.loads(pkce_path.read_text())
            code_verifier = data.get("code_verifier")
            stored_redirect_uri = data.get("redirect_uri")
        except Exception:
            pass

    flow = Flow.from_client_secrets_file(str(client_secret_path()), scopes=GOOGLE_SCOPES)
    flow.redirect_uri = stored_redirect_uri or get_redirect_uri(request)
    flow.fetch_token(code=code, code_verifier=code_verifier)
    _write_credentials(flow.credentials)

    if pkce_path.exists():
        pkce_path.unlink(missing_ok=True)


def _decode_header_value(value):
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _header_lookup(payload):
    lookup = {}
    for header in payload.get("headers") or []:
        name = (header.get("name") or "").lower()
        if name:
            lookup[name] = header.get("value") or ""
    return lookup


def _decode_body(data):
    if not data:
        return ""
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding).decode("utf-8", errors="replace")


def _collect_mime_parts(part, html_parts, plain_parts):
    body_data = ((part or {}).get("body") or {}).get("data")
    mime_type = (part or {}).get("mimeType") or ""

    if mime_type == "text/html" and body_data:
        html_parts.append(_decode_body(body_data))
    elif mime_type == "text/plain" and body_data:
        plain_parts.append(_decode_body(body_data))

    for child in (part or {}).get("parts") or []:
        _collect_mime_parts(child, html_parts, plain_parts)


def _plain_to_html(text):
    blocks = []
    for block in re.split(r"\n\s*\n", text):
        collapsed = " ".join(line.strip() for line in block.splitlines() if line.strip())
        if collapsed:
            blocks.append(f"<p>{html.escape(collapsed)}</p>")
    return "\n".join(blocks)


def _extract_body(payload):
    html_parts = []
    plain_parts = []
    _collect_mime_parts(payload, html_parts, plain_parts)
    if html_parts:
        return "\n".join(part for part in html_parts if part.strip())
    if plain_parts:
        return "\n".join(_plain_to_html(part) for part in plain_parts if part.strip())
    return ""


def _plain_word_count(content):
    plain = re.sub(r"<[^>]+>", " ", content)
    plain = re.sub(r"\s+", " ", plain).strip()
    return len(plain.split())


def _subject_matches(subject, patterns):
    lowered = subject.lower()
    return any(pattern in lowered for pattern in patterns)


def _parse_sender(from_value):
    decoded = _decode_header_value(from_value)
    display_name, sender_email = parseaddr(decoded)
    normalized_email = sender_email.strip().lower()
    return display_name.strip() or normalized_email, normalized_email


def _parse_fetched_at(date_header):
    if not date_header:
        return None

    try:
        parsed = parsedate_to_datetime(_decode_header_value(date_header))
    except Exception:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=db.UTC)
    return parsed.astimezone(db.UTC).replace(microsecond=0).isoformat(sep=" ")


def _source_cache(db_conn):
    cache = {}
    for source in db.get_sources(db_conn):
        if source["type"] != "gmail":
            continue
        sender_email = (source["config_data"].get("email") or "").strip().lower()
        if sender_email:
            cache[sender_email] = source
    return cache


def _get_or_create_source(db_conn, cache, sender_name, sender_email, create_missing):
    source = cache.get(sender_email)
    if source or not create_missing:
        return source
    if db.is_gmail_blocklisted(db_conn, sender_email):
        return None

    with db_conn:
        source_id = db.insert_source(
            db_conn,
            sender_name or sender_email,
            "gmail",
            json.dumps({"email": sender_email}),
            "news",
        )
    source = db.get_source(db_conn, source_id)
    cache[sender_email] = source
    return source


def _ensure_result(results, source):
    result = results.get(source["id"])
    if result is None:
        result = {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": None}
        results[source["id"]] = result
    return result


def _remove_unread_label(service, message_id):
    try:
        service.users().messages().modify(
            userId="me",
            id=message_id,
            body={"removeLabelIds": ["UNREAD"]},
        ).execute()
    except Exception as exc:
        logger.warning("gmail: failed to remove UNREAD from %s: %s", message_id, exc)


def _summarize_item(db_conn, item_id, content, summarize):
    if not summarize:
        return

    summary = summarizer.summarize(content, label=f"item:{item_id}")
    if summary:
        with db_conn:
            db.set_item_summary(db_conn, item_id, summary)


def _fetch_query(db_conn, query, summarize=False, source=None, create_missing=False):
    credentials = load_credentials(refresh=True)
    if credentials is None:
        logger.warning("gmail: token missing or invalid; skipping fetch")
        if source is None:
            return _flag_sources_auth_failed(db_conn)
        # Global OAuth failure — surfaced via the sidebar banner, not logged
        # per-source (see gmail-global-auth-banner spec).
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": _AUTH_ERROR_MSG}

    service = _gmail_service(credentials)
    results = {}
    if source is not None:
        results[source["id"]] = {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": None}
    fetched_sources = set()
    cache = _source_cache(db_conn)

    try:
        response = service.users().messages().list(userId="me", q=query, maxResults=MAX_RESULTS).execute()
    except Exception as exc:
        if _http_status(exc) == 429:
            logger.warning("gmail: quota exceeded while listing messages")
            return [] if source is None else results[source["id"]]
        logger.warning("gmail: failed to list messages: %s", exc)
        return [] if source is None else results[source["id"]]

    for metadata in response.get("messages") or []:
        message_id = metadata.get("id")
        if not message_id:
            continue

        try:
            message = service.users().messages().get(userId="me", id=message_id, format="full").execute()
        except Exception as exc:
            if _http_status(exc) == 429:
                logger.warning("gmail: quota exceeded while fetching messages; returning partial results")
                break
            logger.warning("gmail: failed to fetch message %s: %s", message_id, exc)
            continue

        payload = message.get("payload") or {}
        headers = _header_lookup(payload)
        sender_name, sender_email = _parse_sender(headers.get("from", ""))
        if not sender_email:
            continue

        if "list-unsubscribe" not in headers:
            continue

        subject = _decode_header_value(headers.get("subject")) or "(no subject)"
        if _subject_matches(subject, HOUSEKEEPING_PATTERNS):
            continue
        if _subject_matches(subject, PROMO_PATTERNS):
            continue

        body = _extract_body(payload)
        if not body or _plain_word_count(body) < MIN_WORDS:
            continue

        current_source = source or _get_or_create_source(db_conn, cache, sender_name, sender_email, create_missing)
        if current_source is None:
            continue
        if source is not None and sender_email != (source["config_data"].get("email") or "").strip().lower():
            continue
        if not current_source["enabled"]:
            continue

        result = _ensure_result(results, current_source)
        result["items_found"] += 1

        if db.item_seen(db_conn, message_id, current_source["id"]):
            continue

        fetched_at = _parse_fetched_at(headers.get("date"))
        with db_conn:
            item_id = db.insert_item(
                db_conn,
                current_source["id"],
                subject,
                "",
                body,
                message_id,
                fetched_at=fetched_at,
            )
            db.mark_seen(db_conn, message_id, current_source["id"])

        _summarize_item(db_conn, item_id, body, summarize)
        _remove_unread_label(service, message_id)
        result["items_new"] += 1
        fetched_sources.add(current_source["id"])

    if results:
        with db_conn:
            for source_id in fetched_sources:
                db.update_source_fetched(db_conn, source_id)
            for result in results.values():
                db.log_fetch(db_conn, result["source_id"], result["items_found"], result["items_new"], result["error"])

    if source is not None:
        return results[source["id"]]
    return list(results.values())


_AUTH_ERROR_MSG = "Gmail authorisation expired — reconnect on Settings"


def _flag_sources_auth_failed(db_conn):
    """Return an error result for every enabled Gmail source on a global OAuth
    failure. Does NOT log per-source fetch errors — Gmail auth is account-wide,
    surfaced once via the sidebar's `gmail_needs_reauth` banner rather than as
    per-source `degraded` state (see docs/specs/active/gmail-global-auth-banner.md)."""
    sources = [s for s in db.get_sources(db_conn, enabled_only=True) if s["type"] == "gmail"]
    return [{"source_id": s["id"], "items_found": 0, "items_new": 0, "error": _AUTH_ERROR_MSG} for s in sources]


def fetch(source, db_conn, summarize=False):
    if get_auth_state() != "connected":
        # Global OAuth failure — not a per-source error. Surfaced once via the
        # sidebar banner; do not log it against this source (would falsely mark
        # a healthy source degraded). See the gmail-global-auth-banner spec.
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": _AUTH_ERROR_MSG}

    sender_email = (source["config_data"].get("email") or "").strip().lower()
    if not sender_email:
        logger.warning("gmail: source %s has no sender email configured", source["id"])
        return {"source_id": source["id"], "items_found": 0, "items_new": 0, "error": None}

    return _fetch_query(
        db_conn,
        f"{_base_query()} from:{sender_email}",
        summarize=summarize,
        source=source,
        create_missing=False,
    )


def fetch_gmail_inbox(db_conn, summarize=False):
    if get_auth_state() != "connected":
        return _flag_sources_auth_failed(db_conn)
    return _fetch_query(db_conn, _base_query(), summarize=summarize, create_missing=True)
