"""What the Review page shows: one account's posts that wait for a decision, each with the clip as it is, what would be
sent, the slot an approval gives it, and why it is held. Pure reads, no Flask."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fanops.caption_compose import send_caption, send_hold, split_posted_caption
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, Post
from fanops.post.media import resolve_media_path
from fanops.schedule import slot_on_approval
from fanops.tag_activity import UNITS, recent_activity
from fanops.tag_line import Reads, load_reads


def _count_text(n: float | None) -> str | None:
    """Print a measurement readably without hiding activity: an integer as is (`48`), a fraction of 1 or more
    to one decimal place (`4.3`, `118.5`, `5730.5`), a fraction under 1 to two significant digits (`0.14`,
    `0.04`), so a positive number never prints as `0`. Never scientific notation."""
    if n is None:
        return None
    f = float(n)
    if f.is_integer():
        return str(int(f))
    places = 1 if f >= 1 else 1 - math.floor(math.log10(f))  # under 1: two significant digits
    return format(f, f".{places}f").rstrip("0").rstrip(".")


@dataclass(frozen=True)
class TagMetric:
    """One tag the post sends, with the number `tag_line` ranked it by on the post's platform and that
    platform's unit (`tag_activity.UNITS`). value None = not measured recently."""

    tag: str
    value: float | None = None
    unit: str = ""

    @property
    def value_text(self) -> str | None:
        return _count_text(self.value)


@dataclass(frozen=True)
class SurfacePost:
    """One waiting post, as its card shows it."""

    post_id: str
    account: str
    platform: str
    clip_id: str
    video: str  # the address of the clip; it changes with the file, so that no browser plays an old cut
    seconds: float | None  # the length of that file
    hook: str
    draw_hook: bool  # the file does not carry the hook, so the page draws it over the player
    caption: str
    tags: list[TagMetric]
    slot: str  # when the post goes out, if it is approved now
    held: str | None  # why it would wait in its slot all the same
    reason: str  # why the moment was picked
    source_id: str
    source_name: str


@dataclass(frozen=True)
class HeldClip:
    """A clip that has no post yet, because the brand check stopped its caption or nobody could write one."""

    clip_id: str
    video: str
    reason: str
    ask_again: bool  # its captions are asked for once more; else it goes on with the ones it has
    source_name: str


def waiting(led: Ledger, *, batch: str | None = None, source: str | None = None) -> dict[str, list[Post]]:
    """The posts that wait for a decision, by account: the newest day first, the clips of one video together."""
    found: dict[str, list[Post]] = {}
    for post in led.review_posts():
        clip = led.clips[post.parent_id]
        if clip.held or batch not in (None, post.batch_id) or source not in (None, _source_id(led, clip)):
            continue
        found.setdefault(post.account, []).append(post)
    for posts in found.values():
        posts.sort(key=lambda p: (_source_id(led, led.clips[p.parent_id]), _start(led, p), p.id))
        posts.sort(key=lambda p: (p.created_at or "")[:10], reverse=True)
    return dict(sorted(found.items()))


def held_clips(cfg: Config, led: Ledger, active: list[str], *, source: str | None = None) -> dict[str, list[HeldClip]]:
    """The clips on hold, by the account that would post them: the one the moment was picked for, else every `active` one."""
    found: dict[str, list[HeldClip]] = {}
    for clip in led.clips.values():
        if not clip.held or led.is_suppressed(clip) or source not in (None, _source_id(led, clip)):
            continue
        held = HeldClip(
            clip_id=clip.id,
            video=_video(cfg, clip),
            reason=clip.held_reason or "held",
            ask_again=(clip.held_reason or "").startswith("caption_given_up"),
            source_name=_source_name(led, clip),
        )
        for account in led.moments[clip.parent_id].affinities or active:
            found.setdefault(account, []).append(held)
    return found


def cards(cfg: Config, led: Ledger, posts: list[Post], *, now: datetime) -> list[SurfacePost]:
    """The cards of these posts. The tag files are read once for all of them."""
    reads = load_reads(cfg)
    return [_surface(cfg, led, post, reads=reads, now=now) for post in posts]


def _surface(cfg: Config, led: Ledger, post: Post, *, reads: Reads, now: datetime) -> SurfacePost:
    clip = led.clips[post.parent_id]
    moment = led.moments[clip.parent_id]
    platform = post.platform.value
    text, tags = send_caption(cfg, led, post, reads=reads, now=now)
    hook = (moment.hook or "").strip()

    def number(tag: str) -> float | None:
        return recent_activity(platform, tag, store=reads.store, measurements=reads.measurements, now=now).value

    return SurfacePost(
        post_id=post.id,
        account=post.account,
        platform=platform,
        clip_id=clip.id,
        video=_video(cfg, clip),
        # A clip cut again has the new length. One cut before clips kept it has only its post's.
        seconds=post.cut_seconds if clip.cut_seconds is None else clip.cut_seconds,
        hook=hook,
        draw_hook=bool(hook) and clip.hook_burn_failed,
        caption=split_posted_caption(text)[0],
        tags=[TagMetric(tag, number(tag), UNITS.get(platform, "")) for tag in tags],
        slot=slot_on_approval(cfg, led, post, now=now),
        held=send_hold(cfg, led, post, reads=reads, now=now),
        reason=moment.reason or "",
        source_id=moment.parent_id,
        source_name=_source_name(led, clip),
    )


def _source_id(led: Ledger, clip: Clip) -> str:
    return led.moments[clip.parent_id].parent_id


def _start(led: Ledger, post: Post) -> float:
    return led.moments[led.clips[post.parent_id].parent_id].start


def _source_name(led: Ledger, clip: Clip) -> str:
    source = led.sources.get(_source_id(led, clip))
    return "" if source is None else source.title or Path(source.source_path).name


def _video(cfg: Config, clip: Clip) -> str:
    path = resolve_media_path(cfg, clip.path)
    return f"/clips/{clip.id}?v={path.stat().st_mtime_ns if path else 0}"
