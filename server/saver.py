import os
import re
from datetime import datetime, timezone
from pathlib import Path


def _save_dir():
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    save_dir = data_dir / "saved"
    save_dir.mkdir(exist_ok=True)
    return save_dir


def _safe_filename(text, max_len=60):
    text = re.sub(r'[^\w\s\-]', '', text, flags=re.UNICODE)
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:max_len]


def save_item(item, existing_path=None):
    """Write item to a markdown file in /data/saved/. Returns the file path.

    When existing_path is provided, write to that exact path (preserves filename
    on rewrites). When None, compute a fresh path from date/source/title.
    """
    source_name = item.get("source_name", "Unknown")
    item_title = item.get("title", "Untitled")
    if existing_path is not None:
        filepath = Path(existing_path)
        filepath.parent.mkdir(parents=True, exist_ok=True)
    else:
        save_dir = _save_dir()
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        source = _safe_filename(source_name)
        title = _safe_filename(item_title)
        filename = f"{date_str} - {source} - {title}.md"
        filepath = save_dir / filename

    url = item.get("url", "")
    fetched_at = item.get("fetched_at", "")
    saved_at = datetime.now(timezone.utc).isoformat()
    content = item.get("content", "") or ""
    summary = (item.get("summary") or "").strip()
    detailed_summary = (item.get("detailed_summary") or "").strip()

    sections = [
        "---",
        f"title: {item_title}",
        f"source: {source_name}",
        f"url: {url}",
        f"fetched_at: {fetched_at}",
        f"saved_at: {saved_at}",
        "---",
        "",
        f"# {item_title}",
        "",
    ]
    if summary:
        sections.extend([f"> {summary}", ""])
    if detailed_summary:
        sections.extend(["## Summary", "", detailed_summary, ""])
    if detailed_summary or summary:
        sections.extend(["## Original", ""])
    sections.append(content)
    note = "\n".join(sections) + "\n"
    filepath.write_text(note, encoding="utf-8")
    return filepath
