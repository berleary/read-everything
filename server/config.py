import os
from pathlib import Path

import yaml


DEFAULT_CONFIG = {
    "gmail_redirect_uri": "http://localhost:8081/auth/gmail/callback",
    # Gmail newsletters: pull only messages carrying this label. Create the label in
    # Gmail and filter your newsletters into it (so you do not need a dedicated account).
    "gmail": {
        "label": "newsletters",
        "lookback_days": 7,
    },
    "summarize_on_fetch": True,   # card-preview summary for new rss/gmail/youtube items (cheap via gateway)
    "dev_token_confirm_threshold": 10000,
    "warn_token_threshold": 20000,
    # AI uses any OpenAI-compatible chat/embeddings API. By default that is OpenAI:
    # set your key in $LLM_API_KEY (or llm.api_key) and it works. To use another provider
    # or a local gateway (OpenRouter, LiteLLM, Ollama, ...), point llm.api_base at it and
    # set the model ids below. Each task maps to a model; swapping one is a config edit.
    "llm": {
        "api_base": "https://api.openai.com/v1",
        "api_key": "",
        "tasks": {
            "digest_extract":   {"model": "gpt-4o-mini", "max_tokens": 300},
            "digest_compose":   {"model": "gpt-4o-mini", "max_tokens": 1500},
            "detailed_summary": {"model": "gpt-4o-mini", "max_tokens": 800},
            "card_summary":     {"model": "gpt-4o-mini", "max_tokens": 120},
            "reddit_select":    {"model": "gpt-4o-mini", "max_tokens": 400},
            "generic":          {"model": "gpt-4o-mini", "max_tokens": 400},
            "embed":            {"model": "text-embedding-3-small"},
        },
    },
    # Semantic search. Vectors live in Qdrant; the embed model is config.llm.tasks.embed.
    # Hybrid = union with keyword LIKE.
    "search": {
        "qdrant_url": "http://localhost:6333",
        "collection": "read_everything_items",
        "index_batch": 16,            # texts per embed call (keep modest for CPU-only gateways)
        "index_max_per_run": 96,      # cap per scheduled indexing run
        "index_interval_minutes": 15,
        "top_n": 50,                  # semantic hits to fetch per query
    },
    # Full-text article extraction at fetch time.
    # Reuses the trafilatura extractor (server/extract.py) to pull full bodies instead of stubs.
    "extract": {
        "enabled": True,              # global kill-switch
        "rss_min_words": 120,         # RSS feed-content word count below which we re-fetch + extract
        "static_timeout": 15,         # seconds for the static GET
        "user_agent": "read-everything/1.0 (+https://github.com/berleary/read-everything)",
        "max_per_fetch": 10,          # cap new extractions per source per fetch cycle
    },
    # OpenAlex journal-article retrieval.
    # Over-fetch candidates, rank by similarity to interest anchors, keep top-N as per-paper items.
    "openalex": {
        "per_page": 40,               # candidates fetched per query term (over-fetch, then rank down)
        "keep_top_n": 10,             # papers kept per fetch after interest ranking
        # kebab interest tag -> natural-language anchor (kebab tags embed poorly). Keys should
        # mirror config.digest.interests. These are example defaults; override in config.yaml.
        "interest_anchors": {
            "ai-agents": "AI agents, autonomous LLM agents, multi-agent systems, agentic workflows",
            "marketing-seo": "marketing, SEO, search engine optimization, content strategy, advertising",
            "work-org": "future of work, organizational behavior, workforce, management, automation of jobs",
            "risk-insurance": "risk management, insurance, actuarial science, liability",
        },
    },
    # Daily digest.
    "digest": {
        "enabled": True,
        "run_hour": 7,                  # daily cron fire time (in `timezone` below)
        "run_minute": 30,
        "timezone": "Europe/Dublin",    # DST-aware; resolved via APScheduler/pytz
        "window_hours": 24,             # fallback lookback when no prior digest exists
        "mark_read_after": True,        # clear the feed after the morning digest (clean slate)
        "interests": ["ai-agents", "marketing-seo", "work-org", "risk-insurance"],
        "export_markdown": False,
        "export_dir": "/data/digests",
    },
}


def load():
    config_dir = Path(os.environ.get("CONFIG_DIR", "/config"))
    config_path = config_dir / "config.yaml"

    loaded = {}
    if config_path.exists():
        with config_path.open("r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle) or {}

    config = DEFAULT_CONFIG.copy()
    if isinstance(loaded, dict):
        config.update(loaded)

    # Shallow-merge the nested digest block so a partial override in config.yaml
    # (e.g. just `digest: {enabled: false}`) keeps the remaining defaults.
    digest = DEFAULT_CONFIG["digest"].copy()
    user_digest = loaded.get("digest") if isinstance(loaded, dict) else None
    if isinstance(user_digest, dict):
        digest.update(user_digest)
    config["digest"] = digest

    # Shallow-merge the nested llm block (so config.yaml can override just api_base or
    # api_key, or a single task, without restating the whole registry).
    llm = DEFAULT_CONFIG["llm"].copy()
    user_llm = loaded.get("llm") if isinstance(loaded, dict) else None
    if isinstance(user_llm, dict):
        tasks = {**DEFAULT_CONFIG["llm"]["tasks"], **(user_llm.get("tasks") or {})}
        llm.update(user_llm)
        llm["tasks"] = tasks
    config["llm"] = llm
    if not config["llm"].get("api_key"):
        config["llm"]["api_key"] = os.environ.get("LLM_API_KEY", "")

    search = DEFAULT_CONFIG["search"].copy()
    user_search = loaded.get("search") if isinstance(loaded, dict) else None
    if isinstance(user_search, dict):
        search.update(user_search)
    config["search"] = search

    extract = DEFAULT_CONFIG["extract"].copy()
    user_extract = loaded.get("extract") if isinstance(loaded, dict) else None
    if isinstance(user_extract, dict):
        extract.update(user_extract)
    config["extract"] = extract

    gmail = DEFAULT_CONFIG["gmail"].copy()
    user_gmail = loaded.get("gmail") if isinstance(loaded, dict) else None
    if isinstance(user_gmail, dict):
        gmail.update(user_gmail)
    config["gmail"] = gmail

    openalex = DEFAULT_CONFIG["openalex"].copy()
    user_oa = loaded.get("openalex") if isinstance(loaded, dict) else None
    if isinstance(user_oa, dict):
        anchors = {**DEFAULT_CONFIG["openalex"]["interest_anchors"], **(user_oa.get("interest_anchors") or {})}
        openalex.update(user_oa)
        openalex["interest_anchors"] = anchors
    config["openalex"] = openalex

    return config
