# src/fanops/hashtags.py
"""How a hashtag is written, and the reader of Instagram's numbers. Which three a post gets is `tag_line`'s decision."""

from __future__ import annotations

import json
import re

from fanops.errors import ControlFileError, reason

ARTIST_HANDLE = "@mohflowmusic"
LIKES = "current_top_reel_like_max_7d"  # the most likes of a Reel posted under the name in the last seven days
LIKES_AT = "current_top_reel_like_max_7d_at"  # when that number was read; an answer without a Reel keeps the older one
CAPTION_TAG_RE = re.compile(r"#[0-9A-Za-z_؀-ۿ]+")  # a hashtag in a caption: Latin + Arabic-block letters


def norm_tag(tag: str) -> str:
    """Canonicalise one tag: strip, lowercase, exactly one leading '#', no inner spaces. '' -> ''."""
    if not tag:
        return ""
    t = tag.strip().lower().lstrip("#").strip()
    return f"#{t}" if t else ""


def artist_tag_norms(artist_name: str | None = None) -> frozenset[str]:
    """Artist display-name tag and handle tag. Neither is a stranger's search.

    Display name: drop whitespace, then `norm_tag`. `norm_tag` keeps an inner
    space, so `"Moh Flow"` is not `#mohflow` until the space is removed.
    Handle: `norm_tag` of `ARTIST_HANDLE` with the leading `@` stripped
    (`@mohflowmusic` → `#mohflowmusic`).
    """
    name = artist_name if isinstance(artist_name, str) else ""
    collapsed = "".join(name.split())
    handle = ARTIST_HANDLE.removeprefix("@")
    out: set[str] = set()
    for raw in (collapsed, handle):
        n = norm_tag(raw)
        if n:
            out.add(n)
    return frozenset(out)


def _dedupe_norm(seq) -> list[str]:
    """Normalize + dedupe a tag sequence, preserving first-seen order."""
    out: list[str] = []
    seen: set[str] = set()
    for t in seq or []:
        n = norm_tag(t) if isinstance(t, str) else ""
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _num(v) -> float | None:
    """One verbatim non-negative platform number, or None. Bools are never numbers here."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
        return None
    return float(v)


def load_measurements(cfg) -> dict[str, dict]:
    """What Instagram said about each name it was asked for: `measured_at`, the `source` that answered (graph or safari),
    `LIKES` with `LIKES_AT` once a recent Reel showed likes, and `failed` ({reason, at}) after a try without an answer. Absent file -> {}. Corrupt JSON or a non-object top-level raises ControlFileError: missing and torn are
    not the same silent {}."""
    p = cfg.hashtags_path
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise ControlFileError(f"{p.name} invalid: {reason(e)}") from e
    if not isinstance(raw, dict):
        raise ControlFileError(f"{p.name} invalid: top-level must be an object, got {type(raw).__name__}")
    out: dict[str, dict] = {}
    for k, v in raw.items():
        tag = norm_tag(k)
        if not tag or not isinstance(v, dict):
            continue
        rec: dict = {field: v[field] for field in ("measured_at", "source", LIKES_AT) if isinstance(v.get(field), str)}
        if likes := _num(v.get(LIKES)):
            rec[LIKES] = likes
        if isinstance(v.get("failed"), dict):
            rec["failed"] = v["failed"]
        if "measured_at" in rec or "failed" in rec:
            out[tag] = rec
    return out


def ranked_tags(measurements: dict[str, dict]) -> list[str]:
    """The measured names, most likes first; one without a recent Reel comes last."""
    return sorted(measurements, key=lambda t: (-measurements[t].get(LIKES, 0.0), t))


def without_tags(text: str) -> str:
    """Strip `CAPTION_TAG_RE` matches and leftover `#` tokens, then collapse whitespace."""
    text = CAPTION_TAG_RE.sub("", text or "")
    text = re.sub(r"#\S*", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def split_posted_caption(text) -> tuple[str, list[str]]:
    """Split a composed send string into `(sentence, tag_tokens)`.

    The sentence is `without_tags`, the same strip `compose_posted_caption` uses.
    Tag tokens are `CAPTION_TAG_RE` matches, then leftover `#…` tokens that regex did not take.
    """
    raw = text or ""
    tokens = list(CAPTION_TAG_RE.findall(raw))
    rest = CAPTION_TAG_RE.sub("", raw)
    for tok in re.findall(r"#\S*", rest):
        body = tok[1:] if tok.startswith("#") else tok
        if body:
            tokens.append(tok)
    return without_tags(raw), tokens
