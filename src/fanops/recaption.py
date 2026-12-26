# src/fanops/recaption.py
"""Backlog re-caption THROUGH the original caption pipeline (operator order 2026-07-25).

`fanops posts recaption` drives the EXISTING stages over every awaiting_approval / non-imminent
queued post — it implements NO caption logic of its own: caption.request_captions (fresh payload =
current persona by construction) -> responder.answer_pending(kinds=captions)
-> caption.ingest_captions (brand-risk) -> a short transaction syncing each post's caption from its
clip's meta_captions.

Apply is batched: open all caption gates, answer captions ONLY in a parallel pool (never drain
moments/hooks), then ingest+sync serially in schedule order. Clip states cycle captions_requested ->
captioned (the pipeline's own vocabulary) and are then
RESTORED to their prior state: crosspost dedups per (clip, surface) by content-addressed post id
(crosspost.py `existing = led.posts.get(pid)`), but it RE-MINTS rejected/failed surfaces of any
`captioned` clip — restoring the prior state keeps "published/rejected/failed untouched" true even
if the daemon runs mid-backlog. A clip HELD by ingest (brand-risk / language) stays held with its
posts untouched — a hold is the pipeline speaking, not a verb failure.

Resumable: 00_control/.recaption_progress.json journals done clips + each in-flight clip's prior
state; a re-run skips done clips and finishes in-flight ones. Ledger.snapshot(cfg) runs once before
the first write. The approval lifecycle is untouched: post STATES never change here."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from pathlib import Path
from typing import NotRequired, TypedDict

from fanops.accounts import Accounts
from fanops.caption import ingest_captions, request_captions
from fanops.config import Config
from fanops.controlio import read_json, write_json_atomic
from fanops.crosspost import owner_caption_surfaces
from fanops.errors import ControlFileError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Clip, ClipState, PostState
from fanops.responder import LlmResponder
from fanops.schedule import imminent
from fanops.timeutil import iso_z

_TARGET_STATES = (PostState.awaiting_approval, PostState.queued)


def journal_path(cfg: Config) -> Path:
    return cfg.control / ".recaption_progress.json"


class _Journal(TypedDict):
    """How far the last run got: the clips that are done, the state that each clip in work had before, and a note on those
    that could not be done."""

    done: list[str]
    prior: dict[str, str]
    notes: dict[str, str]
    ts: NotRequired[str]


class Row(TypedDict):
    clip: str
    state: str
    posts: int
    earliest: str


class Recaptioned(TypedDict):
    """What a run did, or would do: how many clips and posts, one row for each clip."""

    clips: int
    posts: int
    done: int
    synced: int
    skipped_imminent: int
    held: int
    pending: int
    rows: list[Row]
    snapshot: NotRequired[str]


def _load_journal(cfg: Config) -> _Journal:
    p = journal_path(cfg)
    try:
        return read_json(p, _Journal) if p.exists() else {"done": [], "prior": {}, "notes": {}}
    except ControlFileError as e:  # torn journal: start fresh, loudly (never crash the run)
        get_logger(cfg)("recaption", "-", "journal_unreadable", err=str(e)[:120])
        return {"done": [], "prior": {}, "notes": {}}


def _save_journal(cfg: Config, j: _Journal) -> None:
    write_json_atomic(journal_path(cfg), {**j, "ts": iso_z(cfg.host.now())})


def _targets(
    led: Ledger, account: str | None = None, states: Collection[PostState] | None = None
) -> list[tuple[str, list[str]]]:
    """[(clip_id, [post_id, ...])] in schedule order (earliest post first); posts within
    a clip likewise schedule-ordered. Targets = awaiting_approval + queued only, unless `states`
    narrows that set. `account` is an exact handle filter applied BEFORE grouping; None keeps every handle."""
    wanted = _TARGET_STATES if states is None else states
    groups: dict[str, list[str]] = {}  # in the order of their earliest post
    for p in sorted(led.posts.values(), key=lambda p: p.scheduled_time or p.created_at or "~"):
        if p.state in wanted and (account is None or p.account == account) and p.parent_id in led.clips:
            groups.setdefault(p.parent_id, []).append(p.id)
    return list(groups.items())


def _sync_posts(led: Ledger, cfg: Config, clip: Clip, post_ids: list[str], now: datetime) -> tuple[int, int]:
    """Write each target post's caption from its clip's fresh meta_captions.
    Same key contract as crosspost (`account/platform`, legacy `@`-prefixed fallback). Queued posts
    inside the imminent window are SKIPPED (shipping — same fail-safe as the Studio edit guard).
    Returns (synced, skipped_imminent). Post states are never touched."""
    synced = skipped = 0
    for pid in post_ids:
        p = led.posts.get(pid)
        if p is None or p.state not in _TARGET_STATES:
            continue  # state moved (published/rejected) since enumeration -> untouched
        if p.state is PostState.queued and imminent(p.scheduled_time, now):
            skipped += 1
            get_logger(cfg)("recaption", clip.id, "skipped_imminent", post=pid, at=p.scheduled_time)
            continue
        entry = clip.meta_captions.get(f"{p.account}/{p.platform.value}") or clip.meta_captions.get(
            f"@{p.account}/{p.platform.value}"
        )
        if not entry:
            get_logger(cfg)(
                "recaption", clip.id, "no_caption_for_surface", post=pid, surface=f"{p.account}/{p.platform.value}"
            )
            continue
        p.caption = entry["caption"]
        p.edited_at = iso_z(now)
        synced += 1
    return synced, skipped


def _plan(led: Ledger, listed: list[tuple[str, list[str]]]) -> Recaptioned:
    """What a run would do, before it has done any of it."""
    rows: list[Row] = []
    for cid, pids in listed:
        clip = led.clips.get(cid)
        earliest = min((led.posts[i].scheduled_time or led.posts[i].created_at or "") for i in pids)
        state = clip.state.value if clip else "?"
        rows.append({"clip": cid, "state": state, "posts": len(pids), "earliest": earliest})
    return {
        "clips": len(listed),
        "posts": sum(len(pids) for _, pids in listed),
        "done": 0,
        "synced": 0,
        "skipped_imminent": 0,
        "held": 0,
        "pending": 0,
        "rows": rows,
    }


def _ask(led: Ledger, cfg: Config, clip_id: str, accounts: Accounts, journal: _Journal) -> bool:
    """Open the caption question of one clip. False when there is none to ask; the journal says why. One that an earlier
    run opened stands."""
    clip = led.clips.get(clip_id)
    if clip is None:
        journal["notes"][clip_id] = "missing_clip"
        journal["done"].append(clip_id)
        return False
    if clip.state is ClipState.held:  # not done: once it is let go, a later run takes it up
        journal["notes"][clip_id] = f"skipped_held:{clip.held_reason or ''}"[:160]
        return False
    if clip.state is ClipState.captions_requested:
        return True
    moment = led.moments.get(clip.parent_id)
    want = owner_caption_surfaces(cfg, moment, accounts) if moment is not None else []
    if not want:
        journal["notes"][clip_id] = "no_owner_surfaces"
        journal["done"].append(clip_id)
        return False
    journal["prior"][clip_id] = clip.state.value
    _save_journal(cfg, journal)  # before the state changes, so that a crash cannot lose it
    request_captions(led, cfg, clip_id, want, accounts=accounts)
    return True


def _take_answer(
    led: Ledger, cfg: Config, clip_id: str, post_ids: list[str], now: datetime, journal: _Journal, summary: Recaptioned
) -> None:
    """Take in the answer of one clip, write its posts' captions, and put the clip back into the state it had."""
    log = get_logger(cfg)
    clip = ingest_captions(led, cfg, clip_id).clips.get(clip_id)
    if clip is None:
        journal["notes"][clip_id] = "missing_clip"
        journal["done"].append(clip_id)
        return
    if clip.state is ClipState.captions_requested:  # no answer, or an old one: the next run asks again
        summary["pending"] += 1
        journal["notes"][clip_id] = "response_pending"
        return
    if clip.state is ClipState.held:  # its posts keep the caption they have
        summary["held"] += 1
        journal["notes"][clip_id] = f"held:{clip.held_reason or ''}"[:160]
        journal["done"].append(clip_id)
        journal["prior"].pop(clip_id, None)
        log("recaption", clip_id, "held_by_pipeline", reason=(clip.held_reason or "")[:120])
        return
    synced, skipped = _sync_posts(led, cfg, clip, post_ids, now)
    # Without a note of its state it is `queued`, since it has posts. As `captioned` it would get its rejected ones again.
    led.set_clip_state(clip_id, ClipState(journal["prior"].pop(clip_id, None) or "queued"))
    summary["synced"] += synced
    summary["skipped_imminent"] += skipped
    summary["done"] += 1
    journal["done"].append(clip_id)
    journal["notes"].pop(clip_id, None)
    log("recaption", clip_id, "recaptioned", posts=synced, skipped_imminent=skipped)


def run_recaption(
    cfg: Config,
    *,
    apply: bool = False,
    responder: LlmResponder | None = None,
    now: datetime | None = None,
    limit: int | None = None,
    account: str | None = None,
    states: Collection[PostState] | None = None,
) -> Recaptioned:
    """Drive the original caption pipeline over the backlog. Dry-run (default) is a pure read.

    Apply is THREE phases (not one-clip-at-a-time LLM):
      1) request_captions for every pending clip (ledger only — fast)
      2) ONE answer_pending for the caption questions only
      3) ingest+sync+restore in schedule order (serial per clip)

    `responder` is injectable for tests (default: configured llm responder).
    `account` filters posts by exact handle before grouping. `states` narrows `_TARGET_STATES`
    (None keeps awaiting_approval + queued). `limit` is max clips
    processed after that filter (and after the journal skip on apply). None keeps today's set."""
    if limit is not None and limit <= 0:
        raise ValueError("limit must be a positive integer")
    now = now or cfg.host.now()
    led = Ledger.load(cfg)
    targets = _targets(led, account=account, states=states)
    summary = _plan(led, targets if apply else targets[:limit])
    if not apply:
        return summary
    journal = _load_journal(cfg)
    todo = [(cid, pids) for cid, pids in targets if cid not in journal["done"]][:limit]
    if not todo:
        return summary
    summary["snapshot"] = str(Ledger.snapshot(cfg))  # once, before any write
    accounts = Accounts.load(cfg)
    asked: list[tuple[str, list[str]]] = []
    for cid, pids in todo:
        with Ledger.transaction(cfg) as led:
            if _ask(led, cfg, cid, accounts, journal):
                asked.append((cid, pids))
            _save_journal(cfg, journal)
    if not asked:
        return summary
    (responder or LlmResponder(cfg)).answer_pending(kinds=("captions",))
    for cid, pids in asked:
        with Ledger.transaction(cfg) as led:
            _take_answer(led, cfg, cid, pids, now, journal, summary)
            _save_journal(cfg, journal)
    return summary
