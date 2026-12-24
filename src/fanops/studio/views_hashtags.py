"""Hashtags page read-model (pure; ZERO network): the names of each video, and what Instagram says about the names it
was asked for. Which three a post gets is `tag_line`'s decision."""

from __future__ import annotations

from dataclasses import dataclass, field

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.hashtags import LIKES, load_measurements, ranked_tags
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.source_tags_sidecar import _has_catalog, load_catalog


@dataclass
class VideoNames:
    """One video. `at` is when it was named, None while it is not."""

    title: str
    at: str | None = None
    tags: list[str] = field(default_factory=list)


@dataclass
class HashtagsPage:
    """The whole /hashtags read-model. `error` says which file could not be read, and the rest is empty then."""

    videos: list[VideoNames] = field(default_factory=list)
    numbers: list[dict] = field(default_factory=list)  # [{tag, likes, at}], the most likes first
    error: str | None = None

    @property
    def named(self) -> int:
        return sum(v.at is not None for v in self.videos)


def hashtags_page(cfg: Config, *, led: Ledger) -> HashtagsPage:
    """Assemble the /hashtags read-model with ZERO network. A torn file is logged and shown, never a 500."""
    try:
        catalogue, known = load_catalog(cfg), load_measurements(cfg)
    except ControlFileError as e:
        get_logger(cfg)("hashtags", "store", "store_unreadable", err=str(e)[:160])
        return HashtagsPage(error=str(e))
    videos = []
    for source in led.sources.values():
        row = catalogue.get(source.id) or {}
        named = {"at": row["catalog_at"], "tags": row["catalog"]} if _has_catalog(row) else {}
        videos.append(VideoNames(title=(source.title or "").strip() or source.id, **named))
    numbers = [{"tag": t, "likes": known[t].get(LIKES), "at": known[t].get("measured_at")} for t in ranked_tags(known)]
    return HashtagsPage(videos=videos, numbers=numbers)
