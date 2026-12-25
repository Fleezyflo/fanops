"""Deterministic AI-tell sanitizer applied to ALL LLM / transcript-derived text before it is
stored or burned on-screen. The HARD guarantee behind the prompt's 'no em-dash' instruction:
no em/en-dash, curly quote, or invisible character survives, regardless of model compliance.
Idempotent; None-safe; leaves Arabic and hashtag text untouched. Codepoints as \\u escapes."""

from __future__ import annotations

import re
from urllib.parse import urlparse


def safe_public_url(url: str | None) -> str | None:
    """Return `url` iff it is a well-formed https:// URL with a host — the only shape a public IG/TikTok
    permalink takes — else None. Guards a malformed/non-https value captured from a backend (a hosted
    publicUrl) from being persisted and later surfaced as a dead 'live URL' (M2).
    https-only on purpose: a public social permalink is always https; a non-https value here is malformed.
    None-safe, never raises. Operator-supplied URLs (`fanops resolve --url`, Studio mark-posted) are NOT
    routed through this — they are explicit operator intent, not untrusted backend capture."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if any(c.isspace() for c in url):
        return None  # a permalink has NO internal whitespace; an
    try:
        u = urlparse(url)  # embedded newline/tab/space is a malformed/injected url
    except (ValueError, TypeError):
        return None
    return url if u.scheme == "https" and u.netloc else None


# A link to one post, as each platform writes it: the post's id and, where the link says so, the account's name there. A
# profile leads to no post, and a short link (vm.tiktok.com/…, instagram.com/share/…) does not say to which.
_POST_LINK = {
    "instagram": re.compile(
        r"https://(?:www\.)?instagram\.com/(?:(?!share/)(?P<name>[\w.]+)/)?(?:reels?|p|tv)/(?P<id>[\w-]+)", re.ASCII
    ),
    "tiktok": re.compile(r"https://(?:www\.)?tiktok\.com/@(?P<name>[\w.-]+)/video/(?P<id>\d+)", re.ASCII),
    "youtube": re.compile(
        r"https://(?:(?:www\.|m\.)?youtube\.com/(?:shorts/|watch\?v=)|youtu\.be/)(?P<id>[\w-]{11})(?P<name>)", re.ASCII
    ),
}


def post_link(platform: str, url: str | None) -> re.Match[str] | None:
    """`url` up to the id of the post it leads to, with the groups `id` and `name`; None if that is no post on `platform`."""
    return _POST_LINK[platform].match((url or "").strip())


_DASHES = re.compile(r"\s*[—–‒―]\s*")  # em / en / figure / horizontal-bar -> ", "
_SQUO = re.compile(r"[‘’‛]")  # curly single -> straight '
_DQUO = re.compile(r"[“”‟]")  # curly double -> straight "
_ZEROWIDTH = re.compile(r"[\u200B\u200C\u200D\uFEFF]")  # zero-width / joiners / BOM -> dropped


def sanitize_generated_text(text: str | None, *, max_words: int | None = None) -> str | None:
    """Strip AI-tell punctuation + invisibles from LLM / transcript-derived text. None -> None.
    Dashes become a comma-space (preserving the clause break naturally); curly quotes straighten;
    NBSP -> space; zero-width chars drop. Optional max_words trims AFTER cleanup so the kept words
    are real. Idempotent — safe to re-apply (e.g. a one-shot migration over already-stored text)."""
    if text is None:
        return None
    text = _DASHES.sub(", ", text)
    text = _SQUO.sub("'", text)
    text = _DQUO.sub('"', text)
    text = text.replace(" ", " ")  # non-breaking space -> regular space
    text = _ZEROWIDTH.sub("", text)
    text = re.sub(r"\s+", " ", text).strip().strip(" ,")  # collapse runs, drop dash-artifact edge commas
    if max_words is not None:
        text = " ".join(text.split()[:max_words]).strip(" ,")  # a trim boundary can't leave a dangling comma
    return text
