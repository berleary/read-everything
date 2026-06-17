"""Model-agnostic transport to any OpenAI-compatible chat/embeddings API.

By default this is OpenAI directly: provide an API key and it works. Point
`llm.api_base` at any other OpenAI-compatible endpoint (OpenRouter, a local
LiteLLM/Ollama gateway, ...) to use a different provider. The app holds only one
API key, no per-provider credentials. Each logical task maps to a model in config
(`llm.tasks`), so swapping a model is a config edit, not a code change.
"""
import json
import logging
import os
import re
import time

import requests

from server import config

logger = logging.getLogger(__name__)

_DEFAULT_API_BASE = "https://api.openai.com/v1"
_TIMEOUT = 240  # network round-trip; some models and embeddings can be slow to respond


def _api_base() -> str:
    return (config.load().get("llm", {}).get("api_base") or _DEFAULT_API_BASE).rstrip("/")


def _key() -> str:
    """API key: env first (compose/CI), then config (`llm.api_key`)."""
    return os.environ.get("LLM_API_KEY") or config.load().get("llm", {}).get("api_key", "")


def _task_config(task: str) -> dict:
    tasks = config.load().get("llm", {}).get("tasks", {})
    cfg = tasks.get(task)
    if not cfg or not cfg.get("model"):
        raise RuntimeError(f"llm: no model configured for task {task!r}")
    return cfg


def _post(path: str, payload: dict, timeout: int = _TIMEOUT) -> dict:
    resp = requests.post(
        _api_base() + path,
        json=payload,
        headers={"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def run_task(task: str, system: str, user: str, *, model: str | None = None,
             max_tokens: int | None = None, label: str = "") -> str:
    """Run a configured task through the gateway and return the model's text reply.

    `model` / `max_tokens` override the task's config when given. Raises on transport
    error or empty response.
    """
    cfg = _task_config(task)
    use_model = model or cfg["model"]
    use_max = max_tokens or cfg.get("max_tokens", 800)

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user})

    t0 = time.monotonic()
    data = _post("/v1/chat/completions",
                 {"model": use_model, "messages": messages, "max_tokens": use_max})
    elapsed = time.monotonic() - t0

    choices = data.get("choices") or []
    text = (choices[0].get("message", {}).get("content") if choices else None)
    if not text:
        raise RuntimeError(f"llm: empty response for task {task!r} from {use_model}")

    usage = data.get("usage", {})
    tag = f"[{label}] " if label else ""
    logger.info(
        "llm task=%s %smodel=%s %d in / %d out tokens, %.1fs",
        task, tag, use_model,
        usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0), elapsed,
    )
    return text.strip()


def embed(texts: list[str]) -> list[list[float]]:
    """Embed texts via the configured embed model. Returns one vector per input."""
    cfg = _task_config("embed")
    t0 = time.monotonic()
    data = _post("/v1/embeddings", {"model": cfg["model"], "input": texts})
    logger.info("llm task=embed model=%s n=%d %.1fs", cfg["model"], len(texts), time.monotonic() - t0)
    return [row["embedding"] for row in data["data"]]


def parse_json_object(text: str) -> dict:
    """Parse a JSON object from a model reply, tolerating ```json fences / stray prose."""
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    if start != -1:
        depth = 0
        for i in range(start, len(cleaned)):
            ch = cleaned[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(cleaned[start:i + 1])
    return json.loads(cleaned)  # re-raise the original JSONDecodeError
