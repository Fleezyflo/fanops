"""Reconcile stage (AUDIT H4). Resolves posts stranded in `submitting` (crash mid-publish, FIX F11)
or `needs_reconcile` (ambiguous 5xx / network timeout after the body was sent, AUDIT C1). Zernio has a
true per-post lookup (GET /posts/{postSubmissionId} -> status in-progress|failed|published|scheduled +
publicUrl) and is polled one real backend id at a time (`is_real_submission_id`; a `fanops_` birth token
400s). The read REQUIRES the submission id. Besides the pending set, a TikTok `failed` post with a real id is
polled too, so a post the vendor later published (or re-queued) is not left showing a stale failure.

What an observation may DO is bounded:

  published, on a pending OR TikTok `failed` post -> promote (public_url, media_id <- the platform post id,
                                                    published_at), behind the TikTok liveness gate
  failed, on a pending post                      -> the failed branch (incl. the candidate hold)
  scheduled, on a TikTok `failed` post           -> queued, sid kept, errors cleared (vendor recovered)
  anything else                                  -> nothing (a pending post only age-escalates)

No observation EVER moves a RESTING post into a re-queueable state — `failed` is re-queueable, so a reader
able to write it from published is a double-post vector. A post the backend stops resolving is LATE, not
failed, and lateness is DERIVED from the row and the schedule at read time — never stamped
into `error_reason`, because a stamp is a decision and this module makes none.

Consequence (the honest boundary): AUDIT H1 (Phase D) stamps EVERY crossposted post with a client
idempotency token (submission_id="fanops_..."), and a re-queue clears it. Neither the token nor a missing id
is a real backend id, so such a post is never a Zernio GET key, but it IS still visited, so the (state, age)
escalation can move a crash-stranded `submitting` claim into `needs_reconcile`. Every pass looks for it in what Zernio
published on its account (TikTok only); a day after its last send, still not found, it goes back to a future cadence slot
(`_remint_birth_tokens`). One park is not ambiguous: a 422 `idempotency_key_reused` created nothing and burnt its
key, so `_rearm_burnt_keys` moves it to its next send generation, failed/transient, as reconcile's own `failed`
write does. A real backend id from an ambiguous-5xx body overwrites the token, making that post cleanly
auto-reconcilable. Inside that day we never guess a post's fate — a wrong guess either drops a live post
(untrackable) or re-queues a live one (double-publish), the exact C1/cascade hazards.

Every question to a provider is asked before the ledger's lock is taken (`read_providers`), and one transaction applies
the answers (`reconcile_posts`), so the Studio can save while a provider is slow.

A refused login (AuthError) is asked once in a pass: the posts behind it are not read, and one line says how many. The
others are read. A TRANSPORT failure is a log line and nothing else: a failed Zernio poll leaves its post byte-identical.
`fanops resolve <id> published --url` stays the manual route for a post the backend never surfaces. Nothing reaches here
while publishing is off (gated upstream)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from fanops.accounts import load_accounts_safe
from fanops.caption_compose import caption_shown
from fanops.config import Config
from fanops.errors import AuthError, NoStatusBackendError, YouTubeApiError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import ErrorKind, Platform, Post, PostState, is_real_submission_id
from fanops.post.metrics.zernio_read import ZernioStatusClient, zernio_list_posts
from fanops.post.publish_archive import _archive_published
from fanops.post.publish_errors import channel_of, log_refused, refusal_before
from fanops.post.zernio import ZERNIO_ERRORS
from fanops.reconcile_mirror import (
    _RECONCILABLE,
    GetStatus,
    _default_get_status,
    _reconcilable_routing,
    _reconcile_reads,
)
from fanops.runner import run_each
from fanops.schedule import give_slots
from fanops.text import safe_public_url
from fanops.timeutil import iso_z, parse_iso, schedule_utc

# XC-1: a `submitting` post still un-resolvable this long after its claim is a crash-stranded CLAIM
# (post/run.py marks submitting + persists BEFORE the network; a mid-network crash leaves it here, and
# publish_due never re-drives a non-`queued` post). Escalate it to needs_reconcile, where the operator sees it,
# instead of a perpetual in-flight-submit. 6h covers any real slow submit; 24h is unambiguous.
# This is the ONE remaining age-driven write, and it is a state MOVE between two non-re-queueable states —
# it decides nothing about whether the post is live. There is no longer any age at which the system declares
# a post lost: waiting is not failing, and a post the backend has not resolved is LATE, never terminal.
_SUBMITTING_ESCALATE_AFTER = timedelta(hours=24)
# Sprint 4: submitting with no submission_id cannot be polled — park needs_reconcile after grace (H02).
_SUBMITTING_HEAL_AFTER = timedelta(minutes=15)
# The platforms whose own post id lands in Post.media_id at promotion: Instagram's media id (Zernio's platformPostId,
# by which it also reads stats for posts it did not publish) and YouTube's video id.
_MEDIA_ID_PLATFORMS = frozenset({Platform.instagram, Platform.youtube})


@dataclass
class Reads:
    """What the providers said in one pass, all of it read before the ledger's lock is taken."""

    under: dict[str, str | None] = field(default_factory=dict)  # post -> the submission id it stood under
    said: dict[str, dict[str, Any]] = field(default_factory=dict)  # submission id -> its state
    found: dict[str, tuple[str, str]] = field(default_factory=dict)  # post that lost its id -> Zernio's id, its link
    unasked: set[str] = field(default_factory=set)  # posts nobody could be asked about; why is in the log
    refused: dict[str, AuthError] = field(default_factory=dict)  # login -> what its provider said
    waiting: Counter[str] = field(default_factory=Counter)  # login -> the posts behind it


def _tiktok_url_confirmed(
    cfg: Config, post, url: str | None, sub: str | None, reported_username: str | None, *, get=None
) -> bool:
    """Real submission_id + safe url + tiktok_permalink_verdict '' (proven). Any other reason parks.

    oembed_no_author is not proven. The verdict fetches GET /analytics?postId= itself when the
    oEmbed author is missing; a status body is never passed as analytics_body."""
    ok = safe_public_url(url)
    if not (ok and is_real_submission_id(sub)):
        return False
    if not (reported_username or "").strip():
        return False
    try:
        from fanops.post.metrics.zernio_read import tiktok_permalink_verdict

        reason = tiktok_permalink_verdict(
            cfg, url, reported_username, get=get, account_id=post.account_id, submission_id=sub
        )
        if reason == "":
            return True
        get_logger(cfg)("reconcile", post.id, "unverified_identity_parked", reason=reason)
        return False
    except ZERNIO_ERRORS as exc:
        get_logger(cfg)("reconcile", post.id, "tiktok_verify_error", err=str(exc)[:120])
        return False


_BURNT_KEY_PARK = "zernio idempotency_key_reused:"  # the 422 park's reason before it was publish's key_burnt verdict


def _rearm_burnt_keys(led: Ledger, log) -> None:
    """Re-arm the rows parked on a 422 `idempotency_key_reused` before that answer became publish's key_burnt verdict.
    The 422 created nothing and burnt the key, the same fact as a vendor-confirmed failure, but a park is never
    re-sent and has no submission id to poll, so nothing ever moved it. Bump the generation and mark it
    failed/transient, as reconcile's `failed` write does: the daemon re-queue sends it as a new create under a new
    key, bounded by its _DAEMON_TRANSIENT_MAX cap."""
    for post in list(led.posts.values()):
        if (
            post.state is PostState.needs_reconcile
            and not is_real_submission_id(post.submission_id)
            and (post.error_reason or "").startswith(_BURNT_KEY_PARK)
        ):
            gen = post.send_generation + 1
            led.posts[post.id] = post.model_copy(update={"send_generation": gen})
            led.set_post_state(
                post.id,
                PostState.failed,
                error_kind=ErrorKind.transient,
                error_reason="reconciled: idempotency key burnt (422 idempotency_key_reused)",
            )
            log("reconcile", post.id, "rearmed_burnt_key", send_generation=gen)


def _verified_candidate_publish(cfg: Config, post, candidate_id: str, body: dict) -> tuple[bool, str | None]:
    """Published on this integration. The URL is the body's permalink; liveness runs on that URL."""
    if post.platform is not Platform.tiktok:
        return False, None
    from fanops.post.metrics.zernio_read import (
        _ZERNIO_STATE_MAP,
        _extract_zernio_state,
        zernio_reported_tiktok_username,
    )
    from fanops.post.zernio import _extract_zernio_permalink

    status = _ZERNIO_STATE_MAP.get(_extract_zernio_state(body).strip().lower(), "")
    if status != "published":
        return False, None
    reported = zernio_reported_tiktok_username(body, post.account_id)
    if not reported:
        return False, None
    captured = safe_public_url(_extract_zernio_permalink(body))
    if not captured:
        return False, None
    if not _tiktok_url_confirmed(cfg, post, captured, candidate_id, reported):
        return False, None
    return True, captured


def _zernio_parsed_caption(row: dict) -> str | None:
    """`content` on nodes Zernio row parsers already walk. None when that field is absent.

    The wire caption is `content` (`build_zernio_payload`). Permalink/state parsers descend
    `post`/`data`/`result` and platform rows; they do not read another caption key. A search
    hit with no `content` on those nodes is not this post."""
    if not isinstance(row, dict):
        return None
    from fanops.post.metrics.zernio_read import _zernio_platform_rows

    nodes: list[dict] = [row]
    for wrap in ("post", "data", "result"):
        nested = row.get(wrap)
        if isinstance(nested, dict):
            nodes.append(nested)
    nodes.extend(_zernio_platform_rows(row))
    for node in nodes:
        v = node.get("content")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _search_row_is_this_post(row: dict, posted: str) -> bool:
    got = _zernio_parsed_caption(row)
    want = (posted or "").strip()
    return bool(want) and got is not None and got.strip() == want


def _submission_held_by_other(led: Ledger, post_id: str, sid: str) -> bool:
    """True when a different ledger post already stores this vendor id as submission_id."""
    sid = (sid or "").strip()
    if not sid:
        return True
    for other in led.posts.values():
        if other.id == post_id:
            continue
        if (getattr(other, "submission_id", None) or "").strip() == sid:
            return True
    return False


def _promote_bound_publish(
    cfg: Config,
    led: Ledger,
    post,
    log,
    now: datetime,
    *,
    captured_url: str,
    new_sub: str,
    release_id: str | None = None,
) -> bool:
    """Shared published promotion. False — and no write — when another post holds `new_sub`."""
    if _submission_held_by_other(led, post.id, new_sub):
        return False
    upd = {
        "public_url": captured_url,
        "submission_id": new_sub,
        "reconcile_candidate_id": None,
        "ig_confirm_failopen_count": 0,
    }
    if post.platform in _MEDIA_ID_PLATFORMS and release_id:
        upd["media_id"] = release_id
    if not (post.published_at or "").strip():
        upd["published_at"] = iso_z(now)
    led.posts[post.id] = post.model_copy(update=upd)
    led.set_post_state(post.id, PostState.published, error_reason=None)
    _archive_published(cfg, led, led.posts[post.id])
    log("reconcile", post.id, "published", auto_bind=True)
    return True


def _named_duplicate(cfg: Config, led: Ledger, post: Post) -> tuple[str, str] | None:
    """The post that Zernio named when it refused this one as a duplicate, once it is read and is this post: Zernio's id
    for it, and its link."""
    named = (post.reconcile_candidate_id or "").strip()
    if post.platform is not Platform.tiktok or is_real_submission_id(post.submission_id) or not named:
        return None
    log = get_logger(cfg)
    try:
        body = ZernioStatusClient(cfg).fetch_body(named)
    except ZERNIO_ERRORS as exc:
        log("reconcile", post.id, "auto_bind_fetch_failed", err=str(exc)[:120])
        return None
    if _search_row_is_this_post(body, caption_shown(cfg, led, post)):
        ok, link = _verified_candidate_publish(cfg, post, named, body)
        if ok and link:
            log("reconcile", post.id, "auto_bind_ok", sub=named)
            return named, link
    log("reconcile", post.id, "auto_bind_rejected", candidate=named)
    return None


def lost_submission(cfg: Config, post_id: str) -> str | None:
    """Zernio's id of a post that lost it, if Zernio named the post as the duplicate of this one. It asks Zernio, so it is
    called before the ledger's lock is taken."""
    led = Ledger.load(cfg)
    post = led.posts.get(post_id)
    named = _named_duplicate(cfg, led, post) if post else None
    return named[0] if named else None


def record_published(
    cfg: Config, led: Ledger, post_id: str, url: str, *, submission_id: str | None = None, media_id: str | None = None
) -> None:
    """The post is live at `url`: the operator says so. It keeps a provider's id, given here or its own, and else has none:
    under a birth token nobody can be asked for anything."""
    p = led.posts[post_id]
    led.posts[post_id] = p.model_copy(
        update={
            "public_url": url,
            "submission_id": next((s for s in (submission_id, p.submission_id) if is_real_submission_id(s)), None),
            "media_id": media_id or p.media_id,
            "published_at": (p.published_at or "").strip() or iso_z(cfg.host.now()),
            "reconcile_candidate_id": None,
            "ig_confirm_failopen_count": 0,
        }
    )
    led.set_post_state(post_id, PostState.published)
    _archive_published(cfg, led, led.posts[post_id])


def apply_published_resolve(
    cfg: Config, led: Ledger, post_id: str, *, url: str, submission_id: str | None = None
) -> tuple[bool, str]:
    """Mark a post published with metrics-trackable fields. A TikTok post needs Zernio's id: the one given, else its own."""
    p = led.posts[post_id]
    url = (url or "").strip()
    sid = (submission_id or "").strip() or None
    p.public_url = url
    if p.platform is not Platform.tiktok:
        record_published(cfg, led, post_id, url, submission_id=sid)
        return True, ""
    if sid and not is_real_submission_id(sid):
        return False, "submission_id must be a real backend id, not a fanops_ birth token"
    if not sid and not is_real_submission_id(p.submission_id):
        return False, (
            "cannot mark published without a trackable backend id — "
            "reconcile auto-bind will retry when the duplicate candidate verifies"
        )
    record_published(cfg, led, post_id, url, submission_id=sid)
    return True, ""


_VENDOR_LOOKUP_MAX_PAGES = 3
_VENDOR_LOOKUP_PAGE_SIZE = 50


def _vendor_lookup_date_window(post) -> tuple[str | None, str | None]:
    """The last send ± 1 day, else scheduled_time, else created_at — ISO dates for Zernio's list fromDate/toDate."""
    raw = (post.submission_started_at or post.scheduled_time or post.created_at or "").strip()
    if not raw:
        return None, None
    try:
        dt = parse_iso(raw)
    except (ValueError, TypeError, AttributeError):
        return None, None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt - timedelta(days=1)).date().isoformat(), (dt + timedelta(days=1)).date().isoformat()


def _zernio_list_row_id(row: dict) -> str | None:
    for k in ("_id", "id", "postSubmissionId", "submissionId"):
        v = row.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _zernio_row_matches_url(row: dict, want_url: str) -> bool:
    from fanops.post.metrics.zernio_read import _zernio_platform_rows

    want = safe_public_url(want_url)
    if not want:
        return False
    for plat in _zernio_platform_rows(row):
        for k in ("platformPostUrl", "permalink", "postUrl", "publicUrl", "url", "shareUrl"):
            got = safe_public_url(plat.get(k))
            if got and got == want:
                return True
    return False


def _published_rows(cfg: Config, account_id: str, posts: list[Post]) -> list[dict]:
    """What Zernio published on one account in the days around the sends of `posts`, three pages at most."""
    days = [day for post in posts for day in _vendor_lookup_date_window(post) if day]
    if not days:
        return []
    rows: list[dict] = []
    cursor = None
    for _page in range(_VENDOR_LOOKUP_MAX_PAGES):
        page, pagination = zernio_list_posts(
            cfg,
            account_id=account_id,
            date_from=min(days),
            date_to=max(days),
            cursor=cursor,
            limit=_VENDOR_LOOKUP_PAGE_SIZE,
        )
        rows += page
        cursor = pagination.get("nextCursor") if pagination.get("hasMore") else None
        if not cursor:
            break
    return rows


def _find_among(cfg: Config, led: Ledger, post: Post, rows: list[dict], reads: Reads) -> tuple[str, str] | None:
    """The one row that is this post, read and checked: Zernio's id for it, and its link. It has the post's link, or
    exactly the text the post was sent with."""
    log = get_logger(cfg)
    sent = caption_shown(cfg, led, post)
    ids = {
        row_id
        for row in rows
        if (row_id := _zernio_list_row_id(row))
        and (_zernio_row_matches_url(row, post.public_url or "") or _search_row_is_this_post(row, sent))
    }
    if len(ids) > 1:
        log("reconcile", post.id, "vendor_lookup_ambiguous", count=len(ids))
    if len(ids) != 1:
        return None
    sid = ids.pop()
    try:
        body = ZernioStatusClient(cfg).fetch_body(sid)
    except ZERNIO_ERRORS as exc:
        if isinstance(exc, AuthError):
            raise
        log("reconcile", post.id, "vendor_lookup_fetch_failed", err=str(exc)[:120])
        reads.unasked.add(post.id)
        return None
    ok, link = _verified_candidate_publish(cfg, post, sid, body)
    if ok and link:
        log("reconcile", post.id, "vendor_lookup_ok", sub=sid)
        return sid, link
    log("reconcile", post.id, "vendor_lookup_rejected", sid=sid)
    return None


def _lost_its_id(post: Post, now: datetime) -> bool:
    """A TikTok post that went out without Zernio's id coming back, so that only Zernio's list can tell it. A post whose
    outcome is open is looked for until it goes out again, any other one for a day after its send."""
    if post.platform is not Platform.tiktok or is_real_submission_id(post.submission_id) or not post.account_id.strip():
        return False
    if post.state in _RECONCILABLE:
        return True
    closed = post.state in (PostState.failed, PostState.published, PostState.analyzed)
    return closed and bool(post.submission_started_at) and not _past_escalate(post, now)


def _find_lost(cfg: Config, led: Ledger, posts: list[Post], reads: Reads) -> None:
    """Look for the posts that lost their id: at the duplicate Zernio named, else in what Zernio published on their account.
    That is one list per account, shared by all its posts, without the rows that another post of ours holds."""
    held = {p.submission_id for p in led.posts.values()}
    by_account: dict[str, list[Post]] = {}
    for post in posts:
        by_account.setdefault(post.account_id.strip(), []).append(post)

    def search(waiting: list[Post]) -> None:
        if (refusal := refusal_before(reads.refused, "zernio", waiting[0])) is not None:
            raise refusal
        for post in waiting:
            if (named := _named_duplicate(cfg, led, post)) is not None:
                reads.found[post.id] = named
        if unnamed := [post for post in waiting if post.id not in reads.found]:
            listed = _published_rows(cfg, waiting[0].account_id.strip(), unnamed)
            rows = [row for row in listed if _zernio_list_row_id(row) not in held]
            for post in unnamed:
                if (hit := _find_among(cfg, led, post, rows, reads)) is not None:
                    reads.found[post.id] = hit
        matched = sum(post.id in reads.found for post in waiting)
        get_logger(cfg)("reconcile", channel_of(waiting[0]), "lookup", posts=len(waiting), matched=matched)

    def failed(waiting: list[Post], exc: Exception) -> None:
        _not_asked(cfg, reads, waiting, channel_of(waiting[0]), exc)

    run_each(by_account.values(), search, failed)


def _not_asked(cfg: Config, reads: Reads, posts: list[Post], unit: str, exc: Exception) -> None:
    """Nobody could be asked about these posts. A refused login has one line for all the posts behind it, which
    `read_providers` writes; every other failure is logged here."""
    reads.unasked.update(post.id for post in posts)
    if isinstance(exc, AuthError):
        reads.refused[exc.login] = exc
        reads.waiting[exc.login] += len(posts)
        return
    log, err = get_logger(cfg), f"{type(exc).__name__}: {exc}"[:200]
    if isinstance(exc, (*ZERNIO_ERRORS, YouTubeApiError, NoStatusBackendError)):
        log("reconcile", unit, "poll-error", err=err)
    else:
        log("reconcile", unit, "poll_crashed", level="error", err=err)


def _reported_tiktok_username(info: dict, post) -> str | None:
    """Username for post.account_id. A tiktokAccounts row with that accountId wins.

    A row whose accountId is some other integration is not this post. Rows with no accountId
    are not a disambiguation — get_status still puts the sole-row name in tiktokUsername."""
    acct = str(getattr(post, "account_id", "") or "").strip()
    accounts = info.get("tiktokAccounts")
    if isinstance(accounts, list) and acct:
        saw_other = False
        for row in accounts:
            if not isinstance(row, dict):
                continue
            row_id = str(row.get("accountId") or "").strip()
            if row_id == acct:
                name = row.get("username")
                return name.strip() if isinstance(name, str) and name.strip() else None
            if row_id:
                saw_other = True
        if saw_other:  # other integrations listed; ours is not
            return None
    name = info.get("tiktokUsername")
    return name.strip() if isinstance(name, str) and name.strip() else None


def _capture_publish_fields(info: dict, post) -> tuple[str | None, str | None, str | None, str | None]:
    """Shared published-row capture: (captured_url, reported_username, new_sub, release_id)."""
    real = next(
        (info[k] for k in ("postSubmissionId", "id", "submissionId") if is_real_submission_id(info.get(k))), None
    )
    new_sub = real or (post.submission_id if is_real_submission_id(post.submission_id) else None)
    captured_url = safe_public_url(info.get("publicUrl")) or post.public_url
    reported_username = _reported_tiktok_username(info, post)
    _rid = info.get("releaseId")
    _rid = _rid.strip() if isinstance(_rid, str) and _rid.strip() else None
    return captured_url, reported_username, new_sub, _rid


def _enrich_poll_liveness(cfg: Config, post, info: dict) -> None:
    """Pre-compute liveness verdicts during the lock-free poll (network allowed). Mutates `info` with a
    `liveness` dict the apply path reads without further network I/O."""
    from fanops.models import Platform as _Plat

    captured_url, reported_username, new_sub, _rid = _capture_publish_fields(info, post)
    if not (captured_url or "").strip() and post.platform is _Plat.tiktok:
        try:
            from fanops.post.metrics.zernio_read import zernio_analytics_url_and_username

            _u, _un = zernio_analytics_url_and_username(cfg, post.submission_id, post.account_id)
            captured_url = _u or captured_url
            reported_username = reported_username or _un
        except ZERNIO_ERRORS as exc:
            get_logger(cfg)("reconcile", post.id, "tiktok_analytics_fallback_error", err=str(exc)[:120])
    liv: dict = {
        "captured_url": captured_url,
        "reported_username": reported_username,
        "new_sub": new_sub,
        "release_id": _rid,
    }
    if not (captured_url or "").strip():
        liv["published_no_url"] = True
        info["liveness"] = liv
        return
    liv["published_no_url"] = False
    if post.platform is _Plat.tiktok:
        liv["tiktok_ok"] = _tiktok_url_confirmed(cfg, post, captured_url, new_sub, reported_username)
    info["liveness"] = liv


def _parked_age(post, now: datetime):
    """now - the last send of a parked post; None when the row does not say when (-> no write, never a false alarm).
    The send is `submission_started_at`, stamped by every claim; a row from before that stamp has only its slot. The
    slot is not the send: Publish now sends a post weeks ahead of its slot, or days after it."""
    sent = schedule_utc(post.submission_started_at or post.scheduled_time)
    return None if sent is None else now - sent


def _apply_age_terminal(post, now) -> dict | None:
    """Age ladder as a PURE FUNCTION OF (state, age, token provenance). Two rungs, unpollable close first.

    It consults NEITHER this pass's observation NOR error_reason — a raising poll `continue`d before
    ever reaching it, and a stale `error_reason` used to suppress the visit from pass one. Token
    provenance (fake vs real) IS consulted: a birth token will never answer, a real backend id still
    can. reconcile is the SOLE reader of `submitting` (publish_due iterates `queued` only), so if it
    cannot move a post out of the in-flight-submit lane, nothing can.

    Returns {"update": <model_copy update>, "log": <event>} to apply+log, or None when the post is
    not past the deadline:

      not-real token + age > _SUBMITTING_ESCALATE_AFTER (24h) + inflight
          (submitting/submitted)
          -> needs_reconcile, never failed: Studio recover re-arms a failed row of
             kind unknown (or no kind) by clearing submission_id into a second
             create. error_kind is cleared to None so the park carries no failure
             kind. The birth token stays. A birth token cannot be polled.
             This function does not rewrite an already-parked needs_reconcile
             row (the search for its id comes first). reconcile_posts then remints
             one past this window, or rejects it when can_promote is false —
             needs_reconcile is what the in-flight strip lists.

      remaining (real-id) submitting + age > _SUBMITTING_ESCALATE_AFTER
          -> needs_reconcile (still observed, never re-queueable)

    The deleted give-up rung that age-failed a REAL backend id stays deleted: waiting is not failing
    when the backend can still answer."""
    age = _parked_age(post, now)
    if age is None:
        return None  # no measurable deadline -> never a false escalation
    hrs = int(age.total_seconds() // 3600)
    real = is_real_submission_id(getattr(post, "submission_id", None))
    if (not real) and age > _SUBMITTING_ESCALATE_AFTER and post.state in (PostState.submitting, PostState.submitted):
        return {
            "update": {
                "state": PostState.needs_reconcile,
                "error_kind": None,
                "error_reason": (f"unpollable fanops_* after {hrs}h: GET 400 Invalid post ID; remint maybe-sent")[:400],
            },
            "log": "closed: unpollable->needs_reconcile",
        }
    if post.state is PostState.submitting and age > _SUBMITTING_ESCALATE_AFTER:
        return {
            "update": {
                "state": PostState.needs_reconcile,
                "error_reason": (
                    f"escalated submitting->needs_reconcile after {hrs}h: real sid unresolved; remint maybe-sent"
                ),
            },
            "log": "escalated: submitting->needs_reconcile",
        }
    return None


# inflight_watch lists only needs_reconcile / submitting / submitted. rejected is absent from
# that set. _requeue_rate_limited_for_daemon reads failed + rate_limit only, so it will not send
# a rejected row. One reason each: the next pass does not visit rejected, so it is not rewritten.
_BIRTH_NOT_PROMOTABLE = "no vendor id past escalate window: lineage cannot promote"
_MISSING_URL_PARK = (
    "publish_missing_url_at_reconcile: backend reports published but no valid "
    "https url captured (M2 safe_public_url rejected it); re-polling next pass"
)
_MISSING_URL_TERMINAL = "publish_missing_url_terminal: backend reports published but no valid https url"
# Written by _publish_one when the accept has no safe_public_url. Not a birth token.
_AWAITING_PERMALINK_PREFIX = "submitted_awaiting_permalink:"
_PERMALINK_KEYS = ("publicUrl", "releaseURL", "platformPostUrl", "permalink", "postUrl", "shareUrl")


def _past_escalate(post, now) -> bool:
    age = _parked_age(post, now)
    return age is not None and age > _SUBMITTING_ESCALATE_AFTER


def _permalink_on_status(info) -> str | None:
    """https permalink already on the status body. Never invented."""
    if not isinstance(info, dict):
        return None
    for key in _PERMALINK_KEYS:
        url = safe_public_url(info.get(key))
        if url:
            return url
    liv = info.get("liveness")
    if isinstance(liv, dict):
        url = safe_public_url(liv.get("captured_url"))
        if url:
            return url
    rows = info.get("platforms")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key in _PERMALINK_KEYS:
                url = safe_public_url(row.get(key))
                if url:
                    return url
    return None


def _awaiting_permalink_unresolved(post, info, now) -> bool:
    """Accept parked needs_reconcile with no https yet. A permalink on the post or on this
    observation stays for the published branch to capture. Past the escalate window, with
    neither, the row is the missing-url terminal — once, not a rewrite every pass."""
    if post.state is not PostState.needs_reconcile:
        return False
    if not (post.error_reason or "").startswith(_AWAITING_PERMALINK_PREFIX):
        return False
    if safe_public_url(post.public_url):
        return False
    if _permalink_on_status(info):
        return False
    return _past_escalate(post, now)


def _close_missing_url(led: Ledger, post, now, log) -> None:
    """Backend says published and no https permalink survived safe_public_url.
    Inside the age window the row stays needs_reconcile. Past it, one terminal reason on
    rejected so the in-flight strip does not list it again."""
    if _past_escalate(post, now):
        if post.state is PostState.rejected and post.error_reason == _MISSING_URL_TERMINAL:
            return
        led.set_post_state(post.id, PostState.rejected, error_reason=_MISSING_URL_TERMINAL, error_kind=None)
        log("reconcile", post.id, "published_no_url_terminal")
        return
    led.set_post_state(post.id, PostState.needs_reconcile, error_reason=_MISSING_URL_PARK)
    log("reconcile", post.id, "published_no_url_parked")


def _drop_unpromotable_birth(led: Ledger, post, log) -> None:
    """Aged post with no vendor id whose lineage cannot move forward. Not a second send."""
    if is_real_submission_id(post.submission_id):
        return
    led.set_post_state(post.id, PostState.rejected, error_reason=_BIRTH_NOT_PROMOTABLE, error_kind=None)
    log("reconcile", post.id, "closed: no vendor id, not promotable")


def _remint_birth_tokens(led: Ledger, cfg: Config, ids: list[str], now: datetime, log) -> None:
    """Queue aged posts with no vendor id (a birth token, or none at all) again, each on a new slot. A real
    submission_id is never queued. The birth token is kept; no vendor id is invented."""
    posts = []
    for pid in ids:
        cur = led.posts.get(pid)
        if cur is None or cur.state is not PostState.needs_reconcile:
            continue
        if is_real_submission_id(cur.submission_id):
            log("reconcile", pid, "left: real vendor id, not reminted")
            continue
        if not led.can_promote(cur):
            _drop_unpromotable_birth(led, cur, log)
            continue
        posts.append(cur)
    give_slots(cfg, led, posts, now=now, by="retry")
    for cur in posts:
        led.set_post_state(cur.id, PostState.queued, error_reason=None, error_kind=None)
        log("reconcile", cur.id, "reminted: no vendor id -> queued")


# ---- REST-gate quarantine sentinel (publish-verify at the transition) ---------------------------------

# Prefix on error_reason marking a TikTok post the REST gate refused to let rest in a terminal-positive
# state (published/analyzed) because its LIVENESS is NOT confirmed — no live-verifiable url (oEmbed author
# != reported username) / no real submission_id. IG rests on the backend's confirmation only (no Graph gate).
# It is now the ONLY prefix reconcile writes to error_reason. A TikTok post carrying it is QUARANTINED to
# needs_reconcile: reconcile_posts refuses to re-promote it while still unconfirmed.
_UNVERIFIED_PREFIX = "unverified:"
_UNVERIFIED_TIKTOK = (
    _UNVERIFIED_PREFIX + " TikTok post not live-verified — needs a real backend "
    "submission_id AND a public_url proven live for this handle (oEmbed author==handle). "
    "Backend reported published but the URL/id could not be confirmed; parked, not rested."
)


def heal_stranded_submitting(cfg: Config, *, now: datetime | None = None) -> int:
    """Crash-stranded `submitting` posts with no submission_id -> `needs_reconcile` after a grace window.
    Nothing was pollable; publish_due never re-drives submitting. Returns count healed."""
    now = now or cfg.host.now()
    healed = 0
    reason = "healed: submitting->needs_reconcile (no submission_id — ambiguous live; reconcile by hand)"
    with Ledger.transaction(cfg) as led:
        for p in list(led.posts.values()):
            if p.state is not PostState.submitting:
                continue
            if (p.submission_id or "").strip():
                continue
            age = _parked_age(p, now)
            if age is None or age < _SUBMITTING_HEAL_AFTER:
                continue
            led.set_post_state(p.id, PostState.needs_reconcile, error_reason=reason)
            healed += 1
            get_logger(cfg)("reconcile", p.id, "healed: submitting->needs_reconcile", reason="no_submission_id")
    return healed


def read_states(cfg: Config, led: Ledger, posts: list[Post], poll: GetStatus, reads: Reads) -> None:
    """Ask each post's provider for the state of its submission. A refused login is asked once: the posts behind it are
    not read."""
    provider_of = _reconcilable_routing(cfg, led)

    def read(post: Post) -> None:
        sid = str(post.submission_id)
        if (refusal := refusal_before(reads.refused, provider_of.get(sid, ""), post)) is not None:
            raise refusal
        info = poll(sid) or {}
        if (info.get("status") or "").lower() == "published":
            _enrich_poll_liveness(cfg, post, info)
        reads.said[sid] = info

    run_each(posts, read, lambda post, exc: _not_asked(cfg, reads, [post], post.id, exc))


def read_providers(cfg: Config, led: Ledger) -> Reads:
    """Ask the providers what became of the posts that went out: the state of each submission, and Zernio's list for the
    posts that lost their id. `led` is a snapshot, and nobody holds the ledger's lock."""
    now = cfg.host.now()
    accounts, _ = load_accounts_safe(cfg)
    visited, polled = _reconcile_reads(cfg, led, get_logger(cfg))
    lost = [
        p
        for p in led.posts.values()
        if _lost_its_id(p, now) and accounts.effective_provider(p.account, p.platform) == "zernio"
    ]
    reads = Reads(under={p.id: p.submission_id for p in (*visited, *polled, *lost)})
    read_states(cfg, led, polled, _default_get_status(cfg, led), reads)
    _find_lost(cfg, led, lost, reads)
    for login, refusal in reads.refused.items():
        log_refused(cfg, "reconcile", refusal, reads.waiting[login])
    return reads


def reconcile_due(cfg: Config) -> dict[str, Any]:
    """One reconcile pass. Every provider is asked first, while others may write the ledger; one transaction then applies
    what was said (`reconcile_posts`). Returns the resolved counts, and under `auth_refused` each refused login with what
    its provider said."""
    healed = heal_stranded_submitting(cfg)
    reads = read_providers(cfg, Ledger.load(cfg))
    with Ledger.transaction(cfg) as led:
        reconcile_posts(led, cfg, reads)
        return {
            "needs_reconcile": len(led.posts_in_state(PostState.needs_reconcile)),
            "published": len(led.posts_in_state(PostState.published)),
            "healed_submitting": healed,
            "auth_refused": {login: str(refusal) for login, refusal in reads.refused.items()},
        }


def reconcile_posts(led: Ledger, cfg: Config, reads: Reads, *, now: datetime | None = None) -> Ledger:
    """Apply what a pass has read, under the ledger's lock. It asks nobody. A post that changed hands since it was read is
    left for the next pass."""
    now = now or cfg.host.now()
    log = get_logger(cfg)
    for post_id, (sid, link) in reads.found.items():
        lost = led.posts.get(post_id)
        if lost is None or not _lost_its_id(lost, now):
            continue
        if not _promote_bound_publish(cfg, led, lost, log, now, captured_url=link, new_sub=sid):
            log("reconcile", post_id, "vendor_lookup_rejected", sid=sid)
    _rearm_burnt_keys(led, log)
    remint_ids: list[str] = []

    def aged(post: Post) -> bool:
        """The move that the age of the last send alone decides."""
        if (term := _apply_age_terminal(post, now)) is None:
            return False
        led.posts[post.id] = post.model_copy(update=term["update"])
        log("reconcile", post.id, term["log"])
        return True

    def settle(post: Post) -> None:
        if post.id not in reads.under:
            return  # its channel has no provider, which is in the log, or it went out after the reads
        if reads.under[post.id] != post.submission_id:
            log("reconcile", post.id, "skipped: stale poll (submission_id changed)")
            return  # M04: post mutated between read and apply — skip cached row
        if post.id in reads.unasked:
            # A failed question is NOT evidence about the post, which may be live: it buys no state, and no prose in
            # error_reason, which three substring parsers read. The age rule never asked anybody, so it still holds.
            aged(post)
            return
        if not is_real_submission_id(post.submission_id):
            if aged(post):
                return
            if post.state is PostState.needs_reconcile and _past_escalate(post, now):
                # A real vendor id never reaches this branch. Keep the birth token; do not invent one.
                if led.can_promote(post):
                    remint_ids.append(post.id)
                else:
                    _drop_unpromotable_birth(led, post, log)
            else:
                why = "client token is not a backend id" if post.submission_id else "no submission_id"
                log("reconcile", post.id, f"skipped: {why}")
            return
        info = reads.said.get(str(post.submission_id), {})  # none for an id left from Postiz: Zernio does not know it
        status = (info.get("status") or "").lower()
        if status == "published":
            liv = info["liveness"]
            if liv["published_no_url"]:
                _close_missing_url(led, post, now, log)
                return
            captured_url, new_sub, _rid = liv["captured_url"], liv["new_sub"], liv["release_id"]
            if post.platform is Platform.tiktok and not liv.get("tiktok_ok"):
                if _u := safe_public_url(captured_url):
                    post = post.model_copy(update={"public_url": _u})
                    led.posts[post.id] = post
                led.set_post_state(post.id, PostState.needs_reconcile, error_reason=_UNVERIFIED_TIKTOK)
                log("reconcile", post.id, "unverified_identity_parked")
                return
            upd = {
                "public_url": captured_url,
                # Report 11 §5 (I-7): the identity question is now SETTLED — this row's OWN submission_id
                # polled `published` and passed the platform liveness gate above, on evidence that never
                # touched the candidate. Spent evidence must not outlive the ambiguity it described, or a
                # resolved row keeps showing the operator an unverified pointer to some other post.
                "reconcile_candidate_id": None,
                "ig_confirm_failopen_count": 0,
            }
            if post.platform in _MEDIA_ID_PLATFORMS and _rid:
                upd["media_id"] = _rid  # MOL-112: the platform's own post id, no feed match required
            if not (post.published_at or "").strip():
                upd["published_at"] = iso_z(now)  # mirror _publish_one: reconcile-only promote must carry a ship stamp
            if new_sub:
                upd["submission_id"] = new_sub
            led.posts[post.id] = post.model_copy(update=upd)
            # ledger.set_post_state clears failure latches on published (MOL-781)
            led.set_post_state(post.id, PostState.published)
            if new_sub is None:  # published but still no real id -> attribution can't bind
                log("reconcile", post.id, "published_no_real_id")  # first-class: a logged outcome, not silence
            _archive_published(cfg, led, led.posts[post.id])  # CULM-Q3: archive includes reconcile-recovered posts
            log("reconcile", post.id, "published")
        elif status == "failed":
            if post.state in (PostState.failed, PostState.error):
                log("reconcile", post.id, "left: still failed")
                return
            # Report 11 §5 (I-7): a `failed` poll of THIS row's OWN submission_id does NOT disprove a
            # reconcile_candidate_id. They name DIFFERENT objects — the candidate is the record Zernio said
            # it already holds when it rejected us as a duplicate (409), and we never polled it (deliberately:
            # polling it and adopting its result is the misattribution this design exists to prevent). So its
            # disposition is untouched by this answer. Downgrading to `failed` would make the row RE-QUEUEABLE
            # (_requeue_transient_failed_for_daemon reads posts_in_state(failed)) and licence a re-POST while a
            # possibly-live duplicate stands — the exact double-post R-3 was about. Hold needs_reconcile until
            # an operator identity decision; the candidate stays EVIDENCE and never becomes submission_id.
            cand = (getattr(post, "reconcile_candidate_id", None) or "").strip()
            if cand:
                led.set_post_state(
                    post.id,
                    PostState.needs_reconcile,
                    error_reason=(
                        f"reconciled: this row's own submission reports failed "
                        f"({str(info.get('errorMessage', 'no detail'))[:100]}), but an UNVERIFIED duplicate "
                        f"candidate={cand} remains unchecked — held for an operator identity decision, NOT "
                        f"re-queueable (report 11 §5)"
                    )[:400],
                )
                log("reconcile", post.id, "failed_held_unverified_candidate", candidate=cand)
                return
            reason = f"reconciled: poster reports failed ({info.get('errorMessage', 'no detail')})"
            # The vendor confirmed THIS create failed, which burns its Idempotency-Key: the next send is a new create
            # under a new key (zernio._request_name), never the dead key, which answers 422 to the recomposed body.
            gen = post.send_generation + 1
            if post.platform is Platform.tiktok:
                led.posts[post.id] = post.model_copy(update={"submission_id": None, "send_generation": gen})
                led.set_post_state(post.id, PostState.failed, error_kind=ErrorKind.transient, error_reason=reason)
            else:
                led.posts[post.id] = post.model_copy(update={"send_generation": gen})
                led.set_post_state(
                    post.id,
                    PostState.failed,
                    error_kind=info.get("errorKind") or ErrorKind.unknown,
                    error_reason=reason,
                )
            log("reconcile", post.id, "failed", err=reason[:120])
        else:
            # in-progress / scheduled / unknown.
            if post.state in (PostState.failed, PostState.error):
                if status == "scheduled":
                    led.set_post_state(post.id, PostState.queued, error_reason=None, error_kind=None)
                    log("reconcile", post.id, "requeued: vendor recovered to QUEUE")
                    return
                log("reconcile", post.id, f"left: {status or 'unknown'}")
                return
            # Pending: the observation did not RESOLVE the post. Age-escalate submitting only.
            # Aged submitted_awaiting_permalink with no https uses the missing-url terminal.
            # A birth token never reaches here. A poll error never reaches here.
            if aged(post):
                return
            if _awaiting_permalink_unresolved(post, info, now):
                _close_missing_url(led, post, now, log)
                return
            log("reconcile", post.id, f"left: {status or 'unknown'}")

    def crashed(post: Post, exc: Exception) -> None:
        log("reconcile", post.id, "apply_crashed", level="error", err=f"{type(exc).__name__}: {exc}"[:200])

    run_each(
        [
            p
            for p in led.posts.values()
            if p.state in _RECONCILABLE
            or (
                p.platform is Platform.tiktok and p.state is PostState.failed and is_real_submission_id(p.submission_id)
            )
        ],
        settle,
        crashed,
    )
    _remint_birth_tokens(led, cfg, remint_ids, now, log)
    return led


def report_terminals(led: Ledger, now: datetime | None = None) -> list[dict]:
    """REPORT-ONLY: for every reconcilable post, what the (state, age) escalation WOULD write THIS pass —
    consulting the SAME `_apply_age_terminal` the live pass uses, but WRITING NOTHING.

    A row names `post_id`, `state`, `event`, `would_set_state` and `reason`. An empty list means it would write nothing."""
    now = now or datetime.now(UTC)
    out: list[dict] = []
    for post in led.posts.values():
        if post.state not in _RECONCILABLE:
            continue
        term = _apply_age_terminal(post, now)
        if term is None:
            continue
        upd = term["update"]
        new_state = upd["state"].value if upd.get("state") is not None else post.state.value
        out.append(
            {
                "post_id": post.id,
                "state": post.state.value,
                "event": term["log"],
                "would_set_state": new_state,
                "reason": upd.get("error_reason", ""),
            }
        )
    return out
