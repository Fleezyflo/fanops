"""Shared read-model primitives for the Studio (no HTTP, no Flask): pagination, the terminology glossary,
account-universe extraction and the batch-title lookup that several surfaces reuse. Imports ONLY fanops.* —
never a sibling views_* module — so every surface module AND the views.py facade can depend on it without an
import cycle."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from fanops.ledger import Ledger
from fanops.models import ClipState, Post

_log = logging.getLogger("fanops.studio.views_common")

RECENT_WINDOW_HOURS = 24  # spec §6: "what just shipped" read-only context window
GRID_PAGE_SIZE = 24  # max cards rendered per surface page — rendering all 164 <video> at
# once is a real perf + usability problem (the black-box-wall report);
# the total stays VISIBLE with a show-more link, never silent truncation
REVIEW_FEED_SLICE = 12  # U6: initial per-account Review feed page — lazy-load reveals the rest


@dataclass
class GridPage:
    """A paginated slice of a card/row list for the Review/Publish grids. `items` is the visible page;
    `total` is the full count (shown so nothing is silently truncated); `next_offset` is the offset for
    the show-more link, or None when this is the last page."""

    items: list
    total: int
    offset: int
    next_offset: int | None


def paginate(rows: list, offset: int, *, page_size: int = GRID_PAGE_SIZE) -> GridPage:
    """Slice `rows` to one page. Clamps a negative/oversize offset into range; next_offset is None when
    the page reaches the end. Pure — no I/O, trivially testable."""
    total = len(rows)
    off = max(0, min(offset, total))
    page = rows[off : off + page_size]
    nxt = off + page_size if off + page_size < total else None
    return GridPage(items=page, total=total, offset=off, next_offset=nxt)


# A clip is "prepared" (produced, awaiting crosspost) when it has NO posts yet and isn't held — these
# post-less clips used to vanish from Review entirely (the 57-clips-0-posts bug). Only actionable
# in-flight states qualify; retired/error/terminal clips are not surfaced as prepare-able.
PREPARABLE_STATES = (ClipState.rendered, ClipState.captions_requested, ClipState.captioned, ClipState.queued)


# S9 — the plain-language glossary for the insider terms the IA leans on. One frozen source of truth, rendered
# inline (keyboard-accessible) at each term's first use per surface via the _term.html macro + term_def().
TERM_DEFS = {
    "moment": "a worth-clipping window in the source video",
    "cast": "which accounts a moment is routed to (uncast = all)",
    "lever": "a per-persona dial shaping its clips, hooks, captions",
    "batch": "a named, account-targeted group of ingested footage",
    "surface": "one account-on-one-platform destination for a clip",
    "variant": "this account's own version of the clip (its hook/cut/caption)",
    "integration": "the scheduler channel a handle+platform publishes through",
}


def term_def(key) -> str | None:
    """S9 — the plain-language definition for an insider term, or None for an unknown/non-string key (fail-soft:
    a typo in a template never 500s a surface). Pure read over the frozen TERM_DEFS."""
    return TERM_DEFS.get(key) if isinstance(key, str) else None


def accounts_in(rows) -> list[str]:
    """Distinct, sorted account handles present in a built read-model list — the per-surface chip UNIVERSE,
    derived from the POSTS in that list (never Accounts.active(), so a retired account's history stays
    filterable). Dual-shape (P5 R4): dataclass rows expose `.account`; publish_queue returns plain dicts
    with `r["account"]`. Review CARDS are not rows (a card has a list of `surfaces`, no scalar account) — do
    NOT pass cards here; collect their surface accounts with `{s.account for c in cards for s in c.surfaces}`."""
    return sorted({(r["account"] if isinstance(r, dict) else r.account) for r in rows})


def _batch_title(led: Ledger, bid: str | None) -> str | None:
    # Face 5: resolve a denormalized Post.batch_id to its Batch.name defensively — a dangling id (batch gone)
    # yields None (renders no label), never an AttributeError. Dict lookup, no I/O.
    b = led.get_batch(bid) if bid else None
    return b.name if b is not None else None


# MOL-781: transient classification reads Post.error_kind — never substring-scans error_reason.
# MOL-812: daemon retry count is Post.daemon_transient_retry (int field), not an error_reason prefix.


def is_transient_failure(post) -> bool:
    """True when the failure site stamped ErrorKind.transient (Studio recovery + daemon re-queue)."""
    from fanops.models import ErrorKind

    kind = getattr(post, "error_kind", None)
    return kind is ErrorKind.transient


def lineage_maps(led: Ledger) -> tuple[dict, dict, dict]:
    """One-pass moment/clip/post bucket maps for O(1) lineage lookups (Review/Library pattern)."""
    moms: dict = {}
    for m in led.moments.values():
        moms.setdefault(m.parent_id, []).append(m)
    clips_bm: dict = {}
    for c in led.clips.values():
        clips_bm.setdefault(c.parent_id, []).append(c)
    posts_bc: dict = {}
    for p in led.posts.values():
        posts_bc.setdefault(p.parent_id, []).append(p)
    return moms, clips_bm, posts_bc


def account_color_hue(handle: str) -> int:
    """U7: deterministic HSL hue 0–359 from account handle (SHA1). Pure."""
    import hashlib

    h = hashlib.sha1((handle or "").encode(), usedforsecurity=False).hexdigest()
    return int(h[:8], 16) % 360


def hook_for_post(led: Ledger, post: Post) -> str:
    """The hook of the moment a post was cut from, or "" when there is none."""
    clip = led.clips.get(post.parent_id)
    moment = led.moments.get(clip.parent_id) if clip is not None else None
    return (moment.hook or "").strip() if moment is not None else ""


def clip_source_of(led: Ledger, clip_id: str) -> str | None:
    """Resolve clip -> moment -> source id for Schedule/Posted source= filter."""
    clip = led.clips.get(clip_id)
    if clip is None:
        return None
    mom = led.moments.get(clip.parent_id)
    return mom.parent_id if mom is not None else None


def source_universe_for_clips(led: Ledger, rows) -> list[tuple[str, str]]:
    """Distinct (source_id, basename) pairs from row clip_ids — Schedule/Posted chip universe."""
    seen: dict[str, str] = {}
    for r in rows:
        cid = getattr(r, "clip_id", None)
        sid = clip_source_of(led, cid) if cid else None
        if not sid or sid in seen:
            continue
        src = led.sources.get(sid)
        seen[sid] = Path(src.source_path).name if src and src.source_path else sid
    return sorted(seen.items(), key=lambda kv: kv[1].lower())
