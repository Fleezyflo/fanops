"""Small rules for text that the model or a provider wrote: what is cleaned out of it, and which links count."""

from __future__ import annotations

import re
from urllib.parse import urlparse


def safe_public_url(url: str | None) -> str | None:
    """The link that a provider reports, when it is one: https, with a host and without a space. None otherwise. What
    the operator pastes goes through `post_link`."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if any(c.isspace() for c in url):
        return None
    try:
        u = urlparse(url)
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
    """Clean a text that the model wrote or that was heard: dashes become commas, curly quotes straight ones, and
    invisible characters go. Doing it twice changes nothing. `max_words` cuts it afterwards."""
    if text is None:
        return None
    text = _DASHES.sub(", ", text)
    text = _SQUO.sub("'", text)
    text = _DQUO.sub('"', text)
    text = text.replace(" ", " ")  # non-breaking space -> regular space
    text = _ZEROWIDTH.sub("", text)
    text = re.sub(r"\s+", " ", text).strip().strip(" ,")
    if max_words is not None:
        text = " ".join(text.split()[:max_words]).strip(" ,")
    return text
