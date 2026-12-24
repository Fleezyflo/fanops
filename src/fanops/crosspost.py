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
    ClipState,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
)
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


def _mint_surface_post(led: Ledger, cfg: Config, clip, m, surf, *, clip_dur, tgt, src_batch) -> int:
    """Born/skip ONE post for this clip x surface. Returns 1 when the surface is a BATCH-TARGET
    exclusion (the per-clip tally counts only these), else 0 for every other outcome (a born post OR
    any other skip). Owns all the per-surface gates + the add_post — the deepest-nested body of
    crosspost_clips, hoisted out verbatim (each `continue` -> `return 0`, the batch skip -> `return 1`)."""
    if tgt and surf.account not in tgt:
        get_logger(cfg)(
            "crosspost", clip.id, "batch_target_skip", surface=f"{surf.account}/{surf.platform.value}", batch=src_batch
        )
        return 1  # batch targets a specific account set; this surface isn't in it (no post born)
    if not affinity_admits(cfg, m, surf.account):
        # P8: owner-driven gate — admit iff account is in moment.affinities (single-owner moments always
        # have affinities=[owner]; uncast [] fans to all; casting OFF ignores affinities — A2 firewall).
        get_logger(cfg)(
            "crosspost", clip.id, "skipped_surface", surface=f"{surf.account}/{surf.platform.value}", why="not_cast"
        )
        return 0
    # Per-surface duration clamp: if the duration is KNOWN (> 0) AND exceeds this
    # platform's hard cap, SKIP this surface only (conservative — the clip can still post
    # to platforms whose cap it satisfies, and the whole clip isn't wedged). Unknown
    # duration or a platform with no cap -> DO NOT skip (fail-open; the old code posted
    # regardless and we must never silently drop a post over an unprobed length).
    max_secs = PLATFORM_MAX_SECONDS.get(surf.platform)
    if max_secs is not None and clip_dur is not None and clip_dur > 0 and clip_dur > max_secs:
        get_logger(cfg)(
            "crosspost",
            clip.id,
            "skipped_surface",
            surface=f"{surf.account}/{surf.platform.value}",
            why=f"over_cap_{clip_dur:.0f}s_gt_{max_secs}s",
        )
        return 0  # over-cap for this surface -> no post here (still posts to others)
    skey = surface_key(surf.account, surf.platform.value)
    pid = child_id("post", clip.id, skey)  # stable, content-addressed
    cap = clip.meta_captions.get(f"{surf.account}/{surf.platform.value}")
    if cap is None:
        cap = clip.meta_captions.get(f"@{surf.account}/{surf.platform.value}")  # legacy @-prefixed caption keys
    if cap is None:
        # No caption for THIS surface (clip captioned for some surfaces but not this one).
        # An autonomous run would otherwise drop a real post with zero trace — leave a
        # breadcrumb before skipping so the missing post is diagnosable in run.log.
        get_logger(cfg)("crosspost", clip.id, "skipped_surface", surface=f"{surf.account}/{surf.platform.value}")
        return 0
    # Any existing row blocks a new create under this pid, including rejected and failed.
    # Popping those and re-adding stamps a fresh created_at, which is a new Zernio create.
    # Operator remint is studio repost_post (a new id), not this path.
    existing = led.posts.get(pid)
    if existing is not None:
        return 0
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
            batch_id=src_batch,
            variation_axis=(cap.get("axis") if isinstance(cap, dict) else None),
        )
    )
    return 0


def _crosspost_clip(led: Ledger, cfg: Config, clip, surfaces: list) -> None:
    """Mint one captioned clip's posts across the surfaces, then mark it `queued`."""
    # AUDIT (g): the clip's PLAYABLE duration is its MOMENT window (end - start). Clip has no
    # .duration field; the seed clip is rendered from [start,end] of the source, so the window
    # — not the full source length — is the right value. Guard a missing moment defensively
    # (treat as UNKNOWN -> fail-open, never skip). dur is None/<=0 => unknown.
    m = led.moments.get(clip.parent_id)
    clip_dur = realized_clip_seconds(clip, m)
    # Account-First Studio: resolve the named-batch account target ONCE per clip via the
    # moment->source lineage (m.parent_id == source id). A non-empty target_accounts HARD-bounds
    # which surfaces a post is born for (the casting-OFF enforcement path); empty/missing => no skip.
    src = led.sources.get(m.parent_id) if m is not None else None
    src_batch = src.batch_id if src is not None else None
    batch = led.get_batch(src_batch) if src_batch else None
    tgt = batch.target_accounts if batch else []
    n_skipped = 0  # T5: per-CLIP tally of batch-target exclusions (reset each clip, never bled across clips)
    posts_before = len(led.posts)  # c8-f2: detect a clip consumed with ZERO posts born (selection denied all)
    for surf in surfaces:
        n_skipped += _mint_surface_post(led, cfg, clip, m, surf, clip_dur=clip_dur, tgt=tgt, src_batch=src_batch)
    born = len(led.posts) - posts_before
    if tgt:  # T5: one structured exclusion summary per batched clip (the ONLY persistent record — excluded
        # surfaces become no Post). Silent when tgt==[] (unbatched/ALL-sentinel) -> byte-identical fan-out.
        get_logger(cfg)(
            "crosspost",
            clip.id,
            "batch_target_summary",
            skipped=n_skipped,
            kept=len(surfaces) - n_skipped,
            batch=src_batch,
        )
    elif born == 0:  # c8-f2: an UNBATCHED clip consumed to `queued` with NO post born (every surface denied by
        # selection / cap / render-fail) — the ONLY crosspost-stage record of the silent drop.
        get_logger(cfg)("crosspost", clip.id, "no_post_born", source=(src.id if src is not None else None))
    led.set_clip_state(clip.id, ClipState.queued)


def crosspost_clips(led: Ledger, cfg: Config, accounts: Accounts) -> Ledger:
    surfaces = accounts.surfaces()
    for clip in _seed_clips(led):  # captioned + not held + not retired
        try:
            _crosspost_clip(led, cfg, clip, surfaces)
        except Exception as e:  # noqa: BLE001  one clip failing must not stop the rest
            get_logger(cfg)("crosspost", clip.id, "error", level="error", err=f"{type(e).__name__}: {str(e)[:120]}")
    return led
