"""The posts of a captioned clip: one for each active channel that it is meant for. A clip that is held or out of use
gets none. A post is made without a time: it gets one when it is approved (`fanops.schedule`)."""

from __future__ import annotations

from fanops.accounts import Accounts, Surface
from fanops.config import Config
from fanops.ids import child_id, short_hash, surface_key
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
    SurfaceCaption,
)
from fanops.runner import run_each
from fanops.timeutil import iso_z
from fanops.window_math import realized_clip_seconds


def affinity_admits(cfg: Config, moment: Moment | None, account: str) -> bool:
    """May this moment be posted to this account? A moment belongs to the owner stamped on it at the pick
    (`Moment.affinities`); the Studio can add another. Without an owner it goes to every account.
    With casting off the owner does not count. A missing moment goes nowhere."""
    if not cfg.settings.FANOPS_ACCOUNT_CASTING:
        return True
    if moment is None:
        return False
    return not moment.affinities or account in moment.affinities


def owner_caption_surfaces(cfg: Config, m: Moment, accts: Accounts) -> list[tuple[str, Platform]]:
    """The channels that a clip of this moment needs a caption for: exactly those it will be posted to."""
    return [(s.account, s.platform) for s in accts.surfaces() if affinity_admits(cfg, m, s.account)]


# The states in which a clip can be posted: it has a file, and its captions were asked for.
REUSABLE_CLIP_STATES = (
    ClipState.rendered,
    ClipState.captioned,
    ClipState.queued,
)


def _seed_clips(led: Ledger) -> list[Clip]:
    """The captioned clips that may get posts (`Ledger.can_seed`) and whose moment still wants its clip. A new pick makes it
    `picked` again, and until that one is cut the clip shows the old pick."""
    wants = (MomentState.decided, MomentState.clipped)
    captioned = led.clips_in_state(ClipState.captioned)
    return [c for c in captioned if led.can_seed(c) and led.moments[c.parent_id].state in wants]


def _refusal(surf: Surface, only: list[str], seconds: float | None) -> str | None:
    """Why this channel can never have the clip, None when it can. A clip of unknown length is not too long."""
    if only and surf.account not in only:
        return "its batch is for other accounts"
    most = PLATFORM_MAX_SECONDS.get(surf.platform)
    if most is not None and seconds is not None and seconds > most:
        return f"{seconds:.0f} s long, {most} s at most"
    return None


def _mint_surface_post(
    led: Ledger, clip: Clip, surf: Surface, pid: str, cap: SurfaceCaption, batch_id: str | None
) -> None:
    # Instagram's kind of post, by its name at Zernio. TikTok has none.
    led.add_post(
        Post(
            # Nothing goes out before the operator approves it (`Ledger.approve_post`).
            id=pid,
            parent_id=clip.id,
            state=PostState.awaiting_approval,
            account=surf.account,
            account_id=surf.account_id,
            platform=surf.platform,
            caption=cap["caption"],
            created_at=iso_z(led.cfg.host.now()),
            post_type=("post" if surf.platform is Platform.instagram else None),
            # Until the provider gives its own id. The same post always gets the same one.
            submission_id=f"fanops_{short_hash('idemp', pid)}",
            cut_seconds=clip.cut_seconds,
            batch_id=batch_id,
        )
    )


def _crosspost_clip(led: Ledger, cfg: Config, clip: Clip, surfaces: list[Surface]) -> None:
    """One post for every channel the clip is meant for (`affinity_admits`). The clip is `queued` once each of them has its
    post or can never have one (`_refusal`). While one has no sentence the clip stays `captioned`, and the caption stage
    asks for it (`pipeline._stage_refresh_caption_requests`)."""
    log = get_logger(cfg)
    m = led.moments.get(clip.parent_id)
    # A batch with accounts of its own is for those only.
    src = led.sources.get(m.parent_id) if m is not None else None
    src_batch = src.batch_id if src is not None else None
    batch = led.get_batch(src_batch) if src_batch else None
    tgt = batch.target_accounts if batch else []
    seconds = realized_clip_seconds(clip, m)
    channels = [s for s in surfaces if affinity_admits(cfg, m, s.account)]
    posts, waiting = 0, False
    for surf in channels:
        channel = f"{surf.account}/{surf.platform.value}"
        pid = child_id("post", clip.id, surface_key(surf.account, surf.platform.value))
        cap = clip.meta_captions.get(channel)
        # A post that was rejected or failed is not made again here: 'Post again' does that, under a new id
        # (`studio.actions_crosspost.repost_post`).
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
    if tgt:  # the only trace of the channels that were left out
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
