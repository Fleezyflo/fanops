"""Shared read-model primitives for the Studio (no HTTP, no Flask): pagination, the terminology glossary,
account-universe extraction and the batch-title lookup that several surfaces reuse. It imports no other `views_*` module,
so each of them can import it."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from fanops.ledger import Ledger
from fanops.models import Clip, Moment, Post

RECENT_WINDOW_HOURS = 24  # hours that count as recent
GRID_PAGE_SIZE = 24  # how many cards a page shows at once: more videos make the browser slow
REVIEW_FEED_SLICE = 12  # how many cards of an account Review shows first


@dataclass
class GridPage[T]:
    """A page of a list, how long the whole list is, and where the next page begins (None on the last one)."""

    items: list[T]
    total: int
    offset: int
    next_offset: int | None


def paginate[T](rows: list[T], offset: int, *, page_size: int = GRID_PAGE_SIZE) -> GridPage[T]:
    """The page of `rows` that begins at `offset`. One that is out of range begins at the nearest end."""
    total = len(rows)
    off = max(0, min(offset, total))
    page = rows[off : off + page_size]
    nxt = off + page_size if off + page_size < total else None
    return GridPage(items=page, total=total, offset=off, next_offset=nxt)


# What the Studio's own words mean. A page explains each at its first use (`_term.html`).
TERM_DEFS = {
    "moment": "a worth-clipping window in the source video",
    "cast": "which accounts a moment is routed to (uncast = all)",
    "lever": "a per-persona dial shaping its clips, hooks, captions",
    "batch": "a named, account-targeted group of ingested footage",
    "surface": "one account-on-one-platform destination for a clip",
    "integration": "the scheduler channel a handle+platform publishes through",
}


def term_def(key: int | str | None) -> str | None:
    """What a word means, None for one that is not there."""
    return TERM_DEFS.get(key) if isinstance(key, str) else None


def name_of_batch(led: Ledger, bid: str | None) -> str | None:
    b = led.get_batch(bid) if bid else None
    return b.name if b is not None else None


class Lineage(NamedTuple):
    """The moments of each video, the clips of each moment and the posts of each clip."""

    moments: dict[str, list[Moment]]
    clips: dict[str, list[Clip]]
    posts: dict[str, list[Post]]


def _by_parent[Row: (Moment, Clip, Post)](rows: Iterable[Row]) -> dict[str, list[Row]]:
    out: dict[str, list[Row]] = {}
    for r in rows:
        out.setdefault(r.parent_id, []).append(r)
    return out


def lineage_maps(led: Ledger) -> Lineage:
    return Lineage(_by_parent(led.moments.values()), _by_parent(led.clips.values()), _by_parent(led.posts.values()))


def account_color_hue(handle: str) -> int:
    """The colour of an account, 0 to 359, always the same for its handle."""
    h = hashlib.sha1((handle or "").encode(), usedforsecurity=False).hexdigest()
    return int(h[:8], 16) % 360


def hook_for_post(led: Ledger, post: Post) -> str:
    """The hook of the moment a post was cut from, or "" when there is none."""
    clip = led.clips.get(post.parent_id)
    moment = led.moments.get(clip.parent_id) if clip is not None else None
    return (moment.hook or "").strip() if moment is not None else ""


def clip_source_of(led: Ledger, clip_id: str) -> str | None:
    """The video that a clip was cut from."""
    clip = led.clips.get(clip_id)
    if clip is None:
        return None
    mom = led.moments.get(clip.parent_id)
    return mom.parent_id if mom is not None else None


def source_universe_for_clips(led: Ledger, clip_ids: Iterable[str]) -> list[tuple[str, str]]:
    """The videos these clips come from, each with the name of its file: the chips on Schedule and Results."""
    seen: dict[str, str] = {}
    for cid in clip_ids:
        sid = clip_source_of(led, cid)
        if not sid or sid in seen:
            continue
        src = led.sources.get(sid)
        seen[sid] = Path(src.source_path).name if src and src.source_path else sid
    return sorted(seen.items(), key=lambda kv: kv[1].lower())
