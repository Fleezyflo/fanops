"""Studio crosspost and repost mutations (no Flask)."""

from __future__ import annotations

import os
from datetime import datetime

from fanops.config import Config
from fanops.errors import CONTROL_FILE_ERRORS, LEDGER_ERRORS, RENDER_ERRORS
from fanops.ids import _hash, child_id, surface_key
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import LIFT_SCORE, Platform, Post, PostState
from fanops.studio.actions_common import ActionResult, _now
from fanops.timeutil import iso_z


def _warm_target_aspect(cfg: Config, moment_id: str, aspect) -> None:
    # #4 lock-free pre-render (mirror pipeline._prewarm): _clip_for_aspect on a THROWAWAY Ledger.load snapshot
    # reuses an existing render OR runs render_moment, which writes cid.mp4 + its fingerprint sidecar with NO
    # flock held. The in-transaction _clip_for_aspect below then hits the fingerprint-skip and mints
    # microseconds-fast instead of running ffmpeg (600s-bound) UNDER the lock — N bulk clips no longer
    # serialize N renders behind the write lock. An error here is logged, and the in-lock path renders
    # as before; the snapshot state is discarded — only the on-disk mp4+fp persist, and the
    # transaction re-resolves authoritatively.
    from fanops.crosspost import _clip_for_aspect

    try:
        _clip_for_aspect(Ledger.load(cfg), cfg, moment_id, aspect)
    except (*LEDGER_ERRORS, *RENDER_ERRORS) as exc:
        err = f"{type(exc).__name__}: {exc}"
        get_logger(cfg)("crosspost", moment_id, "prerender_failed", level="warning", err=err[:160])


def _waiting_surfaces(led: Ledger, account: str) -> set:
    """(clip id, platform) of every post of `account` still waiting to send. The bulk re-post skips these, so
    a re-run never mints a second copy of a clip that is already waiting."""
    return {
        (p.parent_id, p.platform)
        for p in led.posts.values()
        if p.account == account and p.state in Ledger._UNSHIPPED_POST_STATES
    }


def repost_post(cfg: Config, post_id: str, *, skip_if_waiting: bool = False) -> ActionResult:
    """'Post again' (post-approval-lifecycle): spawn a NEW awaiting_approval post from the SAME clip+surface
    as a shipped post, re-entering the approval gate. The source post stays immutable history. Honors
    fan-accounts-repost-freely — reposting is allowed; this is NOT a supersede. The new id is content-
    addressed with a repost epoch (count of existing posts for this clip+surface) so it never collides with
    the original or a prior repost, and `add_post`'s setdefault therefore does not silently drop it. The
    operator schedules it on approval (scheduled_time=None). One transaction, never a 500.
    `skip_if_waiting` (the bulk re-post only): when this clip already has a post waiting on this account and
    platform, mint nothing and report `already_waiting`. It is checked inside the mint's own transaction, so a
    "Post again" click landing between the bulk pick and this mint is not doubled."""
    try:
        with Ledger.transaction(cfg) as led:
            src = led.posts.get(post_id)
            if src is None:
                return ActionResult(ok=False, error=f"no such post: {post_id}")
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
                for p in led.posts.values()  # originals + prior reposts for this surface
                if p.parent_id == src.parent_id and p.account == src.account and p.platform is src.platform
            )
            new_id = child_id("post", src.parent_id, f"{skey}#r{epoch}")
            # DECLARE post_type ("post" for IG); never copy src — a legacy row may carry Meta vocab.
            # TikTok: None — Zernio OpenAPI createPost has no post-type enum.
            led.add_post(
                Post(
                    id=new_id,
                    parent_id=src.parent_id,
                    state=PostState.awaiting_approval,
                    account=src.account,
                    account_id=src.account_id,
                    platform=src.platform,
                    caption=src.caption,
                    hashtags=list(src.hashtags or []),
                    aspect=src.aspect,
                    media_urls=list(src.media_urls or []),
                    scheduled_time=None,
                    created_at=iso_z(_now(None)),  # content-lifecycle: fresh birth day (aware)
                    post_type=("post" if src.platform is Platform.instagram else None),
                    submission_id=f"fanops_{_hash('idemp', new_id)}",
                    first_frame_kind=src.first_frame_kind,
                    cut_seconds=src.cut_seconds,
                    clip_profile=src.clip_profile,
                    batch_id=src.batch_id,
                    variation_axis=src.variation_axis,
                )
            )
    except (*LEDGER_ERRORS, ValueError) as exc:
        get_logger(cfg)("repost", post_id, "repost_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"repost failed: {str(exc)[:160]}")
    return ActionResult(
        ok=True, detail={"post_id": new_id, "source_id": post_id, "batch_id": src.batch_id, "account": src.account}
    )


def _lift(post: Post) -> float | None:
    v = (post.metrics or {}).get(LIFT_SCORE)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def repost_live_posts(
    cfg: Config, account: str, *, platform: str | None = None, limit: int | None = None, dry_run: bool = False
) -> ActionResult:
    """`fanops repost`: 'Post again' for one account's live posts in bulk, best lift first (unscored last).
    A live post can't be retagged where it stands: TikTok has no caption edit, and the Instagram API can't
    edit a published caption. Re-posting is how a shipped clip gets the right tags, because the send path
    strips every stored hashtag and appends tag_line's 3, or holds the post. A thin composer over repost_post,
    with no new Post() mint site: each re-post is born awaiting_approval and unscheduled, so nothing ships until
    the operator approves it. One re-post per clip and platform. A clip already waiting on this account is
    skipped, so a re-run mints nothing twice. `limit` caps how many are minted; `dry_run` mints nothing and
    lists the live posts it would re-post, in order."""
    if limit is not None and limit < 1:
        return ActionResult(ok=False, error="limit must be at least 1")
    if platform is not None and platform not in {p.value for p in Platform}:
        return ActionResult(ok=False, error=f"unknown platform: {platform}")
    led = Ledger.load(cfg)  # read-only pick; each mint is repost_post's own transaction
    live = [
        p
        for p in led.posts.values()
        if p.account == account
        and p.state in Ledger._LIVE_POST_STATES
        and (platform is None or p.platform.value == platform)
    ]
    if not live:
        return ActionResult(ok=False, error=f"no live posts for {account}" + (f" on {platform}" if platform else ""))
    live.sort(key=lambda p: (_lift(p) is None, -(_lift(p) or 0.0), p.id))
    waiting = _waiting_surfaces(led, account)
    picked, seen = [], set()
    for p in live:
        surface = (p.parent_id, p.platform)
        if surface in waiting or surface in seen:
            continue
        seen.add(surface)
        picked.append(p)
        if limit and len(picked) >= limit:
            break
    detail = {
        "account": account,
        "platform": platform,
        "live": len(live),
        "dry_run": dry_run,
        "already_waiting": len({(p.parent_id, p.platform) for p in live} & waiting),
    }
    if dry_run:
        return ActionResult(ok=True, detail={**detail, "would_repost": [p.id for p in picked]})
    minted, failed = [], []
    for p in picked:
        r = repost_post(cfg, p.id, skip_if_waiting=True)
        if not r.ok:
            failed.append({"source_id": p.id, "error": r.error})
        elif not r.detail.get("already_waiting"):
            minted.append(r.detail["post_id"])
    detail = {**detail, "minted": minted, "failed": failed}
    if failed and not minted:
        return ActionResult(ok=False, error=f"every re-post failed ({len(failed)})", detail=detail)
    return ActionResult(ok=True, detail=detail)


def retag_live_posts(
    cfg: Config, account: str, *, limit: int | None = None, dry_run: bool = False, open_session=None
) -> ActionResult:
    """`fanops retag-live`: the right 3 tags on an account's live posts, where they stand. Each post's text is
    `send_decision`'s (its sentence, every stored hashtag stripped, tag_line's 3 appended), or the post is held
    with tag_line's reason; its clip's hook can't hold it, because the video is already out and only the caption
    changes. On Instagram the caption is edited through the account's own logged-in web session, since
    the Instagram API can't edit a published caption; the new text is stamped as the post's `sent_content`, so a
    re-run skips it. Other platforms decide only (`dry_run`): TikTok has no caption edit for a post older than 7
    days, and their re-posts (`fanops repost`) carry the tags. The first session error (login, checkpoint,
    feedback, throttle, day budget) stops the run; nothing after it is sent and a re-run continues. `limit`
    caps the posts retagged."""
    from fanops.caption_compose import send_decision
    from fanops.ig_hashtag_scrape import ScrapeUnavailable
    from fanops.ig_safari_shell import ChallengeRequired, LoginRequired, WebThrottled
    from fanops.ig_web_scrape import media_pk_from_url, open_web_session
    from fanops.tag_line import load_reads, tag_line

    if limit is not None and limit < 1:
        return ActionResult(ok=False, error="limit must be at least 1")
    led = Ledger.load(cfg)
    live = sorted(
        (p for p in led.posts.values() if p.account == account and p.state in Ledger._LIVE_POST_STATES),
        key=lambda p: p.id,
    )
    if not live:
        return ActionResult(ok=False, error=f"no live posts for {account}")
    reads, now = load_reads(cfg), _now(None)
    held, todo, done = {}, [], 0
    for p in live:
        line = tag_line(cfg, led, p, reads=reads, now=now)
        if line.reason is not None:
            held[line.reason] = held.get(line.reason, 0) + 1
            continue
        d = send_decision(cfg, led, p, reads=reads, now=now)
        if p.sent_content == d.text:
            done += 1
        else:
            todo.append((p, d))
    platforms = sorted({p.platform.value for p in live})
    detail = {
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
        session = (open_session or open_web_session)(cfg, account)
    except ScrapeUnavailable as exc:
        return ActionResult(ok=False, detail=detail, error=f"no Instagram session for {account}: {exc}")
    log = get_logger(cfg)
    edited, unaddressable, stopped = [], [], None
    for p, d in todo:
        pk = media_pk_from_url(p.public_url)
        if pk is None:
            unaddressable.append(p.id)
            continue
        try:
            session.edit_caption(pk, d.text)
        except (ScrapeUnavailable, LoginRequired, ChallengeRequired, WebThrottled, RuntimeError, OSError) as exc:
            stopped = {"post_id": p.id, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
            log("retag", p.id, "stopped", level="warning", account=account, err=stopped["error"])
            break
        with Ledger.transaction(cfg) as cur:
            row = cur.posts.get(p.id)
            if row is not None:
                row.sent_content = d.text
        log("retag", p.id, "edited", account=account, tags=" ".join(d.tags))
        edited.append(p.id)
    detail = {**detail, "edited": edited, "unaddressable": unaddressable, "stopped": stopped}
    if stopped is not None and not edited:
        return ActionResult(ok=False, detail=detail, error=f"stopped before any edit: {stopped['error']}")
    return ActionResult(ok=True, detail=detail)


def repost_to_other_accounts(
    cfg: Config,
    post_id: str,
    *,
    target_accounts: list | None = None,
    all_others: bool = False,
    now: datetime | None = None,
) -> ActionResult:
    """U8 'Repost anywhere': re-post an already-shipped clip onto ONE or ALL OTHER accounts. A THIN composer
    over crosspost_to_account (NOT a fourth Post() mint site): resolve the source post's clip + platform +
    account, then fan out one crosspost_to_account per target on the SAME platform as the shipped row. Each
    minted post is born awaiting_approval (approval gate intact, scheduled_time=None — no auto-schedule).
    Targets: all_others=True -> every OTHER active handle; else the picked (deduped) target_accounts minus the
    source account. Per-target honesty mirrors crosspost_all_to_account: ok=True when ANY target minted OR
    already_exists, ok=False only when EVERY target skipped. Same-account reuse is NOT this path — that's
    repost_post (epoch id, fan-accounts-repost-freely); crosspost_to_account on the same (clip,surface) would
    just report already_exists. Never a 500 (crosspost_to_account fail-opens per target)."""
    from fanops.accounts import Accounts

    now = _now(now)
    src = Ledger.load(cfg).posts.get(post_id)  # read-only resolve (the mint verb owns the transaction)
    if src is None:
        return ActionResult(ok=False, error=f"no such post: {post_id}")
    clip_id = src.parent_id
    platform = src.platform.value
    source_account = src.account
    if all_others:
        # Accounts.load unguarded — mirrors the sibling crosspost_all_to_account (Ledger.load) and the
        # _posted_panel that renders this result (Accounts.load(cfg).active()); a broken accounts.json 500s
        # the whole Posted tab regardless, so a redundant local catch here would only add a silent swallow.
        targets = [a.handle for a in Accounts.load(cfg).active() if a.handle != source_account]
    else:
        seen: dict = {}  # dedup preserving order; drop the source account
        for h in target_accounts or []:
            if h and h != source_account and h not in seen:
                seen[h] = True
        targets = list(seen)
    if not targets:
        return ActionResult(ok=False, error="pick at least one other account to repost to")
    lines: list = []
    for handle in targets:
        r = crosspost_to_account(cfg, clip_id, handle, platform, now=now)
        surface = (r.detail or {}).get("surface") if r.ok else f"{handle}/{platform}"
        if not r.ok:
            lines.append({"surface": surface, "status": "skipped", "post_id": None, "error": r.error})
        elif r.detail and r.detail.get("already_exists"):
            lines.append(
                {"surface": surface, "status": "already_exists", "post_id": r.detail.get("post_id"), "error": None}
            )
        else:
            lines.append(
                {"surface": surface, "status": "minted", "post_id": (r.detail or {}).get("post_id"), "error": None}
            )
    minted = [ln for ln in lines if ln["status"] == "minted"]
    existed = [ln for ln in lines if ln["status"] == "already_exists"]
    review_account = (
        minted[0]["surface"].split("/")[0] if minted else targets[0]
    )  # first mint (else first pick) for the Review link
    detail = {"outcome": "repost_anywhere", "lines": lines, "batch_id": src.batch_id, "review_account": review_account}
    if not minted and not existed:  # every target skipped -> honest failure (mirror crosspost_all_to_account)
        return ActionResult(
            ok=False,
            error=f"nothing reposted ({len(lines)} skipped) — no matching surface / held / retired",
            detail=detail,
        )
    return ActionResult(ok=True, detail=detail)


def crosspost_to_account(
    cfg: Config, clip_id: str, target_account: str, platform: str, *, now: datetime | None = None
) -> ActionResult:
    """Cross-account reuse (content-lifecycle Phase 4): mint a fresh awaiting_approval post of an EXISTING clip
    on a NEW (target_account, platform) surface — how a later-onboarded account gets posts for clips that
    already left ClipState.captioned. Honors fan-accounts-repost-freely: NO supersede/dedup beyond the per-
    (clip,surface) content-addressed setdefault; NO one-version-per-moment guard. Does NOT reset clip state and
    does NOT re-run moments. Aspect-correct (renders/reuses the target aspect via _clip_for_aspect) and
    duration-capped (PLATFORM_MAX_SECONDS, mirroring crosspost_clips). Caption: the clip's per-surface caption
    if present, else an EMPTY caption + empty hashtags (the operator edits in Review before approving — a
    deliberate softening of the seed-tag fallback, which lives upstream in the caption pipeline, not at mint).
    created_at is wall-clock birth (NOT part of the pid). Enters the standard approval gate, scheduled_time=None.
    One transaction, never a 500."""
    from fanops.accounts import Accounts
    from fanops.crosspost import _clip_for_aspect
    from fanops.models import PLATFORM_ASPECT, Fmt

    now = _now(now)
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
    aspect = PLATFORM_ASPECT.get(plat, Fmt.r9x16)
    pre = Ledger.load(cfg).clips.get(clip_id)  # #4: lock-free read of the moment id...
    if pre is not None:
        _warm_target_aspect(cfg, pre.parent_id, aspect)  # ...so the target aspect renders OUTSIDE the flock
    try:
        with Ledger.transaction(cfg) as led:
            clip = led.clips.get(clip_id)
            if clip is None:
                return ActionResult(ok=False, error=f"no such clip: {clip_id}")
            if not led.can_seed(clip):  # the OWNER folds held + retired lineage, and fails CLOSED on a missing moment
                return ActionResult(ok=False, error=f"clip {clip_id} is held/retired — not eligible for cross-post")
            m = led.moments.get(clip.parent_id)
            source = led.sources.get(m.parent_id) if m is not None else None
            src_batch = source.batch_id if source is not None else None  # AUDIT M2: inherit the clip's ingest-batch
            # lineage (like repost_post) so the reuse post groups + approves with its batched siblings — a None-batch
            # post showed in the ?batch= drill-in (card derives bid from a sibling) but approve_account silently skipped it.
            from fanops.studio.actions_approve import _clip_over_cap

            over = _clip_over_cap(cfg, led, clip, plat)
            if over is not None:
                clip_dur, max_secs = over
                return ActionResult(ok=False, error=f"clip duration {clip_dur:.0f}s exceeds {platform} cap {max_secs}s")
            target_clip = _clip_for_aspect(
                led, cfg, clip.parent_id, aspect
            )  # the RIGHT-aspect render (H7); warm -> fingerprint-skip
            pid = child_id("post", target_clip.id, skey)
            if pid in led.posts:  # honest report (H9)
                return ActionResult(
                    ok=True,
                    detail={
                        "post_id": pid,
                        "clip_id": clip_id,
                        "already_exists": True,
                        "surface": f"{surf.account}/{surf.platform.value}",
                    },
                )
            if not (target_clip.path and os.path.exists(target_clip.path)):  # #10: a gc-swept render -> refuse at mint,
                return ActionResult(
                    ok=False, error=f"clip {clip_id} render missing on disk — re-run the clip before cross-posting"
                )  # not silently at publish
            cap = clip.meta_captions.get(f"{surf.account}/{surf.platform.value}")
            caption = cap["caption"] if isinstance(cap, dict) and cap.get("caption") else ""
            hashtags = list(cap.get("hashtags", [])) if isinstance(cap, dict) else []
            # DECLARE post_type ("post" for IG); never copy a source post's field.
            # TikTok: None — Zernio OpenAPI createPost has no post-type enum.
            led.add_post(
                Post(
                    id=pid,
                    parent_id=target_clip.id,
                    state=PostState.awaiting_approval,
                    account=surf.account,
                    account_id=surf.account_id,
                    platform=surf.platform,
                    caption=caption,
                    hashtags=hashtags,
                    aspect=aspect,
                    scheduled_time=None,
                    created_at=iso_z(now),
                    submission_id=f"fanops_{_hash('idemp', pid)}",
                    post_type=("post" if surf.platform is Platform.instagram else None),
                    clip_profile=cfg.clip_profile,
                    batch_id=src_batch,
                )
            )
    except (*LEDGER_ERRORS, *RENDER_ERRORS) as exc:
        get_logger(cfg)("crosspost", clip_id, "crosspost_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"cross-post failed: {str(exc)[:160]}")
    return ActionResult(
        ok=True,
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
    """Bulk cross-account backfill (content-lifecycle Phase 4): mint an awaiting_approval post on
    (target_account, platform) for EVERY clip already posted to source_account. Each enters the approval gate.
    Honors repost-freely (per-(clip,surface) setdefault is the only dedup, so a re-run is a clean no-op).
    clip_ids is a SET — a multi-platform source_account yields one source post per platform per clip, the set
    collapses them to ONE crosspost_to_account call per clip (correct: fan out once per clip). Reports
    minted / already_exists / skipped honestly. LATENCY (ECC review): a FIRST fan-out to an aspect that has
    no existing render makes each clip pay an ffmpeg render (600s-bound) under its own short lock — N clips
    serialize N renders. Not a deadlock (per-clip lock, released between clips) and mirrors crosspost_clips;
    the common same-aspect reuse returns instantly. Operator-gated, single-operator Studio."""
    if source_account == target_account:  # bulk backfill is CROSS-account; same->same is a no-op
        return ActionResult(
            ok=False, error=f"source and target are the same account ({source_account}) — pick a different target"
        )
    led = Ledger.load(cfg)
    clip_ids = sorted({p.parent_id for p in led.posts.values() if p.account == source_account})
    if not clip_ids:
        return ActionResult(ok=False, error=f"no clips posted to {source_account} — nothing to backfill")
    minted, existed, skipped = [], [], []
    for cid in clip_ids:
        r = crosspost_to_account(cfg, cid, target_account, platform, now=now)
        if not r.ok:
            skipped.append(cid)
        elif r.detail and r.detail.get("already_exists"):
            existed.append(cid)
        else:
            minted.append(cid)
    if not minted and not existed:
        return ActionResult(
            ok=False,
            error=f"nothing minted ({len(skipped)} skipped) — held/retired or bad surface",
            detail={"minted": 0, "already_exists": 0, "skipped": len(skipped)},
        )
    return ActionResult(
        ok=True,
        detail={
            "minted": len(minted),
            "already_exists": len(existed),
            "skipped": len(skipped),
            "target": f"{target_account}/{platform}",
        },
    )
