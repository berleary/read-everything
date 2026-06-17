# ReadEverything

A self-hosted content aggregator and AI digest engine. It pulls from many kinds of
source (RSS, newsletters, YouTube, Reddit, academic papers, scraped web), normalises
them into a single feed, summarises and ranks items with an LLM, and produces a daily
digest. FastAPI + HTMX backend, SQLite store, served to any browser on your network.

This is a portfolio version of a system I built and run for my own reading. It is shared
to show the architecture; it is not a turnkey product.

## What makes it interesting: pluggable fetchers

Different sources are fundamentally different content shapes. An RSS item, a YouTube
transcript, a Reddit daily roundup and an academic paper do not fit one schema, and
forcing them to makes every downstream feature awkward.

So each source type is its own module under [`server/fetchers/`](server/fetchers), and
each owns its content format completely. The shared contract between a fetcher and the
rest of the system is deliberately tiny: insert an item, mark a guid seen, return a
result dict. Everything else is type-specific.

```
server/fetchers/
  dispatcher.py   routes a fetch to the right module by source type
  detector.py     auto-detects a source's type/fetch method from a URL
  rss.py          RSS/Atom; thin entries follow the link for full text
  gmail.py        Gmail API (OAuth2) for newsletters
  youtube.py      transcript fetch; drops clips under 5 min via the Data API
  reddit.py       per-subreddit daily digest
  openalex.py     academic papers; over-fetch, rank by similarity to interests
  sitemap.py      sitemap discovery
  web.py          scraped web pages, full-body extraction
```

Adding a new source type is: write one module, register it in the dispatcher. Nothing
else in the system needs to know. See [docs/writing-a-fetcher.md](docs/writing-a-fetcher.md)
for the full guide.

## The rest of the system

- **LLM access** ([`server/llm.py`](server/llm.py)) is a thin, model-agnostic transport
  to any OpenAI-compatible chat/embeddings API. By default that is OpenAI: provide one
  API key and it works. Point `llm.api_base` at another provider or a local gateway
  ([OpenRouter](https://openrouter.ai), [LiteLLM](https://github.com/BerriAI/litellm),
  Ollama, ...) to switch. Each logical task (`card_summary`, `digest_extract`, `embed`,
  ...) maps to a model in config, so swapping a model is a config edit, not a code change.
- **Summaries & digest** ([`summarizer.py`](server/summarizer.py),
  [`digest.py`](server/digest.py)): per-item card/detailed summaries, plus a daily digest
  pipeline (window select, enrich, split/rank, LLM grouping and compose, markdown export).
- **Semantic search** ([`search_index.py`](server/search_index.py)): items are embedded
  and indexed in [Qdrant](https://qdrant.tech); search is a hybrid of vector similarity
  and keyword match.
- **Extraction** ([`extract.py`](server/extract.py)): [trafilatura](https://trafilatura.readthedocs.io)
  article-body extraction, with a Playwright render path for pages that need JS.
- **Scheduling** ([`scheduler.py`](server/scheduler.py)): APScheduler runs the fetch loop
  hourly and indexing on its own cadence.
- **API & UI** ([`server/routers/`](server/routers), [`templates/`](templates)): FastAPI
  routers with an HTMX + Jinja2 front end. Server-rendered, no JS build step, no
  client-side state.

## Stack

Python · FastAPI · HTMX + Jinja2 · SQLite · APScheduler · Qdrant · trafilatura ·
Playwright · OpenAI-compatible LLM API · Docker.

## Run locally

```bash
# Provide an API key (default provider is OpenAI):
export LLM_API_KEY=sk-...
docker compose up --build
# App on http://localhost:8081
```

Config lives in `$CONFIG_DIR/config.yaml` (see [`server/config.py`](server/config.py) for
the defaults and every tunable). Data and the SQLite DB live under `$DATA_DIR`.

## Notes

- Single-user, LAN-oriented by design. Source HTML is rendered without sanitisation
  because every source is one the user added themselves; exposing this beyond a trusted
  network would require sanitisation or sandboxing first.
- Secrets are environment/host only and are not committed.
