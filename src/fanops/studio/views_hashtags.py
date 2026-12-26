"""Hashtags page read-model (pure; ZERO network): which posts wait for which name, the names of each video, and what
Instagram says about the names it was asked for. Which three a post gets is `tag_line`'s decision."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TypedDict

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.hashtags import LIKES, load_measurements, ranked_tags
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Platform
from fanops.source_tags_sidecar import has_catalog, load_catalog
from fanops.tag_activity import Activity
from fanops.tag_line import TAGS_INCOMPLETE, due_lines, load_reads

# What a platform's number counts, where a name's activity is not what the word says.
_COUNTS = {"tiktok": "TikTok's number is every view a name ever had, not the views of this week."}
_WHY = {  # why a name has no count, by `tag_activity`'s reason; any other reason is a stop of the whole platform
    "never_measured": "not counted yet",
    "stale": "its count is too old",
    "count_failed": "its last count failed",
    "no_recent_reel": "no recent Reel under it",
    "undated": "its count has no date",
}


@dataclass(frozen=True)
class WaitedName:
    """A name of the post's clip that does not count for it. `at` is when it was last counted, None for never."""

    tag: str
    why: str
    at: str | None


@dataclass(frozen=True)
class WaitingPost:
    post_id: str
    account: str
    slot: str | None
    video: str
    reason: str  # how many of its three tags it has, and what the rest waits for
    names: list[WaitedName]


@dataclass(frozen=True)
class PlatformWait:
    """The posts of one platform due within seven days that have no three tags yet."""

    platform: str
    due: int
    posts: list[WaitingPost]
    counts: str  # what the platform's number counts, where that needs saying


@dataclass
class VideoNames:
    """One video. `at` is when it was named, None while it is not."""

    title: str
    at: str | None = None
    tags: list[str] = field(default_factory=list)


class Counted(TypedDict):
    """A name and its likes on Instagram."""

    tag: str
    likes: float | None
    at: str | None


@dataclass
class HashtagsPage:
    """The whole /hashtags read-model. `error` says which file could not be read, and the rest is empty then."""

    waits: list[PlatformWait] = field(default_factory=list[PlatformWait])
    videos: list[VideoNames] = field(default_factory=list[VideoNames])
    numbers: list[Counted] = field(default_factory=list[Counted])  # the most likes first
    error: str | None = None

    @property
    def named(self) -> int:
        return sum(v.at is not None for v in self.videos)


def _why(name: Activity) -> str:
    if name.value is not None:
        return "nobody uses it"
    return _WHY.get(name.reason or "", f"counting stopped: {name.reason}")


def _waits(cfg: Config, led: Ledger) -> list[PlatformWait]:
    due: dict[str, int] = {}
    waiting: dict[str, list[WaitingPost]] = {}
    for post, line in due_lines(cfg, led, load_reads(cfg), cfg.host.now()):
        platform = post.platform.value
        due[platform] = due.get(platform, 0) + 1
        if line.reason is None:
            continue
        source = led.sources[led.moments[led.clips[post.parent_id].parent_id].parent_id]
        waiting.setdefault(platform, []).append(
            WaitingPost(
                post_id=post.id,
                account=post.account,
                slot=post.scheduled_time,
                video=(source.title or "").strip() or source.id,
                reason=line.reason.removeprefix(f"{TAGS_INCOMPLETE}: "),
                names=[WaitedName(tag, _why(name), name.measured_at) for tag, name in line.waits],
            )
        )
    return [
        PlatformWait(p.value, due[p.value], waiting.get(p.value, []), _COUNTS.get(p.value, ""))
        for p in Platform
        if p.value in due
    ]


def hashtags_page(cfg: Config, *, led: Ledger) -> HashtagsPage:
    """Assemble the /hashtags read-model with ZERO network. A torn file is logged and shown, never a 500."""
    try:
        catalogue, known, waits = load_catalog(cfg), load_measurements(cfg), _waits(cfg, led)
    except ControlFileError as e:
        get_logger(cfg)("hashtags", "store", "store_unreadable", err=str(e)[:160])
        return HashtagsPage(error=str(e))
    videos: list[VideoNames] = []
    for source in led.sources.values():
        video, row = VideoNames((source.title or "").strip() or source.id), catalogue.get(source.id)
        if row is not None and has_catalog(row):
            video.at, video.tags = row["catalog_at"], row["catalog"]
        videos.append(video)
    numbers: list[Counted] = [
        {"tag": t, "likes": known[t].get(LIKES), "at": known[t].get("measured_at")} for t in ranked_tags(known)
    ]
    return HashtagsPage(waits=waits, videos=videos, numbers=numbers)
