"""Shared HTML→plain-text cleaner for everything fed to the LLM tasks and the digest.

Newsletters inject long runs of invisible "preheader" spacer characters (combining
grapheme joiner, soft hyphen, figure space, zero-width family) for inbox-preview
spacing. Left in, they survive tag-stripping and dominate the first words a model
sees. This is the single cleaner both `summarizer` and `digest` use. See
docs/specs/active/content-extraction-cleanup.md.
"""
import html
import re

# Zero-width / format / invisible chars to delete outright.
_INVISIBLE = re.compile(
    "[­͏​‌‍‎‏⁠⁡⁢⁣⁤᠎﻿]"
)
# Unicode spaces to normalise to a plain space before whitespace-collapse.
_UNICODE_SPACE = re.compile(
    "[              　]"
)
_STYLE = re.compile(r"<style[^>]*>.*?</style>", re.DOTALL | re.IGNORECASE)
_SCRIPT = re.compile(r"<script[^>]*>.*?</script>", re.DOTALL | re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")


def clean_text(content: str) -> str:
    """Strip markup + decode entities + remove invisible spacer spam → collapsed plain text."""
    text = content or ""
    if "<" in text and ">" in text:
        text = _STYLE.sub(" ", text)
        text = _SCRIPT.sub(" ", text)
        text = _TAG.sub(" ", text)
    text = html.unescape(text)
    text = _INVISIBLE.sub("", text)
    text = _UNICODE_SPACE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()
