"""Publish stage. publish_due(now) submits ONLY posts whose scheduled_time <= now (FIX F12 —
v1 dumped the whole queue at once). Crash-safe: mark a post 'submitting' and SAVE before the
network call, so a crash mid-submit cannot lose the fact and cause a duplicate live post on
resume (FIX F11). Media is ensured ONCE PER CLIP (FIX F44). Failed submit -> PostState.failed
(retryable), never analyzed (FIX F22). Held/retired clips never reach here (crosspost skips)."""

from __future__ import annotations

import random
import time
from collections import Counter
from datetime import UTC, datetime

import requests

from fanops.accounts import Account, Accounts
from fanops.caption_compose import HOOK_UNBURNED, send_decision, send_hold
from fanops.config import Config
from fanops.errors import AuthError, redact
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import ErrorKind, Post, PostState, is_real_submission_id
from fanops.pipeline_run import _paused_path, paused
from fanops.post import get_media_uploader, get_poster
from fanops.post.compress import media_path_for_post, upload_cap_bytes
from fanops.post.media import _media_cache_hit, ensure_clip_media
from fanops.post.providers import is_direct
from fanops.post.publish_archive import _archive_published
from fanops.post.publish_errors import _is_transient_publish_error, channel_of, log_refused, refusal_before
from fanops.post.publish_requeue import _requeue_failed_posts
from fanops.schedule import give_slots
from fanops.tag_line import TAGS_INCOMPLETE, load_reads
from fanops.text import safe_public_url
from fanops.timeutil import (
    is_scheduled_due,
    iso_z,
    schedule_utc,
)
from fanops.timeutil import (
    parse_iso as _parse,
)


def _now(now: str | None) -> datetime:
    return _parse(now) if now else datetime.now(UTC)


_PUBLISH_TRANSIENT_MAX = 3  # MOL-115: bounded retry for pre-send / upload transients; never a hot loop

# Network-determined fields merged back at finalize: the union a poster.publish mutates
# ({state, submission_id, error_reason, public_url}) + the two run.py sets here (media_urls upload
# result, published_at stamp). The throwaway network ledger is otherwise DISCARDED — only these
# travel into the persisted ledger, so a concurrent writer's other changes are never clobbered (B4).
# XC-5: account_id is merged back so a published post records the integration it ACTUALLY published to
# (the network-phase refresh) — "in-flight wins" is deliberate (a post must carry the id it published TO,
# not a remap that landed after the POST). The finalize writes it ONLY when it changed, so a concurrent
# Go-Live remap to a DIFFERENT channel is not churn-clobbered by an identical value.
# Report 11 §5: reconcile_candidate_id rides here for ONE reason — a poster writes it on the throwaway
# network ledger, so without it in this union the write is silently DISCARDED at finalize and the operator
# loses the only pointer a 409 handed back. It is propagation only; run.py never reads or acts on it.
# sent_content rides for the same reason: the poster stamps the exact vendor `content` on that throwaway
# post. Without this field, finalize drops the stamp and the committed ledger never records what was sent.
# media_id: the platform's own post id a Zernio create body carries (Instagram); dropped here, a
# permalink-on-create publish would never record it, since reconcile never polls a post already published.
_NET_POST_FIELDS = (
    "state",
    "submission_id",
    "error_reason",
    "error_kind",
    "daemon_transient_retry",
    "public_url",
    "media_urls",
    "published_at",
    "account_id",
    "reconcile_candidate_id",
    "sent_content",
    "media_id",
    "send_generation",
)

# Indirection so the transient-retry WAIT is stubbable (mirrors llm.py's `_sleep`). Production points at the
# real time.sleep; the test suite neutralizes it globally (tests/conftest.py autouse) so no test ever burns
# real wall-clock seconds on the retry backoff.
_sleep = time.sleep


def _resolve_publish_account_id(accounts: Accounts, post: Post, *, cfg: Config | None = None) -> str | None:
    """The CURRENT poster/integration id for this post's channel, re-resolved at publish time so a Go-Live
    integration REMAP since crosspost reaches the post (account_id is otherwise frozen onto the post at
    crosspost). FAIL-OPEN: an unresolvable channel (removed account / empty id) returns None and the frozen
    post.account_id stands — never crash a publish over a mapping lookup. #10: when cfg is threaded in, the
    fallback breadcrumbs so the frozen-id use is visible, not silent."""
    try:
        return accounts.resolve_account_id(post.account, post.platform)
    except KeyError as e:
        if cfg is not None:  # #10: breadcrumb when the frozen-id fallback fires (safe value None unchanged)
            get_logger(cfg)(
                "publish",
                getattr(post, "id", "-"),
                "account_id_fallback",
                account=post.account,
                platform=post.platform.value,
                err=str(e)[:120],
            )
        return None


def _ensure_media(led: Ledger, cfg: Config, post: Post, backend: str) -> None:
    """Put the clip's file where `backend` can fetch it, and its address on the post. Whatever address the post carried is
    from an earlier attempt and may have expired. In-memory only; runs without the ledger lock."""
    if not is_direct(backend):
        cap = upload_cap_bytes(cfg, post, backend)  # TikTok's ceiling; Instagram uploads full size
        post.media_urls = [ensure_clip_media(led, cfg, post.parent_id, backend, cap=cap)]
        return
    # The poster uploads the file itself. Nothing is cached: the Clip's media_url belongs to the hosted backend.
    path = media_path_for_post(cfg, led, post)
    if path is None:
        raise ValueError(f"{post.platform.value} post {post.id} has no video file to upload")
    post.media_urls = [get_media_uploader(cfg, backend)(cfg, path)]


def _missing_integration_id(account_id: str | None, post: Post) -> bool:
    """CULM-1: a send with no integration id would POST to no account — never POST."""
    return not ((account_id or post.account_id or "").strip())


def _unclaim_no_integration(cfg: Config, post_id: str, post: Post, *, unclaim: bool) -> None:
    """Log no_integration_id and optionally un-claim submitting->queued (inner path after claim)."""
    if unclaim:
        with Ledger.transaction(cfg) as led2:
            p2 = led2.posts.get(post_id)
            if p2 is not None and p2.state is PostState.submitting:
                led2.set_post_state(post_id, PostState.queued)
    get_logger(cfg)("publish", post_id, "no_integration_id", account=post.account, platform=post.platform.value)


def _note_queued_skip(cfg: Config, post: Post, reason: str, kind: ErrorKind | None = None) -> None:
    """A due row publish leaves queued records why; its state stays queued."""
    if (post.error_reason, post.error_kind) == (reason, kind):
        return
    with Ledger.transaction(cfg) as led:
        p = led.posts.get(post.id)
        if p is not None and p.state is PostState.queued:
            led.set_post_state(post.id, PostState.queued, error_reason=reason, error_kind=kind)


def _publish_one(
    cfg: Config,
    post_id: str,
    backend: str,
    *,
    accounts: Accounts | None = None,
    account_id: str | None = None,
    _tally: dict | None = None,
    due_cutoff: datetime | None = None,
) -> str | AuthError | None:
    """Publish ONE post via claim -> network -> finalize, with the network OUTSIDE the ledger flock.

    CLAIM (tight txn): re-read under lock; publish ONLY if still 'queued' (the double-post guard — a
      lost race / already-submitting post is a clean no-op); flip 'queued'->'submitting' and persist
      BEFORE any network (FIX F11 crash-safety — a crash mid-network leaves it 'submitting', never
      re-driven, healed by reconcile/`fanops resolve`).
    NETWORK (lock-free): on a THROWAWAY loaded ledger, ensure media (upload) + poster.publish. A
      per-post failure marks THIS post failed (FIX F54); a needs_reconcile park is NOT downgraded to
      failed (AUDIT C1/#17 — failed is re-queueable => double-post). A refused login (AuthError) took
      nothing: the post goes back to 'queued' with the refusal on it.
    FINALIZE (tight txn): merge ONLY the network-determined post fields + the clip media cache into a
      FRESHLY loaded ledger — never persist the stale full snapshot (B4 lost-update). The post fields
      land only while that row is still 'submitting'.

    Returns the post's state after this attempt, the refusal when its login was refused, None when the post was not
    claimable."""
    # Pre-claim guard (CULM-1): same gate as publish_due — never claim a post we can't address.
    pre = Ledger.load(cfg).posts.get(post_id)
    if pre is not None and pre.state is PostState.queued and _missing_integration_id(account_id, pre):
        _unclaim_no_integration(cfg, post_id, pre, unclaim=False)
        _note_queued_skip(cfg, pre, f"publish skipped: no {backend} integration id for this channel")
        if _tally is not None:
            _tally["no_integration_id"] = _tally.get("no_integration_id", 0) + 1
        return None
    # ---- CLAIM ----
    with Ledger.transaction(cfg) as led:
        post = led.posts.get(post_id)
        if post is None or post.state is not PostState.queued:
            return None  # lost the race / not eligible — no-op (F11)
        if due_cutoff is not None and not is_scheduled_due(post, due_cutoff):  # M08: re-check dueness under lock
            return None
        # publish_due drops these before the claim. publish_post / Publish now pass accounts and
        # do not, so the claim itself must refuse a row Ledger.can_promote rejects. Leave it queued.
        # accounts is None only for the direct test callers that exercise the network path (same
        # carve-out as the live-ready guard below); those fixtures are not a publish-now claim.
        if accounts is not None and not led.can_promote(post):
            get_logger(cfg)("publish", post_id, "skipped_retired_lineage", account=post.account)
            return None
        # F6-I / MOL-980: a row that exists and is not active must never enter submitting. Missing row
        # does NOT apply this guard (empty-registry / unknown-handle parity). accounts is None skips
        # the check (internal test callers that exercise the network path).
        if accounts is not None and (row := accounts.non_active_row(post.account)) is not None:
            get_logger(cfg)(
                "publish",
                post_id,
                "skip_account_not_active",
                account=post.account,
                platform=post.platform.value,
                status=row.status.value,
            )
            if _tally is not None:
                _tally["skipped_not_active"] = _tally.get("skipped_not_active", 0) + 1
            return None  # leave it `queued` — planned/warming/retired do not ship
        # RC-3b (S07): the producer and the SOLE consumer of `submitting` must agree on backend capability.
        # A post may enter `submitting` ONLY on a channel `channel_provider_if_ready` ADMITS — the exact
        # per-channel predicate `is_live_backend`/`live_ready_channels` gate reconcile (the sole resolver of
        # `submitting`) on. Before S07 the producer claimed whenever a provider merely RESOLVED, while the
        # consumer additionally required CREDS — so a cred-less live channel minted a `submitting` post that
        # reconcile, disabled by that very same missing creds, would never touch (stranded forever, the
        # producer/consumer gating asymmetry). Refuse the claim HERE, cleanly: leave it `queued` and visible.
        # (`accounts is None` only for the direct-internal test callers that exercise the network path; the
        # two production producers — publish_due, publish_post — always pass it.)
        if accounts is not None and accounts.channel_provider_if_ready(post.account, post.platform) is None:
            get_logger(cfg)(
                "publish", post_id, "skip_not_live_ready", account=post.account, platform=post.platform.value
            )
            led.set_post_state(
                post_id,
                PostState.queued,
                error_reason=(f"publish skipped: {backend} channel not live-ready (provider credentials missing)"),
            )
            if _tally is not None:
                _tally["not_live_ready"] = _tally.get("not_live_ready", 0) + 1
            return None  # leave it `queued` — reconcile is not available for this channel
        # RC-1 (S03): refuse the claim HERE for a post that ALREADY carries a real submission_id — it has
        # been POSTed, and re-POSTing the SAME post id is the double-POST we forbid (MOL-115). Declining
        # INSIDE the claim is a clean no-op: the post stays `queued` and visible. The bug this fixes was
        # declining ONE PHASE LATER, in the network phase, AFTER the claim had already committed
        # `submitting` — which stranded the post claimed-but-never-published with nothing to un-claim it.
        # (Reposting CONTENT freely is `repost_post`, which mints a NEW id. PD-1: refuse + surface the
        # skipped count, WITHOUT a republish action.)
        if is_real_submission_id(post.submission_id):
            get_logger(cfg)("publish", post_id, "skip_resubmit_existing_id", sub=post.submission_id)
            led.set_post_state(
                post_id,
                PostState.queued,
                error_reason=(
                    f"publish skipped: already submitted as {post.submission_id} — never re-sent; reconcile resolves it"
                ),
            )
            if _tally is not None:
                _tally["skip_resubmit_existing_id"] = _tally.get("skip_resubmit_existing_id", 0) + 1
            return None  # leave it `queued` — never claimed, never stranded
        # U3: the send is decided HERE, with fresh reads, and carried on the post — the network phase sends
        # exactly `sent_content`, so the wire cannot drift from the decision. A post `send_hold` holds (its clip
        # lacks the hook it was meant to burn, or fewer than three tags name the clip and are active on its
        # platform) stays `queued` with the reason (publish_due holds a due post the same way each tick).
        # accounts is None only for the direct test callers (same carve-out as above).
        if accounts is not None:
            decision = send_decision(cfg, led, post, now=due_cutoff)
            if decision.reason is not None:
                kind = _hold_kind(decision.reason)
                get_logger(cfg)(
                    "publish", post_id, kind, account=post.account, platform=post.platform.value, reason=decision.reason
                )
                if post.error_reason != decision.reason:
                    led.set_post_state(post_id, PostState.queued, error_reason=decision.reason)
                if _tally is not None:
                    _tally[kind] = _tally.get(kind, 0) + 1
                return None  # held, not claimed — re-decided next tick
            post.sent_content = decision.text
        poster = get_poster(cfg, backend)  # before the post is claimed: a refusal leaves it queued
        # MOL-709: anchor the outbound ATTEMPT to a durable day, in the SAME txn as the claim, so a daily
        # volume ceiling can count in-flight posts (state alone carries no day). Re-stamped every claim —
        # see the field comment in models.py. NOT in _NET_POST_FIELDS: claim-determined, not network-
        # determined (same reason created_at is excluded — finalize must not rewrite it).
        last_claim = post.submission_started_at
        post.submission_started_at = iso_z(datetime.now(UTC))
        # crash-safe intent, persisted on txn exit (F11/B4). A new attempt starts with no reason: one written
        # while the post waited queued (a tags hold, a skip, a deferral) describes that wait, never this send.
        led.set_post_state(post_id, PostState.submitting, error_reason=None)
    # ---- NETWORK (no lock held) ----
    led = Ledger.load(cfg)
    post = led.posts.get(post_id)
    if post is None or post.state is not PostState.submitting:
        return None  # vanished/changed under us — leave it be
    if account_id and account_id != post.account_id:  # #1: a Go-Live integration REMAP since crosspost
        get_logger(cfg)("publish", post_id, "account_id_refreshed", was=post.account_id, new=account_id)
        post.account_id = account_id  # send the CURRENT integration id, not the frozen one
    if _missing_integration_id(None, post):
        # CULM-1: defensive post-claim — id cleared under us or publish_post skipped the pre-claim tally.
        _unclaim_no_integration(cfg, post_id, post, unclaim=True)
        if _tally is not None:
            _tally["no_integration_id"] = _tally.get("no_integration_id", 0) + 1
        return None
    if is_real_submission_id(post.submission_id):
        # MOL-115 defense-in-depth: RC-1's guard now lives in the CLAIM, which refuses a real-id post and
        # leaves it `queued`, so this branch is UNREACHABLE on the normal path. If a concurrent writer
        # stamped a real id onto this `submitting` post between claim and here, refuse the POST and leave
        # it `submitting`: the post WAS posted before (that is why it carries a real id), so reconcile
        # POLLS that id and resolves it — exactly its job for a stranded `submitting`. Never double-POST,
        # never re-drive it here, and never un-claim it back to `queued` (which would re-attempt a publish).
        get_logger(cfg)("publish", post_id, "skip_resubmit_existing_id", sub=post.submission_id)
        if _tally is not None:
            _tally["skip_resubmit_existing_id"] = _tally.get("skip_resubmit_existing_id", 0) + 1
        return None
    refusal: AuthError | None = None
    delay = 0.5
    for attempt in range(_PUBLISH_TRANSIENT_MAX):
        try:
            _ensure_media(led, cfg, post, backend)
            led = poster.publish(led, post.id)
            post = led.posts[post_id]
            if post.state is PostState.submitted:
                # R1/D2: submitted → published only on a real https permalink (`safe_public_url`).
                # Any other value is not a permalink — a Zernio 201 without one MUST park
                # needs_reconcile. Do not rest it as public_url.
                permalink = safe_public_url(post.public_url)
                if permalink:
                    post.public_url = permalink
                    post.published_at = iso_z(datetime.now(UTC))  # TRUE publish time (Posted-archive day-anchor)
                    led.set_post_state(post_id, PostState.published)
                    post = led.posts[post_id]
                else:
                    if post.public_url:
                        post.public_url = None
                    led.set_post_state(
                        post_id,
                        PostState.needs_reconcile,
                        error_reason=(
                            "submitted_awaiting_permalink: backend accepted without a public URL — "
                            "reconcile will back-fill on next pass (R1/D2 gate)"
                        ),
                    )
                    post = led.posts[post_id]
                    get_logger(cfg)(
                        "publish", post_id, "publish_missing_url", backend=backend, submission_id=post.submission_id
                    )
            break  # poster decided (submitted/needs_reconcile/failed) or promoted
        except AuthError as exc:  # its caller logs it, once for every post behind that login
            refusal = exc
            led.set_post_state(post_id, PostState.queued, error_reason=str(exc), error_kind=ErrorKind.auth)
            post = led.posts[post_id]
            break
        except Exception as exc:  # noqa: BLE001  one post's send failing must not stop the rest
            err = f"{type(exc).__name__}: {redact(str(exc), cfg.zernio_api_key)}"
            get_logger(cfg)("publish", post_id, "send_error", level="warning", attempt=attempt + 1, err=err)
            if _is_transient_publish_error(exc) and attempt < _PUBLISH_TRANSIENT_MAX - 1:
                _sleep(delay + random.uniform(0, delay * 0.5))
                delay = min(delay * 2, 8.0)
                continue
            if post.state is not PostState.needs_reconcile:  # C1/#17: don't downgrade an ambiguous-live park
                if _is_transient_publish_error(exc):
                    red = redact(str(exc), cfg.zernio_api_key)
                    if is_real_submission_id(post.submission_id):
                        led.set_post_state(
                            post_id,
                            PostState.needs_reconcile,
                            error_reason="publish transient error (retries exhausted): " + red,
                        )
                        post = led.posts[post_id]
                    else:
                        led.set_post_state(
                            post_id, PostState.queued, error_kind=None, error_reason="publish deferred: " + red
                        )
                        post = led.posts[post_id]
                        if _tally is not None and isinstance(exc, (requests.ConnectionError, requests.Timeout)):
                            _tally["vendor_unreachable"] = 1
                else:
                    kind = ErrorKind.bad_payload if isinstance(exc, ValueError) else ErrorKind.unknown
                    led.set_post_state(
                        post_id,
                        PostState.failed,
                        error_kind=kind,
                        error_reason=("publish failed: " + redact(str(exc), cfg.zernio_api_key)),
                    )  # scrub any leaked key
                    post = led.posts[post_id]
            break
    net = {f: getattr(post, f) for f in _NET_POST_FIELDS}
    clip = led.clips.get(post.parent_id)
    clip_media = clip.media_url if clip is not None else None  # carry the F44 upload cache forward
    final_state = net["state"]
    # ---- FINALIZE ----
    with Ledger.transaction(cfg) as led:
        p = led.posts.get(post_id)
        if p is None:
            return refusal or (final_state.value if final_state else None)  # gone (shouldn't happen)
        # Only while this attempt still owns the row: a writer that moved it out of `submitting` mid-network
        # (a mark_published / apply_published_resolve / reconcile _promote_bound_publish promotion and its
        # public_url, or a heal_stranded_submitting park) must not be overwritten by the stale network snapshot.
        if p.state is PostState.submitting:
            # MOL-819: Post.state is Field(frozen=True) — merge via model_copy, never setattr(state).
            upd = {
                f: v for f, v in net.items() if not (f == "account_id" and v == getattr(p, f))
            }  # XC-5: don't rewrite an unchanged id
            if refusal is not None:  # nothing went out, so the attempt does not count as one of the account's sends
                upd["submission_started_at"] = last_claim
            if upd:
                led.posts[post_id] = p.model_copy(update=upd)
                p = led.posts[post_id]
        c = led.clips.get(p.parent_id)
        if (
            c is not None
            and clip_media
            and _media_cache_hit(clip_media, backend)
            and not (c.media_url and _media_cache_hit(c.media_url, backend))
        ):
            c.media_url = clip_media  # persist/replace once-per-clip upload (FIX F44)
    # content-lifecycle Phase 3: fail-open day-bucketed record, OUTSIDE the finalize txn so an archive
    # write can NEVER roll back the just-committed publish. The network-phase `post` carries every field
    # the archive reads (loaded from disk) PLUS the network mutations. Fires only on a confirmed publish.
    if final_state is PostState.published:
        _archive_published(cfg, led, post)
    return refusal or (final_state.value if final_state else None)


def _due_or_fail(cfg: Config, post: Post, cutoff: datetime) -> bool:
    """Schedule gate (FIX F12): True if the post is due now. Unparseable scheduled_time is a per-post FAILURE
    (mark failed in a short txn, FIX F54). Naive parseable times are canonical UTC (M07)."""
    if not post.scheduled_time:
        # CULM-4: a queued post with NO scheduled_time is NOT due — it parks (breadcrumb, stays queued), so a
        # timeless queued post can no longer auto-publish (no-auto-publish defense-in-depth; `approve_post`
        # refuses one without a time). publish_post (manual) is unaffected.
        get_logger(cfg)(
            "publish", post.id, "timeless_queued_parked", account=post.account, platform=post.platform.value
        )
        return False
    if schedule_utc(post.scheduled_time) is None:
        with Ledger.transaction(cfg) as led:
            p = led.posts.get(post.id)
            if p is not None and p.state is PostState.queued:
                led.set_post_state(
                    post.id,
                    PostState.failed,
                    error_kind=ErrorKind.unknown,
                    error_reason=f"bad schedule time {post.scheduled_time!r}: unparseable",
                )
        return False
    return is_scheduled_due(post, cutoff)


def _catch_up_grace_s(cfg: Config) -> int:
    """Doctor backlog window (`backlog_grace_s`): two daemon ticks. Lazy import keeps the layer edge deferred."""
    from fanops.doctor import backlog_grace_s, daemon_tick_s

    return backlog_grace_s(daemon_tick_s(cfg))


def _past_publish_grace(post: Post, cutoff: datetime, grace_s: int) -> bool:
    """True when the post is due by more than the doctor's grace. Naive stamps are canonical UTC."""
    dt = schedule_utc(post.scheduled_time)
    if dt is None:
        return False
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=UTC)
    return (cutoff - dt).total_seconds() > grace_s


def _reslot_past_grace(cfg: Config, posts: list[Post], *, now: datetime) -> None:
    """Give overdue posts a new slot. Not sent on this tick. publish_due calls this after its sends, so each slot keeps
    the gap and the daily limit to every claim the account made, this tick's included."""
    if not posts:
        return
    with Ledger.transaction(cfg) as led:
        still = [p for post in posts if (p := led.posts.get(post.id)) is not None and p.state is PostState.queued]
        give_slots(cfg, led, still, now=now, by="overdue")


def _hold_kind(reason: str) -> str:
    """A hold reason's leading token (`hook_unburned`, `tags_incomplete`): the run.log outcome and the tally key."""
    return reason.split(":", 1)[0]


def _hold_due_sends(cfg: Config, led: Ledger, accounts: Accounts, due: list[Post], *, now: datetime) -> dict[str, str]:
    """The due sends the claim would hold, {post id: reason} (`send_hold`: the clip lacks the hook it was
    meant to burn, or fewer than three tags name the clip and are active on its platform). Judged before the
    re-slot, so a held post keeps its slot and is not respread. The reason lands as error_reason (state stays
    queued) in ONE transaction, only where it changed. A post an earlier guard refuses (no provider,
    no integration id, channel not live-ready, a real submission id) is not judged here: it reaches that
    guard and keeps that reason."""
    sends = [
        p
        for p in due
        if not _missing_integration_id(_resolve_publish_account_id(accounts, p), p)
        and accounts.channel_provider_if_ready(p.account, p.platform) is not None
        and not is_real_submission_id(p.submission_id)
    ]
    if not sends:
        return {}
    reads = load_reads(cfg)
    held = {}
    for p in sends:
        reason = send_hold(cfg, led, p, reads=reads, now=now)
        if reason is not None:
            held[p.id] = reason
    changed = [p for p in sends if p.id in held and p.error_reason != held[p.id]]
    if changed:
        with Ledger.transaction(cfg) as cur:
            for p in changed:
                row = cur.posts.get(p.id)
                if row is not None and row.state is PostState.queued:
                    cur.set_post_state(p.id, PostState.queued, error_reason=held[p.id])
        log = get_logger(cfg)
        for p in changed:
            log(
                "publish", p.id, _hold_kind(held[p.id]), account=p.account, platform=p.platform.value, reason=held[p.id]
            )
    return held


def publish_due(
    cfg: Config, *, now: str | None = None, account: str | None = None, batch_id: str | None = None
) -> dict:
    """Publish every DUE queued post, each via _publish_one (network OUTSIDE the ledger lock). Only
    'queued' is considered: a 'submitting' post stranded by a crash is NOT re-driven here (reconcile's
    job — auto-resubmitting could double-post a live post, FIX F11). Rows past the doctor's grace window get a new slot
    and are not sent on this tick. Returns a small summary.
    A refused login stops the posts behind it only: Zernio's key all of Zernio's, a connected account its own channel's.
    They stay due with the refusal on them, one line names the login, and `auth_refused` in the summary holds it. On the
    next tick one of them goes first, and when it is accepted the others get new slots.
    While the operator pause is on (`fanops pause`) it claims, uploads and sends nothing: one
    `publish paused` line and {"paused": True}. The same while publishing is off (`Config.is_live`): one
    `publish not_live` line with the number of due posts, and {"not_live": True}. Every caller inherits the hold:
    `advance` from the CLI and Studio Run, and the Studio's Publish all due."""
    if paused(cfg):
        get_logger(cfg)("publish", "-", "paused", marker=str(_paused_path(cfg)))
        return {"paused": True}
    cutoff = _now(now)
    if not cfg.is_live:
        waiting = sum(is_scheduled_due(p, cutoff) for p in Ledger.load(cfg).posts_in_state(PostState.queued))
        get_logger(cfg)("publish", "-", "not_live", due=waiting)
        return {"not_live": True}
    accounts = Accounts.load(cfg)  # one load; per-post provider resolved off it (M3)
    _requeue_failed_posts(cfg)  # MOL-125: daemon retry for failed transient and rate-limited posts
    led = Ledger.load(cfg)  # lock-free snapshot of the due queue
    due = [post for post in led.posts_in_state(PostState.queued) if _due_or_fail(cfg, post, cutoff)]
    if account:
        due = [p for p in due if p.account == account]
    if batch_id:
        due = [p for p in due if p.batch_id == batch_id]
    # A queued post whose clip OR parent moment is RETIRED must never ship: the pipeline dropped that lineage,
    # so an approval granted before the drop is stale by definition. The predicate is no longer hand-copied
    # here — the Ledger OWNS it (the call below) and every sibling reader asks that same owner, so a future
    # retirement rule lands in ONE place. One posture change rides along: a post whose CLIP ROW IS MISSING now
    # reads suppressed (the owner fails CLOSED) where the hand-copy's `c is not None` skipped it and shipped.
    # Filtered BEFORE any send so an all-retired queue never reserves a daily slot.
    # Loud, never silent: logged per post under the SAME event name the approve-side guard uses, and counted in
    # the summary — event name and summary key both unchanged.
    stranded = {p.id: p for p in due if not led.can_promote(p)}
    for pid, p in stranded.items():
        get_logger(cfg)("publish", pid, "skipped_retired_lineage", account=p.account)
    due = [p for p in due if p.id not in stranded]
    # F6-I / MOL-980: park non-active handles before any send. Same predicate as the _publish_one claim
    # (row exists AND status is not active). Missing row is a no-op — empty registry / unknown handle keeps
    # today's path.
    parked_not_active: dict[str, tuple[Post, Account]] = {}
    for p in due:
        row = accounts.non_active_row(p.account)
        if row is not None:
            parked_not_active[p.id] = (p, row)
    by_acct: dict[str, tuple[Account, int]] = {}
    for p, row in parked_not_active.values():
        prev = by_acct.get(p.account)
        by_acct[p.account] = (row, (prev[1] if prev else 0) + 1)
    for handle, (row, n) in by_acct.items():
        get_logger(cfg)("publish", handle, "skip_account_not_active", account=handle, status=row.status.value, n=n)
    due = [p for p in due if p.id not in parked_not_active]
    # U3: a post ships only when `send_hold` lets it: its clip carries the hook it was meant to burn, and
    # exactly three tags name its clip and are active on its platform. Held here, BEFORE the re-slot: a held
    # post keeps its slot and is decided again next tick, so it releases on its own once its clip renders with
    # the hook and three tags qualify (then re-slots like any past-grace post). The claim decides again.
    held = _hold_due_sends(cfg, led, accounts, due, now=cutoff)
    due = [p for p in due if p.id not in held]
    # Past the doctor's grace (two ticks): give them a new slot and do not send
    # them on this tick. A pump that was down must not dump the backlog in one pass. Rows without a
    # provider are not sends. Retired lineage and non-active handles were already removed.
    # The re-slot runs after this tick's sends, so the scheduler sees their claims.
    grace_s = _catch_up_grace_s(cfg)
    stale = {
        p.id: p
        for p in due
        if _past_publish_grace(p, cutoff, grace_s) and accounts.effective_provider(p.account, p.platform)
    }
    due = [p for p in due if p.id not in stale]
    # The posts behind a refused login are past their time because of it. One of a channel goes out all the same, unless
    # another is due just now: it finds out whether the login is accepted again.
    trying = {channel_of(p) for p in due}
    for p in list(stale.values()):
        if p.error_kind is ErrorKind.auth and channel_of(p) not in trying:
            trying.add(channel_of(p))
            due.append(stale.pop(p.id))
    log = get_logger(cfg)
    published = no_provider = no_integration_id = skipped_existing_id = not_live_ready = 0
    skipped_not_active = len(parked_not_active)
    holds = {HOOK_UNBURNED: 0, TAGS_INCOMPLETE: 0}  # one count per hold kind
    for reason in held.values():
        holds[_hold_kind(reason)] += 1
    tripped: set[str] = set()  # providers found unreachable this pass
    refused: dict[str, AuthError] = {}  # login -> what its provider said this pass
    waiting: Counter[str] = Counter()  # login -> posts behind it
    respread: list[Post] = []
    unprovided: dict[tuple[str, str], int] = {}  # (account, platform) -> due posts with no provider
    for post in [*due, *stale.values()]:
        provider = accounts.effective_provider(post.account, post.platform)
        if provider is None:  # the channel has no provider -> skip, leave queued
            no_provider += 1
            channel = (post.account, post.platform.value)
            unprovided[channel] = unprovided.get(channel, 0) + 1
            _note_queued_skip(cfg, post, "publish skipped: live, but this channel has no provider")
            continue
        if (refusal := refusal_before(refused, provider, post)) is not None:
            waiting[refusal.login] += 1
            _note_queued_skip(cfg, post, str(refusal), ErrorKind.auth)
            continue
        if post.id in stale:
            respread.append(post)
            continue
        acct_id = _resolve_publish_account_id(accounts, post, cfg=cfg)  # #10: cfg breadcrumbs a frozen-id fallback
        if provider in tripped:
            log("publish", post.id, "skip_unreachable_circuit", account=post.account, platform=post.platform.value)
            _note_queued_skip(
                cfg, post, f"publish skipped: {provider} unreachable earlier this pass — retried next pass"
            )
            continue
        tally: dict = {}
        outcome = _publish_one(
            cfg, post.id, provider, accounts=accounts, account_id=acct_id, _tally=tally, due_cutoff=cutoff
        )
        if isinstance(outcome, AuthError):
            refused[outcome.login] = outcome
            waiting[outcome.login] += 1
        elif outcome == PostState.published.value:
            published += 1
        if tally.get("vendor_unreachable"):
            tripped.add(provider)
        no_integration_id += tally.get("no_integration_id", 0)
        skipped_existing_id += tally.get("skip_resubmit_existing_id", 0)  # RC-1/S03: refused-at-claim, left queued
        not_live_ready += tally.get("not_live_ready", 0)  # RC-3b/S07: cred-less channel, left queued
        skipped_not_active += tally.get("skipped_not_active", 0)  # F6-I: non-active row, left queued
        for kind in holds:
            holds[kind] += tally.get(kind, 0)  # U3: held at the claim
    for (handle, plat), n in unprovided.items():  # one line per channel per pass, as skip_account_not_active
        log("publish", handle, "no_provider", account=handle, platform=plat, n=n)
    for login, refusal in refused.items():
        log_refused(cfg, "publish", refusal, waiting[login])
    _reslot_past_grace(cfg, respread, now=cutoff)
    return {
        "due": len(due),
        "published": published,
        "no_provider": no_provider,
        "no_integration_id": no_integration_id,
        "skipped_existing_id": skipped_existing_id,
        "not_live_ready": not_live_ready,
        "skipped_retired_lineage": len(stranded),
        "skipped_not_active": skipped_not_active,
        "respread": len(respread),
        "auth_refused": {login: str(refusal) for login, refusal in refused.items()},
        **holds,
    }


def publish_post(cfg: Config, post_id: str) -> str | AuthError | None:
    """Publish ONE queued post NOW, IGNORING its schedule — the operator clicked 'Publish now' in the
    Studio. Same per-post claim->network->finalize path as publish_due but with NO due-gate and scoped
    to a single post. A missing/non-queued post is a no-op (returns None). Returns the final post-state value (e.g.
    'published'/'failed'), the refusal when the post's login was refused (it is queued again), or
    None when nothing was claimable. While the operator pause is on, or publishing is off, nothing is claimable: it logs
    `publish paused` with the marker path, or `publish not_live`, and returns None before any claim, upload or network
    call."""
    if paused(cfg):
        get_logger(cfg)("publish", post_id, "paused", marker=str(_paused_path(cfg)))
        return None
    if not cfg.is_live:
        get_logger(cfg)("publish", post_id, "not_live")
        return None
    post = Ledger.load(cfg).posts.get(post_id)  # resolve the per-channel provider for this one post
    if post is None:
        return None  # no such post -> nothing to claim
    accounts = Accounts.load(cfg)  # resolve the per-channel provider + current integration id
    provider = accounts.effective_provider(post.account, post.platform)
    if provider is None:  # the channel has no provider -> can't publish
        get_logger(cfg)("publish", post_id, "no_provider", account=post.account, platform=post.platform.value)
        return None
    outcome = _publish_one(
        cfg,
        post_id,
        provider,
        accounts=accounts,  # RC-3b/S07: share the readiness gate
        account_id=_resolve_publish_account_id(accounts, post, cfg=cfg),
    )  # #10: cfg breadcrumbs a frozen-id fallback
    if isinstance(outcome, AuthError):
        log_refused(cfg, "publish", outcome, waiting=1)
    return outcome
