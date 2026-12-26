"""How a hashtag is written, and the reader of Instagram's numbers. Which three a post gets is `tag_line`'s decision."""

from __future__ import annotations

import re
from typing import Final, TypedDict

from fanops.config import Config
from fanops.controlio import read_json

ARTIST_HANDLE = "@mohflowmusic"
LIKES: Final = "current_top_reel_like_max_7d"  # the most likes of a Reel posted under the name in the last seven days
LIKES_AT: Final = (
    "current_top_reel_like_max_7d_at"  # when that number was read; an answer without a Reel keeps the older one
)
CAPTION_TAG_RE = re.compile(r"#[0-9A-Za-z_؀-ۿ]+")  # a hashtag in a caption: Latin + Arabic-block letters


class Failure(TypedDict):
    """A name could not be counted."""

    reason: str
    at: str


class Measurement(TypedDict, total=False):
    """What Instagram said about a name (`hashtags.json`). After a try without an answer it has `failed`."""

    measured_at: str
    source: str  # who answered: graph or safari
    current_top_reel_like_max_7d: float  # LIKES
    current_top_reel_like_max_7d_at: str  # LIKES_AT
    failed: Failure


def norm_tag(tag: str) -> str:
    """A hashtag as it is compared: small letters, one `#`, no spaces around it."""
    if not tag:
        return ""
    t = tag.strip().lower().lstrip("#").strip()
    return f"#{t}" if t else ""


def artist_tag_norms(artist_name: str = "") -> frozenset[str]:
    """The tags that are the artist's name or handle: nobody finds the artist by them who does not know the artist."""
    names = ("".join(artist_name.split()), ARTIST_HANDLE.removeprefix("@"))
    return frozenset(n for name in names if (n := norm_tag(name)))


def dedupe_norm(seq: list[str]) -> list[str]:
    """The tags as they are compared, each once, in their order."""
    return list(dict.fromkeys(n for t in seq if (n := norm_tag(t))))


def platform_number(v: object) -> float | None:
    """A number that a platform sent, None when it is none or below zero."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
        return None
    return float(v)


def load_measurements(cfg: Config) -> dict[str, Measurement]:
    """What Instagram said about each name it was asked for. A file that is torn or of another shape raises
    ControlFileError: it is not the same as none."""
    p = cfg.hashtags_path
    return {norm_tag(name): said for name, said in read_json(p, dict[str, Measurement]).items()} if p.exists() else {}


def ranked_tags(measurements: dict[str, Measurement]) -> list[str]:
    """The measured names, most likes first; one without a recent Reel comes last."""
    return sorted(measurements, key=lambda t: (-measurements[t].get(LIKES, 0.0), t))


def without_tags(text: str) -> str:
    """A text without its hashtags."""
    text = CAPTION_TAG_RE.sub("", text or "")
    text = re.sub(r"#\S*", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def split_posted_caption(text: str) -> tuple[str, list[str]]:
    """A sent text as its sentence (`without_tags`) and its hashtags."""
    raw = text or ""
    tokens = list(CAPTION_TAG_RE.findall(raw))
    rest = CAPTION_TAG_RE.sub("", raw)
    for tok in re.findall(r"#\S*", rest):
        body = tok[1:] if tok.startswith("#") else tok
        if body:
            tokens.append(tok)
    return without_tags(raw), tokens
