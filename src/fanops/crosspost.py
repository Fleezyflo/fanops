"""Cross-post fan-out: one captioned, non-held, non-retired clip -> one Post per (active
account, platform). Post id AND schedule seed derive from surface_key() via SHA1 (FIX F00/F77
— cross-process stable; v1's hash() duplicated posts every run). Each surface posts the clip
in ITS platform's aspect, rendering on demand (FIX F20). The resolved NUMERIC account_id is
stored (FIX F06). decide_tag is invoked (FIX F31). Held/retired clips are skipped (FIX F55)."""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fanops import overlay
from fanops.accounts import Accounts
from fanops.casting import affinity_admits  # P8: crosspost gate = affinity check only (no casting defer/repair)
from fanops.clip import render_account_cut, render_moment
from fanops.config import Config
from fanops.ids import _hash, child_id, surface_key
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import (
    PLATFORM_ASPECT,
    PLATFORM_MAX_SECONDS,
    ClipState,
    Fmt,
    HookSource,
    MomentState,
    Platform,
    Post,
    PostState,
)
from fanops.tagging import ARTIST_HANDLE, decide_tag
from fanops.timeutil import _operator_zone, iso_z
from fanops.timeutil import parse_iso as _parse
from fanops.window_math import realized_clip_seconds

# Staggering constants. _STEP_MIN is the fixed per-index spacing; _JITTER_MAX is the bounded
# random nudge. AUDIT H1/H2: _JITTER_MAX MUST stay strictly less than _STEP_MIN so that
# index*_STEP + jitter is MONOTONIC in index — consecutive indices differ by at least
# _STEP_MIN - (_JITTER_MAX-1) > 0, so a higher index can never land before a lower one.
_STEP_MIN = 40
_JITTER_MAX = 30  # < _STEP_MIN — do not raise past it without breaking monotonicity
assert _JITTER_MAX < _STEP_MIN, (
    "H1/H2 monotonicity: _JITTER_MAX must stay strictly < _STEP_MIN so index*_STEP + jitter is monotonic in index"
)
_ANCHOR_SPAN = 50  # per-(surface,clip) head start, 0.._ANCHOR_SPAN min after base


def owner_caption_surfaces(cfg: Config, m, accts: Accounts) -> list:
    """P10 (MOL-151): the surfaces a clip's captions are REQUESTED for — the moment OWNER × the platforms it
    posts to, gated by the SAME affinity_admits predicate crosspost enforces (so caption-scope can never drift
    from post-minting). A cast moment (affinities=[owner]) authors captions for the owner's surfaces only;
    casting OFF / an uncast moment fans to ALL (byte-identical). Returns the (account, platform) tuples
    request_captions wants. The (clip × account) AccountSelection scoping is DELETED — owner × platform is the
    truth."""
    return [(s.account, s.platform) for s in accts.surfaces() if affinity_admits(cfg, m, s.account)]


def _seed(account: str, platform: str, date_str: str, clip_id: str = "") -> int:
    # SHA1, NOT builtin hash() (FIX F00) — deterministic across processes. clip_id is part of the
    # seed (AUDIT H1/H2) so two clips on the SAME surface get DIFFERENT times instead of colliding
    # on the identical minute (the old seed ignored the clip -> lockstep fingerprint).
    h = hashlib.sha1(f"{account}|{platform}|{date_str}|{clip_id}".encode(), usedforsecurity=False).hexdigest()
    return int(h[:8], 16)


def surface_time(
    base: datetime,
    account: str,
    platform: str,
    date_str: str,
    index: int,
    *,
    clip_id: str = "",
    lead_minutes: int = 0,
    hour_hint: int | None = None,
    tz=None,
) -> str:
    seed = _seed(account, platform, date_str, clip_id)
    rng = random.Random(seed)  # ONE stable stream per (surface,clip) — NOT
    # reseeded per index (that made the step a
    # fresh draw each call -> non-monotonic).
    # lead_minutes is a CONSTANT editorial offset (spec §4): it shifts every surface/index equally,
    # so the schedule stays content-addressed + byte-deterministic and the jitter<step monotonicity
    # proof is untouched (a constant translation preserves ordering). Default 0 == today's behavior.
    anchor = base + timedelta(minutes=lead_minutes + (seed % _ANCHOR_SPAN))
    # Draw the jitter sequence deterministically up to `index` so each index has its own nudge,
    # but the dominant term is the FIXED step -> strictly increasing in index.
    jitter = [rng.randint(0, _JITTER_MAX - 1) for _ in range(index + 1)][index]
    t = anchor + timedelta(minutes=index * _STEP_MIN + jitter)
    # Leg 3 (timing): when a reach-winning hour prior is supplied (already window-clamped by the caller),
    # pin the slot's HOUR to it while preserving the deterministic minute jitter. hour_hint is OPERATOR-LOCAL
    # (publish_hour was stamped + ranked in operator_tz — tz-correctness crux), so set the hour in that tz
    # then normalize back to canonical UTC. `tz` None falls back to UTC (the hint is then a UTC hour). None
    # hour_hint (the default + no-winner / kill-switch-off path) is byte-identical to today.
    if hour_hint is not None:
        zone = tz or UTC
        loc = t.astimezone(zone).replace(hour=hour_hint)
        t = loc.astimezone(UTC)
    if index > 0:
        prev_slot_str = surface_time(
            base,
            account,
            platform,
            date_str,
            index=index - 1,
            clip_id=clip_id,
            lead_minutes=lead_minutes,
            hour_hint=hour_hint,
            tz=tz,
        )
        prev_slot = _parse(prev_slot_str)
        while t <= prev_slot:
            t += timedelta(minutes=_STEP_MIN)
    return iso_z(t)


# Clip states whose file is a usable render target. A denylist (everything-but-retired)
# wrongly reused error-state clips (dangling file); an allowlist also future-proofs against
# new ClipStates. Excludes error/held/captions_requested -> those fall through to a re-render.
_REUSABLE_CLIP_STATES = (
    ClipState.rendered,
    ClipState.captioned,
    ClipState.queued,
    ClipState.published,
    ClipState.analyzed,
)


def _clip_for_aspect(led: Ledger, cfg: Config, moment_id: str, aspect: Fmt):
    for c in led.clips_of(moment_id):
        if c.aspect is aspect and c.state in _REUSABLE_CLIP_STATES:
            return c
    led, clip = render_moment(led, cfg, moment_id, aspect=aspect)  # rebind led (was discarded as led2)
    return clip


def _top_bias_from_framing(framing: str | None, cfg: Config) -> bool:
    if framing == "top":
        return True
    if framing == "center":
        return False
    return cfg.aware_reframe


def render_spec(cfg: Config, *, clip, hook: str, moment):
    """Owner-moment render IDENTITY + cut decision. wants_cut = bool(hook). Length is the pick — no band tag."""
    profile = (moment.clip_profile if moment is not None else None) or cfg.clip_profile
    top_bias = _top_bias_from_framing(moment.framing if moment is not None else None, cfg)
    wants_cut = bool(hook)
    tag = [hook] if hook else []
    if wants_cut:
        tag.append(f"frame:{'top' if top_bias else 'center'}")
    return child_id("render", clip.id, "\x1f".join(tag)), wants_cut, profile, top_bias


@dataclass
class RenderPlan:
    """The result of rendering ONE per-account burned file (pure render-to-disk, NO ledger write) — adopted
    into a Render by the approve actions. render_id is content-addressed; produced=True ONLY when a real
    per-account CUT succeeded (else the shared-clip burn fallback wrote vpath); realized is the cut's seconds
    (None unless a cut). vpath ALWAYS exists once render_moment_file returns (cut OR burn OR fail-open)."""

    render_id: str
    vpath: str
    produced: bool
    realized: float | None
    profile: str
    hook_source: HookSource
    batch_id: str | None
    source_id: str | None


_ASPECT_WH = {Fmt.r9x16: (1080, 1920), Fmt.r1x1: (1080, 1080), Fmt.r16x9: (1920, 1080)}


def render_moment_file(led: Ledger, cfg: Config, *, post, target_clip, src, caller: str = "approve") -> RenderPlan:
    """Render (burn) the owner-moment file for m.hook. PURE render-to-disk."""
    mom = led.moments.get(target_clip.parent_id)
    hook = (mom.hook or "").strip() if mom is not None else ""
    aspect = target_clip.aspect
    rid, wants_cut, profile, top_bias = render_spec(cfg, clip=target_clip, hook=hook, moment=mom)
    hook_source = HookSource.shared_fallback if hook else HookSource.none
    batch_id = src.batch_id if src is not None else None
    source_id = src.id if src is not None else None
    vpath = cfg.render_path(batch_id, source_id, rid, aspect)
    tw, th = _ASPECT_WH.get(aspect, (1080, 1920))
    surface = f"{post.account}/{post.platform.value}"
    produced, realized = False, None
    if wants_cut:  # a real per-account CUT: the account's own length AND framing
        produced, realized = render_account_cut(
            led,
            cfg,
            target_clip.parent_id,
            aspect=aspect,
            profile=profile,
            hook=hook,
            out_path=vpath,
            top_bias=top_bias,
        )
        if not produced:  # the cut failed -> fall back to the global-length shared burn
            get_logger(cfg)(caller, target_clip.id, "account_cut_failed", surface=surface, profile=profile)
    if not produced:  # default band/frame OR a failed cut -> shared-clip burn
        burned = overlay.burn_hook_only(target_clip.path, vpath, hook, width=tw, height=th, font=cfg.subtitle_font)
        if not burned:  # a hookless ship leaves the SAME breadcrumb the mint used to
            get_logger(cfg)(caller, target_clip.id, "hook_burn_failed", surface=surface)
    return RenderPlan(rid, vpath, produced, realized, profile, hook_source, batch_id, source_id)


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


def _mint_surface_post(
    led: Ledger, cfg: Config, clip, m, surf, i: int, *, base, date_str: str, clip_dur, tgt, src_batch
) -> int:
    """Born/skip ONE post for this clip x surface. Returns 1 when the surface is a BATCH-TARGET
    exclusion (the per-clip tally counts only these), else 0 for every other outcome (a born post OR
    any other skip). Owns all the per-surface gates + the add_post — the deepest-nested body of
    crosspost_clips, hoisted out verbatim (each `continue` -> `return 0`, the batch skip -> `return 1`)."""
    moment_id = clip.parent_id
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
    aspect = PLATFORM_ASPECT.get(surf.platform, Fmt.r9x16)
    target_clip = _clip_for_aspect(led, cfg, moment_id, aspect)
    if target_clip.state not in _REUSABLE_CLIP_STATES:
        get_logger(cfg)(
            "crosspost",
            clip.id,
            "skipped_surface",
            surface=f"{surf.account}/{surf.platform.value}",
            why=f"render_{target_clip.state.value}",
        )
        return 0  # on-demand render failed (error/dangling file) -> no post for this surface
    skey = surface_key(surf.account, surf.platform.value)
    pid = child_id("post", target_clip.id, skey)  # stable, content-addressed
    cap = clip.meta_captions.get(f"{surf.account}/{surf.platform.value}")
    if cap is None:
        cap = clip.meta_captions.get(f"@{surf.account}/{surf.platform.value}")  # legacy @-prefixed caption keys
    if cap is None:
        # No caption for THIS surface (clip captioned for some surfaces but not this one).
        # An autonomous run would otherwise drop a real post with zero trace — leave a
        # breadcrumb before skipping so the missing post is diagnosable in run.log.
        get_logger(cfg)("crosspost", clip.id, "skipped_surface", surface=f"{surf.account}/{surf.platform.value}")
        return 0
    caption = cap["caption"]
    # subtle, non-synchronized artist tag on its own line (FIX F31)
    # clip.id (the captioned seed clip) keys the schedule so two different clips don't
    # collide on the same surface/minute (AUDIT H1/H2). Use the seed clip, not target_clip,
    # so the same content schedules consistently across its per-platform aspect renders.
    # Leg 3 (timing): consult the reach-winning publish-hour prior for THIS account (window-clamped —
    # None when timing_bias is off, unproven, or the winning hour is outside the account's window), and
    # bias the slot toward it in operator-local time. FAIL-OPEN: any error -> no hint (today's schedule).
    hour_hint = None
    try:
        from fanops.timing_bias import timing_bias_hour_for

        hour_hint = timing_bias_hour_for(led, cfg, surf.account)
    except (OSError, LookupError, TypeError, ValueError) as exc:
        get_logger(cfg)("crosspost", surf.account, "timing_bias_hint_failed", err=str(exc)[:120])
        hour_hint = None
    sched = surface_time(
        base,
        surf.account,
        surf.platform.value,
        date_str,
        i,
        clip_id=clip.id,
        lead_minutes=cfg.publish_lead_minutes,
        hour_hint=hour_hint,
        tz=_operator_zone(cfg),
    )
    if decide_tag(led, account=surf.account, clip_id=clip.id, when=_parse(sched)):
        caption = f"{caption}\n{ARTIST_HANDLE}"
    render_id = None
    media_urls = []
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
            parent_id=target_clip.id,
            state=PostState.awaiting_approval,
            account=surf.account,
            account_id=surf.account_id,
            platform=surf.platform,
            caption=caption,
            hashtags=cap.get("hashtags", []),
            aspect=aspect,
            scheduled_time=sched,
            created_at=iso_z(datetime.now(UTC)),  # wall-clock BIRTH (NOT in the pid)
            media_urls=media_urls,
            post_type=("post" if surf.platform is Platform.instagram else None),
            # AUDIT H1: stamp a stable, content-addressed CLIENT idempotency token at birth so
            # an ambiguous publish is ALWAYS pollable (a real backend id overwrites it on
            # publish). pid is content-addressed -> a re-run computes the identical token.
            submission_id=f"fanops_{_hash('idemp', pid)}",
            render_id=render_id,
            first_frame_kind=target_clip.first_frame_kind,
            cut_seconds=target_clip.cut_seconds,
            clip_profile=(m.clip_profile if m is not None else None) or cfg.clip_profile,
            batch_id=src_batch,
            top_bias=_top_bias_from_framing(m.framing if m is not None else None, cfg),
            variation_axis=(cap.get("axis") if isinstance(cap, dict) else None),
        )
    )
    return 0


def _crosspost_clip(led: Ledger, cfg: Config, clip, surfaces: list, *, base: datetime, date_str: str) -> None:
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
    for i, surf in enumerate(surfaces):
        n_skipped += _mint_surface_post(
            led,
            cfg,
            clip,
            m,
            surf,
            i,
            base=base,
            date_str=date_str,
            clip_dur=clip_dur,
            tgt=tgt,
            src_batch=src_batch,
        )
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


def crosspost_clips(led: Ledger, cfg: Config, accounts: Accounts, *, base_time: str) -> Ledger:
    base = _parse(base_time)
    date_str = base.date().isoformat()
    surfaces = accounts.surfaces()
    for clip in _seed_clips(led):  # captioned + not held + not retired
        try:
            _crosspost_clip(led, cfg, clip, surfaces, base=base, date_str=date_str)
        except Exception as e:  # noqa: BLE001  one clip failing must not stop the rest
            get_logger(cfg)("crosspost", clip.id, "error", level="error", err=f"{type(e).__name__}: {str(e)[:120]}")
    return led
