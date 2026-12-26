"""Post a clip again, on the same account or on others (no Flask). Every such post waits for approval."""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import TypedDict

from fanops.accounts import Accounts
from fanops.caption_compose import SendDecision, send_decision
from fanops.config import Config
from fanops.crosspost import REUSABLE_CLIP_STATES
from fanops.errors import CONTROL_FILE_ERRORS, LEDGER_ERRORS
from fanops.ids import child_id, short_hash, surface_key
from fanops.ig_hashtag_scrape import ScrapeUnavailable
from fanops.ig_safari_shell import InstagramStop
from fanops.ig_web_scrape import IgWebSession, media_pk_from_url, open_web_session
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import LIVE_POST_STATES, UNSHIPPED_POST_STATES, Platform, Post, PostState
from fanops.shapes import Object
from fanops.studio.actions_approve import over_cap
from fanops.studio.actions_common import ActionResult
from fanops.tag_line import load_reads, tag_line
from fanops.timeutil import iso_z
from fanops.track import standings


def _waiting_surfaces(led: Ledger, account: str) -> set[tuple[str, Platform]]:
    """The clips that already have a post of `account` waiting, with its platform. The bulk re-post leaves those out."""
    return {
        (p.parent_id, p.platform)
        for p in led.posts.values()
        if p.account == account and p.state in UNSHIPPED_POST_STATES
    }


def _out_of_use(led: Ledger, clip_id: str) -> str:
    """Why nothing more may be posted from a clip (`Ledger.is_suppressed`)."""
    clip = led.clips.get(clip_id)
    moment = led.moments.get(clip.parent_id) if clip else None
    if moment and led.is_retired_source(moment.parent_id):
        return "You retired this video, so its clips can't be posted again."
    return "This clip is no longer in use, so it can't be posted again."


def repost_post(cfg: Config, post_id: str, *, skip_if_waiting: bool = False) -> ActionResult:
    """'Post again': a new post of the same clip on the same account, waiting for approval without a time. The old one
    stays as it is. The number of posts that the clip has there is part of the new id, so it is never one that
    exists.

    With `skip_if_waiting` a clip that already has a post waiting there gets no second one (`already_waiting`). That
    is asked in the transaction that makes the post, so a click in between counts too."""
    try:
        with Ledger.transaction(cfg) as led:
            src = led.posts.get(post_id)
            if src is None:
                return ActionResult(ok=False, error=f"no such post: {post_id}")
            if led.is_suppressed(src):
                reason = _out_of_use(led, src.parent_id)
                get_logger(cfg)("repost", post_id, "refused", reason=reason)
                return ActionResult(ok=False, error=reason)
            if skip_if_waiting and (src.parent_id, src.platform) in _waiting_surfaces(led, src.account):
                return ActionResult(
                    ok=True,
                    detail={
                        "post_id": None,
                        "source_id": post_id,
                        "already_waiting": True,
                        "batch_id": src.batch_id,
                        "account": src.account,
                    },
                )
            skey = surface_key(src.account, src.platform.value)
            epoch = sum(
                1
                for p in led.posts.values()
                if p.parent_id == src.parent_id and p.account == src.account and p.platform is src.platform
            )
            new_id = child_id("post", src.parent_id, f"{skey}#r{epoch}")
            # Instagram's kind of post, by its name at Zernio. TikTok has none.
            led.add_post(
                Post(
                    id=new_id,
                    parent_id=src.parent_id,
                    state=PostState.awaiting_approval,
                    account=src.account,
                    account_id=src.account_id,
                    platform=src.platform,
                    caption=src.caption,
                    media_urls=list(src.media_urls or []),
                    scheduled_time=None,
                    created_at=iso_z(cfg.host.now()),
                    post_type=("post" if src.platform is Platform.instagram else None),
                    submission_id=f"fanops_{short_hash('idemp', new_id)}",
                    cut_seconds=src.cut_seconds,
                    batch_id=src.batch_id,
                )
            )
    except (*LEDGER_ERRORS, ValueError) as exc:
        get_logger(cfg)("repost", post_id, "repost_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"repost failed: {str(exc)[:160]}")
    return ActionResult(
        ok=True,
        ids=(new_id,),
        detail={"post_id": new_id, "source_id": post_id, "batch_id": src.batch_id, "account": src.account},
    )


def repost_live_posts(
    cfg: Config, account: str, *, platform: str | None = None, limit: int | None = None, dry_run: bool = False
) -> ActionResult:
    """`fanops repost`: 'Post again' for the live posts of one account, the best first (`track.standings`), one for each
    clip and platform. This is how a clip that is out gets its three tags on a platform where a caption cannot be
    edited. `limit` is how many are made at most, and `dry_run` only lists them."""
    if limit is not None and limit < 1:
        return ActionResult(ok=False, error="limit must be at least 1")
    if platform is not None and platform not in {p.value for p in Platform}:
        return ActionResult(ok=False, error=f"unknown platform: {platform}")
    led = Ledger.load(cfg)
    live = [
        p
        for p in led.posts.values()
        if p.account == account and p.state in LIVE_POST_STATES and (platform is None or p.platform.value == platform)
    ]
    if not live:
        return ActionResult(ok=False, error=f"no live posts for {account}" + (f" on {platform}" if platform else ""))
    standing = standings(led)
    live.sort(key=lambda p: (-standing.get(p.id, -1), p.id))
    waiting = _waiting_surfaces(led, account)
    picked: list[Post] = []
    seen: set[tuple[str, Platform]] = set()
    for p in live:
        surface = (p.parent_id, p.platform)
        if surface in waiting or surface in seen:
            continue
        seen.add(surface)
        picked.append(p)
        if limit and len(picked) >= limit:
            break
    detail: Object = {
        "account": account,
        "platform": platform,
        "live": len(live),
        "dry_run": dry_run,
        "already_waiting": len({(p.parent_id, p.platform) for p in live} & waiting),
    }
    if dry_run:
        return ActionResult(ok=True, detail={**detail, "would_repost": [p.id for p in picked]})
    minted: list[str] = []
    failed: list[dict[str, str | None]] = []
    for p in picked:
        r = repost_post(cfg, p.id, skip_if_waiting=True)
        if not r.ok:
            failed.append({"source_id": p.id, "error": r.error})
        elif not r.detail.get("already_waiting"):
            minted.append(r.detail["post_id"])
    detail |= {"minted": minted, "failed": failed}
    if failed and not minted:
        return ActionResult(ok=False, error=f"every re-post failed ({len(failed)})", detail=detail)
    return ActionResult(ok=True, detail=detail)


def retag_live_posts(
    cfg: Config,
    account: str,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    open_session: Callable[[Config, str], IgWebSession] = open_web_session,
) -> ActionResult:
    """`fanops retag-live`: give the live posts of an Instagram account their three tags where they stand. Each gets the
    text that it would ship with now (`send_decision`). One without three tags is left alone. The caption is edited
    in the account's own session in the browser, because the API cannot edit one. `sent_content` remembers the text,
    so that the next run leaves the post out.

    On other platforms only `dry_run` works, and a re-post carries the tags there (`repost_live_posts`). The first
    refusal of the session ends the run, and the next one goes on from there."""
    if limit is not None and limit < 1:
        return ActionResult(ok=False, error="limit must be at least 1")
    led = Ledger.load(cfg)
    live = sorted(
        (p for p in led.posts.values() if p.account == account and p.state in LIVE_POST_STATES),
        key=lambda p: p.id,
    )
    if not live:
        return ActionResult(ok=False, error=f"no live posts for {account}")
    reads, now = load_reads(cfg), cfg.host.now()
    held: Counter[str] = Counter()
    todo: list[tuple[Post, SendDecision]] = []
    done = 0
    for p in live:
        line = tag_line(cfg, led, p, reads=reads, now=now)
        if line.reason is not None:
            held[line.reason] += 1
            continue
        d = send_decision(cfg, led, p, reads=reads, now=now)
        if p.sent_content == d.text:
            done += 1
        else:
            todo.append((p, d))
    platforms = sorted({p.platform.value for p in live})
    detail: Object = {
        "account": account,
        "platforms": platforms,
        "live": len(live),
        "dry_run": dry_run,
        "held": held,
        "already_retagged": done,
        "to_retag": len(todo),
    }
    todo = todo[:limit] if limit else todo
    if dry_run:
        return ActionResult(
            ok=True, detail={**detail, "would_retag": [{"post_id": p.id, "tags": d.tags} for p, d in todo]}
        )
    if platforms != [Platform.instagram.value]:
        return ActionResult(
            ok=False,
            detail=detail,
            error=(
                f"no in-place caption edit on {', '.join(platforms)}: their re-posts carry the tags (--dry-run shows them)"
            ),
        )
    try:
        session = open_session(cfg, account)
    except ScrapeUnavailable as exc:
        return ActionResult(ok=False, detail=detail, error=f"no Instagram session for {account}: {exc}")
    log = get_logger(cfg)
    edited: list[str] = []
    unaddressable: list[str] = []
    stopped: dict[str, str] | None = None
    for p, d in todo:
        pk = media_pk_from_url(p.public_url)
        if pk is None:
            unaddressable.append(p.id)
            continue
        try:
            session.edit_caption(pk, d.text)
        except (ScrapeUnavailable, InstagramStop, RuntimeError) as exc:
            stopped = {"post_id": p.id, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
            log("retag", p.id, "stopped", level="warning", account=account, err=stopped["error"])
            break
        with Ledger.transaction(cfg) as cur:
            row = cur.posts.get(p.id)
            if row is not None:
                row.sent_content = d.text
        log("retag", p.id, "edited", account=account, tags=" ".join(d.tags))
        edited.append(p.id)
    detail |= {"edited": edited, "unaddressable": unaddressable, "stopped": stopped}
    if stopped is not None and not edited:
        return ActionResult(ok=False, detail=detail, error=f"stopped before any edit: {stopped['error']}")
    return ActionResult(ok=True, detail=detail)


class _Reposted(TypedDict):
    """What became of one account in `repost_to_other_accounts`."""

    surface: str
    status: str
    post_id: str | None
    error: str | None


def repost_to_other_accounts(
    cfg: Config,
    post_id: str,
    *,
    target_accounts: Sequence[str] = (),
    all_others: bool = False,
    now: datetime | None = None,
) -> ActionResult:
    """'Repost anywhere': make a post of this post's clip for each of `target_accounts`, or for all other active
    accounts, on the same platform. It worked when one of them has a post now, new or old."""
    now = now or cfg.host.now()
    src = Ledger.load(cfg).posts.get(post_id)
    if src is None:
        return ActionResult(ok=False, error=f"no such post: {post_id}")
    clip_id = src.parent_id
    platform = src.platform.value
    source_account = src.account
    if all_others:
        targets = [a.handle for a in Accounts.load(cfg).active() if a.handle != source_account]
    else:
        targets = [h for h in dict.fromkeys(target_accounts) if h and h != source_account]
    if not targets:
        return ActionResult(ok=False, error="pick at least one other account to repost to")
    lines: list[_Reposted] = []
    minted: list[str] = []
    review_account = None  # of the first mint, else the first pick: where the link to Review leads
    for handle in targets:
        r = crosspost_to_account(cfg, clip_id, handle, platform, now=now)
        if not r.ok:
            status = "skipped"
        elif r.detail["already_exists"]:
            status = "already_exists"
        else:
            status, review_account = "minted", review_account or handle
            minted.extend(r.ids)
        surface, post = f"{handle}/{platform}", r.detail.get("post_id")
        lines.append({"surface": surface, "status": status, "post_id": post, "error": r.error})
    review_account = review_account or targets[0]
    detail: Object = {
        "outcome": "repost_anywhere",
        "lines": lines,
        "batch_id": src.batch_id,
        "review_account": review_account,
    }
    if all(ln["status"] == "skipped" for ln in lines):
        return ActionResult(
            ok=False,
            error=f"nothing reposted ({len(lines)} skipped) — no matching surface / held / retired",
            detail=detail,
        )
    return ActionResult(ok=True, ids=tuple(minted), detail=detail)


def crosspost_to_account(
    cfg: Config, clip_id: str, target_account: str, platform: str, *, now: datetime | None = None
) -> ActionResult:
    """Make a post of a clip for an account that has none of it, such as one that came later. It takes the clip's
    caption for that channel when there is one, and is empty otherwise. A clip that is held, not ready, too long for
    the platform or without its file is refused."""
    now = now or cfg.host.now()
    try:
        plat = Platform(platform)
    except ValueError:
        return ActionResult(ok=False, error=f"unknown platform: {platform!r}")
    try:
        accts = Accounts.load(cfg)
    except CONTROL_FILE_ERRORS as exc:
        get_logger(cfg)("crosspost", target_account, "accounts_load_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"accounts.json: {str(exc)[:160]}")
    surf = next((s for s in accts.surfaces() if s.account == target_account and s.platform is plat), None)
    if surf is None:
        return ActionResult(
            ok=False, error=f"no active surface {target_account}/{platform} — onboard it in Go Live first"
        )
    skey = surface_key(surf.account, surf.platform.value)
    try:
        with Ledger.transaction(cfg) as led:
            clip = led.clips.get(clip_id)
            if clip is None:
                return ActionResult(ok=False, error=f"no such clip: {clip_id}")
            if led.is_suppressed(clip):
                return ActionResult(ok=False, error=_out_of_use(led, clip_id))
            if clip.held:
                return ActionResult(ok=False, error=f"clip {clip_id} is held — not eligible for cross-post")
            if clip.state not in REUSABLE_CLIP_STATES:
                return ActionResult(ok=False, error=f"clip {clip_id} is not ready to cross-post ({clip.state.value})")
            m = led.moments.get(clip.parent_id)
            source = led.sources.get(m.parent_id) if m is not None else None
            # so that the post stands with the others of its batch
            src_batch = source.batch_id if source is not None else None
            over = over_cap(led, clip, plat)
            if over is not None:
                clip_dur, max_secs = over
                return ActionResult(ok=False, error=f"clip duration {clip_dur:.0f}s exceeds {platform} cap {max_secs}s")
            pid = child_id("post", clip.id, skey)
            if pid in led.posts:
                return ActionResult(
                    ok=True,
                    detail={
                        "post_id": pid,
                        "clip_id": clip_id,
                        "already_exists": True,
                        "surface": f"{surf.account}/{surf.platform.value}",
                    },
                )
            if not (clip.path and os.path.exists(clip.path)):
                return ActionResult(
                    ok=False, error=f"clip {clip_id} render missing on disk — re-run the clip before cross-posting"
                )
            cap = clip.meta_captions.get(f"{surf.account}/{surf.platform.value}")
            caption = cap["caption"] if cap else ""
            # Instagram's kind of post, by its name at Zernio. TikTok has none.
            led.add_post(
                Post(
                    id=pid,
                    parent_id=clip.id,
                    state=PostState.awaiting_approval,
                    account=surf.account,
                    account_id=surf.account_id,
                    platform=surf.platform,
                    caption=caption,
                    scheduled_time=None,
                    created_at=iso_z(now),
                    submission_id=f"fanops_{short_hash('idemp', pid)}",
                    post_type=("post" if surf.platform is Platform.instagram else None),
                    cut_seconds=clip.cut_seconds,
                    batch_id=src_batch,
                )
            )
    except LEDGER_ERRORS as exc:
        get_logger(cfg)("crosspost", clip_id, "crosspost_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"cross-post failed: {str(exc)[:160]}")
    return ActionResult(
        ok=True,
        ids=(pid,),
        detail={
            "post_id": pid,
            "clip_id": clip_id,
            "already_exists": False,
            "surface": f"{surf.account}/{surf.platform.value}",
        },
    )


def crosspost_all_to_account(
    cfg: Config, source_account: str, target_account: str, platform: str, *, now: datetime | None = None
) -> ActionResult:
    """Make a post for `target_account` of every clip that `source_account` has a post of. Says how many are new, were
    there already, or were refused."""
    if source_account == target_account:
        return ActionResult(
            ok=False, error=f"source and target are the same account ({source_account}) — pick a different target"
        )
    led = Ledger.load(cfg)
    clip_ids = sorted({p.parent_id for p in led.posts.values() if p.account == source_account})
    if not clip_ids:
        return ActionResult(ok=False, error=f"no clips posted to {source_account} — nothing to backfill")
    minted: list[str] = []
    existed = skipped = 0
    for cid in clip_ids:
        r = crosspost_to_account(cfg, cid, target_account, platform, now=now)
        if not r.ok:
            skipped += 1
        elif r.detail["already_exists"]:
            existed += 1
        else:
            minted.extend(r.ids)
    if not minted and not existed:
        return ActionResult(
            ok=False,
            error=f"nothing minted ({skipped} skipped) — held/retired or bad surface",
            detail={"minted": 0, "already_exists": 0, "skipped": skipped},
        )
    return ActionResult(
        ok=True,
        ids=tuple(minted),
        detail={
            "minted": len(minted),
            "already_exists": existed,
            "skipped": skipped,
            "target": f"{target_account}/{platform}",
        },
    )
