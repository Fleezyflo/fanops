"""Cross-post fan-out: one captioned, non-held, non-retired clip -> one Post per (active
account, platform). The post id derives from surface_key() via SHA1 (FIX F00/F77 — cross-process
stable; v1's hash() duplicated posts every run). The resolved NUMERIC account_id is stored (FIX F06).
Held/retired clips are skipped (FIX F55). A post is made without a time: it gets one when it is approved
(`fanops.schedule`)."""

from __future__ import annotations

from datetime import UTC, datetime

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.ids import _hash, child_id, surface_key
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import (
    PLATFORM_MAX_SECONDS,
    Clip,
    ClipState,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
)
from fanops.runner import run_each
from fanops.timeutil import iso_z
from fanops.window_math import realized_clip_seconds


def affinity_admits(cfg: Config, moment: Moment | None, account: str) -> bool:
    """May this moment be posted to this account? A moment belongs to the owner stamped on it at the pick
    (`Moment.affinities`); the Studio can add another. Without an owner it goes to every account.
    With casting off the owner does not count. A missing moment goes nowhere."""
    if not cfg.account_casting:
        return True
    if moment is None:
        return False
    return not moment.affinities or account in moment.affinities


def owner_caption_surfaces(cfg: Config, m, accts: Accounts) -> list:
    """P10 (MOL-151): the surfaces a clip's captions are REQUESTED for — the moment OWNER × the platforms it
    posts to, gated by the SAME affinity_admits predicate crosspost enforces (so caption-scope can never drift
    from post-minting). A cast moment (affinities=[owner]) authors captions for the owner's surfaces only;
    casting OFF / an uncast moment fans to ALL (byte-identical). Returns the (account, platform) tuples
    request_captions wants. The (clip × account) AccountSelection scoping is DELETED — owner × platform is the
    truth."""
    return [(s.account, s.platform) for s in accts.surfaces() if affinity_admits(cfg, m, s.account)]


# Clip states in which a post can be made of the clip. A denylist (everything-but-retired)
# wrongly took error-state clips (dangling file); an allowlist also future-proofs against
# new ClipStates.
_REUSABLE_CLIP_STATES = (
    ClipState.rendered,
    ClipState.captioned,
    ClipState.queued,
    ClipState.published,
    ClipState.analyzed,
)


def _moment_is_live_target(m) -> bool:
    """MOM-1: a captioned clip may seed a post only while its moment is a live render target (`decided`/
    `clipped`). A re-pick resets a moment to `picked` (and `error`/`retired` are dead) — its surviving captioned
    clip must NOT fan on stale casting intent until it re-decides. Caller guarantees `m` is present: `_seed_clips`
    only evaluates this after `Ledger.can_seed`, which fails CLOSED on a missing ancestor — a None here is an
    invariant violation (AttributeError), not a seedable orphan."""
    return m.state in (MomentState.decided, MomentState.clipped)


def _seed_clips(led: Ledger) -> list:
    """The crosspost seed set: captioned clips that pass `Ledger.can_seed` (the OWNER of "may this clip mint
    new work?" — not held, live lineage, fails CLOSED on a missing ancestor), AND whose moment is still a live
    render target (MOM-1: decided/clipped). MOM-1: a re-pick resets a moment to `picked`; its surviving captioned
    clip must not seed a post on stale casting intent."""
    return [
        c
        for c in led.clips_in_state(ClipState.captioned)
        if led.can_seed(c) and _moment_is_live_target(led.moments.get(c.parent_id))
    ]


def _refusal(surf, only: list[str], seconds: float | None) -> str | None:
    """Why this channel can never have the clip, None when it can. A clip of unknown length is not too long."""
    if only and surf.account not in only:
        return "its batch is for other accounts"
    most = PLATFORM_MAX_SECONDS.get(surf.platform)
    if most is not None and seconds is not None and seconds > most:
        return f"{seconds:.0f} s long, {most} s at most"
    return None


def _mint_surface_post(led: Ledger, clip, surf, pid: str, cap: dict, batch_id: str | None) -> None:
    # post_type: the IG service vocab ("post"); TikTok stays None — Zernio OpenAPI v1.0.4
    # POST /v1/posts (createPost) has no post-type enum (TikTokPlatformData.mediaType is video|photo only).
    led.add_post(
        Post(
            # BORN awaiting_approval (post-approval-lifecycle): nothing publishes until the operator
            # approves it in the Review tab. publish_due/publish_now iterate only `queued`, so a fresh
            # post is structurally unpublishable until Ledger.approve_post promotes it.
            id=pid,
            parent_id=clip.id,
            state=PostState.awaiting_approval,
            account=surf.account,
            account_id=surf.account_id,
            platform=surf.platform,
            caption=cap["caption"],
            created_at=iso_z(datetime.now(UTC)),  # wall-clock BIRTH (NOT in the pid)
            post_type=("post" if surf.platform is Platform.instagram else None),
            # AUDIT H1: stamp a stable, content-addressed CLIENT idempotency token at birth so
            # an ambiguous publish is ALWAYS pollable (a real backend id overwrites it on
            # publish). pid is content-addressed -> a re-run computes the identical token.
            submission_id=f"fanops_{_hash('idemp', pid)}",
            cut_seconds=clip.cut_seconds,
            batch_id=batch_id,
            variation_axis=cap.get("axis"),
        )
    )


def _crosspost_clip(led: Ledger, cfg: Config, clip, surfaces: list) -> None:
    """One post for every channel the clip is meant for (`affinity_admits`). The clip is `queued` once each of them has its
    post or can never have one (`_refusal`). While one has no sentence the clip stays `captioned`, and the caption stage
    asks for it (`pipeline._stage_refresh_caption_requests`)."""
    log = get_logger(cfg)
    m = led.moments.get(clip.parent_id)
    # Account-First Studio: resolve the named-batch account target ONCE per clip via the
    # moment->source lineage (m.parent_id == source id). A non-empty target_accounts HARD-bounds
    # which surfaces a post is born for (the casting-OFF enforcement path); empty/missing => no skip.
    src = led.sources.get(m.parent_id) if m is not None else None
    src_batch = src.batch_id if src is not None else None
    batch = led.get_batch(src_batch) if src_batch else None
    tgt = batch.target_accounts if batch else []
    seconds = realized_clip_seconds(clip, m)
    channels = [s for s in surfaces if affinity_admits(cfg, m, s.account)]
    posts, waiting = 0, False
    for surf in channels:
        channel = f"{surf.account}/{surf.platform.value}"
        pid = child_id("post", clip.id, surface_key(surf.account, surf.platform.value))  # stable, content-addressed
        cap = clip.meta_captions.get(channel)
        # Any existing row blocks a new create under this pid, including rejected and failed.
        # Popping those and re-adding stamps a fresh created_at, which is a new Zernio create.
        # Operator remint is studio repost_post (a new id), not this path.
        if pid in led.posts:
            posts += 1
        elif (why := _refusal(surf, tgt, seconds)) is not None:
            log("crosspost", clip.id, "refused", channel=channel, reason=why)
        elif cap is None:
            waiting = True
            log("crosspost", clip.id, "waiting", channel=channel, reason="it has no caption yet")
        else:
            _mint_surface_post(led, clip, surf, pid, cap, src_batch)
            posts += 1
    if tgt:  # T5: one structured exclusion summary per batched clip (the ONLY persistent record — excluded
        # surfaces become no Post). Silent when tgt==[] (unbatched/ALL-sentinel) -> byte-identical fan-out.
        skipped = sum(s.account not in tgt for s in channels)
        log(
            "crosspost", clip.id, "batch_target_summary", skipped=skipped, kept=len(channels) - skipped, batch=src_batch
        )
    if waiting:
        return
    if not posts:
        log("crosspost", clip.id, "no_post_born", source=(src.id if src is not None else None))
    led.set_clip_state(clip.id, ClipState.queued)


def crosspost_clips(led: Ledger, cfg: Config, accounts: Accounts) -> Ledger:
    surfaces = accounts.surfaces()

    def failed(clip: Clip, e: Exception) -> None:
        get_logger(cfg)("crosspost", clip.id, "error", level="error", err=f"{type(e).__name__}: {str(e)[:120]}")

    run_each(_seed_clips(led), lambda clip: _crosspost_clip(led, cfg, clip, surfaces), failed)
    return led
