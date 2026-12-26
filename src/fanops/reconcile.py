"""Find out what became of the posts that went out.

A post whose outcome is open (`submitting`, `submitted`, `needs_reconcile`) is asked about at its provider, by the
provider's own id. So is a TikTok post that `failed`, because Zernio may still publish one later. What an answer
does:

- published: the post is `published`, with its link and the platform's id and time. A TikTok link counts only when
  TikTok itself shows that the video is this account's. A post without a link waits for it.
- failed: an open post is `failed`. One that Zernio had called a duplicate of another waits for the operator instead.
- scheduled: a TikTok post that had failed is `queued` again under the id it has.
- anything else: only its age moves it (`_apply_age_terminal`).

No answer makes a post that may be live ready to be sent again: the clip would go up twice. A post whose provider
says nothing is late, not failed, and how late it is gets worked out when somebody looks.

A post without a provider's id (a crash, or a send without an answer) cannot be asked about. Each pass looks for it
among what Zernio published on its account. A day after its last send, still not found, it goes out once more
(`_remint_birth_tokens`).

Every question to a provider is asked before the ledger's lock is taken (`read_providers`), and one transaction
applies the answers (`reconcile_posts`), so the Studio can save while a provider is slow. A refused login is asked
once in a pass, and one line says how many posts wait behind it. A question that fails changes nothing. For a post
that no provider ever finds there is `fanops resolve <id> published --url <link>`."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import NamedTuple, TypedDict

from fanops.accounts import load_accounts_safe
from fanops.caption_compose import caption_shown
from fanops.config import Config
from fanops.errors import AuthError, ErrorKind, NoStatusBackendError, YouTubeApiError
from fanops.ledger import Ledger
from fanops.log import Logger, get_logger
from fanops.models import Platform, Post, PostState, PostStatus, is_real_submission_id
from fanops.post.metrics.zernio_read import (
    ZERNIO_STATE_MAP,
    ZernioStatusClient,
    extract_zernio_state,
    tiktok_permalink_verdict,
    zernio_analytics_url_and_username,
    zernio_list_posts,
    zernio_published_at,
    zernio_reported_tiktok_username,
)
from fanops.post.publish_archive import archive_published
from fanops.post.publish_errors import channel_of, log_refused, refusal_before
from fanops.post.zernio import WRAPS, ZERNIO_ERRORS, extract_zernio_permalink, next_cursor, zernio_platform_rows
from fanops.reconcile_mirror import (
    RECONCILABLE,
    GetStatus,
    default_get_status,
    reconcilable_routing,
    reconcile_reads,
)
from fanops.runner import run_each
from fanops.schedule import give_slots
from fanops.shapes import Object, as_object
from fanops.text import safe_public_url
from fanops.timeutil import aware_utc, iso_z, parse_iso

# A post still without an outcome this long after its send waits as `needs_reconcile`, where the operator sees it.
# Neither state is ever sent again, so this decides nothing about whether it is live.
_SUBMITTING_ESCALATE_AFTER = timedelta(hours=24)
# And one without any id after this long, since nobody can be asked about it.
_SUBMITTING_HEAL_AFTER = timedelta(minutes=15)
# Here the platform's own id is kept as `Post.media_id`: Instagram's media id, by which Zernio also counts posts that it
# did not publish, and YouTube's video id.
_MEDIA_ID_PLATFORMS = frozenset({Platform.instagram, Platform.youtube})


class Link(NamedTuple):
    """Where a post that its provider calls published can be seen."""

    url: str | None
    proven: bool  # TikTok itself says whose video it is; on any other platform the provider's word is enough
    platform_id: str | None  # the platform's own id of the post


@dataclass
class Reads:
    """What the providers said in one pass, all of it read before the ledger's lock is taken."""

    under: dict[str, str | None] = field(default_factory=dict)  # post -> the submission id it stood under
    said: dict[str, PostStatus] = field(default_factory=dict)  # submission id -> its state
    links: dict[str, Link] = field(default_factory=dict)  # submission id of a published post -> its link
    # A post that lost its id -> Zernio's id for it, its link, and when it went out.
    found: dict[str, tuple[str, str, str | None]] = field(default_factory=dict)
    unasked: set[str] = field(default_factory=set)  # posts nobody could be asked about; why is in the log
    refused: dict[str, AuthError] = field(default_factory=dict)  # login -> what its provider said
    waiting: Counter[str] = field(default_factory=Counter)  # login -> the posts behind it


def _tiktok_url_confirmed(
    cfg: Config, post: Post, url: str | None, sub: str | None, reported_username: str | None
) -> bool:
    """Whether TikTok shows that the video at this link is this account's. A reason against it is logged."""
    ok = safe_public_url(url)
    if not (ok and is_real_submission_id(sub)):
        return False
    if not (reported_username or "").strip():
        return False
    try:
        reason = tiktok_permalink_verdict(cfg, url, reported_username, account_id=post.account_id, submission_id=sub)
        if reason == "":
            return True
        get_logger(cfg)("reconcile", post.id, "unverified_identity_parked", reason=reason)
        return False
    except ZERNIO_ERRORS as exc:
        get_logger(cfg)("reconcile", post.id, "tiktok_verify_error", err=str(exc)[:120])
        return False


def _verified_candidate_publish(
    cfg: Config, post: Post, candidate_id: str, body: Object
) -> tuple[str, str | None] | None:
    """The link of a post published on this integration, proven live, and when it went out."""
    if post.platform is not Platform.tiktok:
        return None
    status = ZERNIO_STATE_MAP.get(extract_zernio_state(body).strip().lower(), "")
    if status != "published":
        return None
    reported = zernio_reported_tiktok_username(body, post.account_id)
    captured = safe_public_url(extract_zernio_permalink(body))
    if not reported or not captured or not _tiktok_url_confirmed(cfg, post, captured, candidate_id, reported):
        return None
    return captured, zernio_published_at(body)


def _zernio_parsed_caption(row: Object) -> str | None:
    """The text a post was sent with: `content` (`build_zernio_payload`), in the row, in what it wraps, or in one of its
    platform rows. No other field holds it, and a row without it is not this post."""
    nodes = (row, *(as_object(row.get(wrap)) for wrap in WRAPS), *zernio_platform_rows(row))
    texts = (node.get("content") for node in nodes)
    return next((text.strip() for text in texts if isinstance(text, str) and text.strip()), None)


def _search_row_is_this_post(row: Object, posted: str) -> bool:
    return bool(posted.strip()) and _zernio_parsed_caption(row) == posted.strip()


def _submission_held_by_other(led: Ledger, post_id: str, sid: str) -> bool:
    """Whether another post of ours stands under this id."""
    return any(p.submission_id == sid for p in led.posts.values() if p.id != post_id)


def _went_out(post: Post, said: str | None, now: datetime) -> tuple[str, str]:
    """When a post went out, and who says so: the platform, else the clock."""
    if (at := aware_utc(said)) is not None:
        return iso_z(at), "vendor"
    return (post.published_at or "").strip() or iso_z(now), "clock"


def _promote_bound_publish(
    cfg: Config,
    led: Ledger,
    post: Post,
    log: Logger,
    now: datetime,
    *,
    captured_url: str,
    new_sub: str,
    said_at: str | None = None,
    release_id: str | None = None,
) -> bool:
    """The post is live under an id that it did not know: it takes the id and is published. False, and nothing changes,
    when another post of ours has that id."""
    if _submission_held_by_other(led, post.id, new_sub):
        return False
    published_at, by = _went_out(post, said_at, now)
    upd: Object = {
        "public_url": captured_url,
        "published_at": published_at,
        "submission_id": new_sub,
        "reconcile_candidate_id": None,
    }
    if post.platform in _MEDIA_ID_PLATFORMS and release_id:
        upd["media_id"] = release_id
    led.posts[post.id] = post.model_copy(update=upd)
    led.set_post_state(post.id, PostState.published, error_reason=None)
    archive_published(cfg, led, led.posts[post.id])
    log("reconcile", post.id, "published", at=by, auto_bind=True)
    return True


def _named_duplicate(cfg: Config, led: Ledger, post: Post) -> tuple[str, str, str | None] | None:
    """The post that Zernio named when it refused this one as a duplicate, once it is read and is this post: Zernio's id
    for it, its link, and when it went out."""
    named = (post.reconcile_candidate_id or "").strip()
    if post.platform is not Platform.tiktok or is_real_submission_id(post.submission_id) or not named:
        return None
    log = get_logger(cfg)
    try:
        body = ZernioStatusClient(cfg).fetch_body(named)
    except ZERNIO_ERRORS as exc:
        log("reconcile", post.id, "auto_bind_fetch_failed", err=str(exc)[:120])
        return None
    if (
        _search_row_is_this_post(body, caption_shown(cfg, led, post))
        and (live := _verified_candidate_publish(cfg, post, named, body)) is not None
    ):
        log("reconcile", post.id, "auto_bind_ok", sub=named)
        return named, *live
    log("reconcile", post.id, "auto_bind_rejected", candidate=named)
    return None


def lost_submission(cfg: Config, post_id: str) -> str | None:
    """Zernio's id of a post that lost it, if Zernio named the post as the duplicate of this one. It asks Zernio, so it
    is called before the ledger's lock is taken."""
    led = Ledger.load(cfg)
    post = led.posts.get(post_id)
    named = _named_duplicate(cfg, led, post) if post else None
    return named[0] if named else None


def record_published(
    cfg: Config, led: Ledger, post_id: str, url: str, *, submission_id: str | None = None, media_id: str | None = None
) -> None:
    """The post is live at `url`: the operator says so. It keeps a provider's id, given here or its own, and else has
    none: under the token it was made with nobody can be asked for anything."""
    p = led.posts[post_id]
    led.posts[post_id] = p.model_copy(
        update={
            "public_url": url,
            "submission_id": next((s for s in (submission_id, p.submission_id) if is_real_submission_id(s)), None),
            "media_id": media_id or p.media_id,
            "published_at": (p.published_at or "").strip() or iso_z(cfg.host.now()),
            "reconcile_candidate_id": None,
        }
    )
    led.set_post_state(post_id, PostState.published)
    archive_published(cfg, led, led.posts[post_id])


def apply_published_resolve(
    cfg: Config, led: Ledger, post_id: str, *, url: str, submission_id: str | None = None
) -> tuple[bool, str]:
    """Mark a post published so that its numbers can be read. A TikTok post needs Zernio's id for that: the one given,
    else its own."""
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


def _vendor_lookup_date_window(post: Post) -> tuple[str | None, str | None]:
    """The days to look for it in Zernio's list: the one before its last send to the one after. A post that was never
    sent has the days around its slot, or around its making."""
    raw = post.submission_started_at or post.scheduled_time or post.created_at
    if not raw:
        return None, None
    dt = parse_iso(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt - timedelta(days=1)).date().isoformat(), (dt + timedelta(days=1)).date().isoformat()


def _zernio_list_row_id(row: Object) -> str | None:
    ids = (row.get(k) for k in ("_id", "id", "postSubmissionId", "submissionId"))
    return next((v.strip() for v in ids if isinstance(v, str) and v.strip()), None)


def _zernio_row_matches_url(row: Object, want_url: str) -> bool:
    links = ("platformPostUrl", "permalink", "postUrl", "publicUrl", "url", "shareUrl")
    want = safe_public_url(want_url)
    return bool(want) and any(safe_public_url(leg.get(k)) == want for leg in zernio_platform_rows(row) for k in links)


def _published_rows(cfg: Config, account_id: str, posts: list[Post]) -> list[Object]:
    """What Zernio published on one account in the days around the sends of `posts`, three pages at most."""
    days = [day for post in posts for day in _vendor_lookup_date_window(post) if day]
    if not days:
        return []
    rows: list[Object] = []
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
        if (cursor := next_cursor(pagination)) is None:
            break
    return rows


def _find_among(
    cfg: Config, led: Ledger, post: Post, rows: list[Object], reads: Reads
) -> tuple[str, str, str | None] | None:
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
    if (live := _verified_candidate_publish(cfg, post, sid, body)) is not None:
        log("reconcile", post.id, "vendor_lookup_ok", sub=sid)
        return sid, *live
    log("reconcile", post.id, "vendor_lookup_rejected", sid=sid)
    return None


def _lost_its_id(post: Post, now: datetime) -> bool:
    """A TikTok post that went out without Zernio's id coming back, so that only Zernio's list can tell it. A post whose
    outcome is open is looked for until it goes out again, any other one for a day after its send."""
    if post.platform is not Platform.tiktok or is_real_submission_id(post.submission_id) or not post.account_id.strip():
        return False
    if post.state in RECONCILABLE:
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


def _reported_tiktok_username(said: PostStatus, post: Post) -> str | None:
    """The name of the TikTok account that this post went to. A leg that names another account is not this post; one without
    an account says nothing, and then the only name of the post counts."""
    legs = said.get("tiktokAccounts", [])
    ours = next((leg for leg in legs if leg["accountId"] == post.account_id), None)
    if ours is not None:
        return ours["username"]
    return None if any(leg["accountId"] for leg in legs) else said.get("tiktokUsername")


def _link_of(cfg: Config, post: Post, said: PostStatus) -> Link:
    """The link of a post that its provider calls published. It asks the network, so nobody holds the ledger's lock."""
    url = safe_public_url(said.get("publicUrl")) or post.public_url
    username = _reported_tiktok_username(said, post)
    if post.platform is not Platform.tiktok:
        return Link(url, True, said.get("releaseId"))
    if not url:
        try:
            url, counted = zernio_analytics_url_and_username(cfg, str(post.submission_id), post.account_id)
            username = username or counted
        except ZERNIO_ERRORS as exc:
            get_logger(cfg)("reconcile", post.id, "tiktok_analytics_fallback_error", err=str(exc)[:120])
    proven = _tiktok_url_confirmed(cfg, post, url, post.submission_id, username) if url else False
    return Link(url, proven, said.get("releaseId"))


def _parked_age(post: Post, now: datetime) -> timedelta | None:
    """How long ago the post was last sent. None when its row does not say. A row without `submission_started_at` has
    only its slot, which is not the send: Publish now sends a post weeks before it, or days after."""
    sent = aware_utc(post.submission_started_at or post.scheduled_time)
    return None if sent is None else now - sent


def _apply_age_terminal(post: Post, now: datetime) -> tuple[Object, str] | None:
    """What the age of the last send alone decides: a `submitting` or `submitted` post is `needs_reconcile` a day after
    it. Returns the fields to change and the outcome to log, or None when nothing changes.

    It does not matter what this pass heard, so a post whose provider cannot be reached moves too. One without a
    provider's id loses its `error_kind`: with one, Studio's Recover would send it a second time."""
    age = _parked_age(post, now)
    if age is None:
        return None
    hrs = int(age.total_seconds() // 3600)
    real = is_real_submission_id(post.submission_id)
    if (not real) and age > _SUBMITTING_ESCALATE_AFTER and post.state in (PostState.submitting, PostState.submitted):
        reason = f"unpollable fanops_* after {hrs}h: GET 400 Invalid post ID; remint maybe-sent"
        parked: Object = {"state": PostState.needs_reconcile, "error_kind": None, "error_reason": reason}
        return parked, "closed: unpollable->needs_reconcile"
    if post.state in (PostState.submitting, PostState.submitted) and age > _SUBMITTING_ESCALATE_AFTER:
        reason = f"escalated {post.state.value}->needs_reconcile after {hrs}h: real sid unresolved; remint maybe-sent"
        return {"state": PostState.needs_reconcile, "error_reason": reason}, "escalated: ->needs_reconcile"
    return None


# Rejected, because no pass sends or visits such a post again.
_BIRTH_NOT_PROMOTABLE = "no vendor id past escalate window: lineage cannot promote"


def _past_escalate(post: Post, now: datetime) -> bool:
    age = _parked_age(post, now)
    return age is not None and age > _SUBMITTING_ESCALATE_AFTER


def _drop_unpromotable_birth(led: Ledger, post: Post, log: Logger) -> None:
    """A post without a provider's id whose clip is out of use. It does not go out once more."""
    if is_real_submission_id(post.submission_id):
        return
    led.set_post_state(post.id, PostState.rejected, error_reason=_BIRTH_NOT_PROMOTABLE, error_kind=None)
    log("reconcile", post.id, "closed: no vendor id, not promotable")


def _remint_birth_tokens(led: Ledger, cfg: Config, ids: list[str], now: datetime, log: Logger) -> None:
    """Queue the posts again that nobody can ask about, each at a new slot. One with a provider's id is never among
    them."""
    posts: list[Post] = []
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


# How the reason begins of a TikTok post that Zernio calls published, but whose video is not shown to be ours. It waits
# as `needs_reconcile` until that is proven.
_UNVERIFIED_PREFIX = "unverified:"
_UNVERIFIED_TIKTOK = (
    _UNVERIFIED_PREFIX + " TikTok post not live-verified — needs a real backend "
    "submission_id AND a public_url proven live for this handle (oEmbed author==handle). "
    "Backend reported published but the URL/id could not be confirmed; parked, not rested."
)


def heal_stranded_submitting(cfg: Config, *, now: datetime | None = None) -> int:
    """Posts that a crash left as `submitting` without any id: `needs_reconcile`, since nobody can be asked about them.
    Returns how many."""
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
    provider_of = reconcilable_routing(cfg, led)

    def read(post: Post) -> None:
        sid = str(post.submission_id)
        if (refusal := refusal_before(reads.refused, provider_of.get(sid, ""), post)) is not None:
            raise refusal
        reads.said[sid] = said = poll(sid)
        if said["status"] == "published":
            reads.links[sid] = _link_of(cfg, post, said)

    run_each(posts, read, lambda post, exc: _not_asked(cfg, reads, [post], post.id, exc))


def read_providers(cfg: Config, led: Ledger) -> Reads:
    """Ask the providers what became of the posts that went out: the state of each submission, and Zernio's list for the
    posts that lost their id. `led` is a snapshot, and nobody holds the ledger's lock."""
    now = cfg.host.now()
    accounts, _ = load_accounts_safe(cfg)
    visited, polled = reconcile_reads(cfg, led, get_logger(cfg))
    lost = [
        p
        for p in led.posts.values()
        if _lost_its_id(p, now) and accounts.effective_provider(p.account, p.platform) == "zernio"
    ]
    reads = Reads(under={p.id: p.submission_id for p in (*visited, *polled, *lost)})
    read_states(cfg, led, polled, default_get_status(cfg, led), reads)
    _find_lost(cfg, led, lost, reads)
    for login, refusal in reads.refused.items():
        log_refused(cfg, "reconcile", refusal, reads.waiting[login])
    return reads


class Reconciled(TypedDict):
    needs_reconcile: int
    published: int
    healed_submitting: int
    auth_refused: dict[str, str]  # each refused login with what its provider said


def reconcile_due(cfg: Config) -> Reconciled:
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


@dataclass
class _Settling:
    """One pass under the ledger's lock: what the providers said, applied to the posts that are out."""

    cfg: Config
    led: Ledger
    reads: Reads
    now: datetime
    log: Logger
    remint: list[str] = field(default_factory=list[str])  # posts without a real id that go out once more

    def bind_found(self) -> None:
        """The posts that lost their id, and that Zernio's list names."""
        for post_id, (sid, link, said_at) in self.reads.found.items():
            lost = self.led.posts.get(post_id)
            if lost is None or not _lost_its_id(lost, self.now):
                continue
            if not _promote_bound_publish(
                self.cfg, self.led, lost, self.log, self.now, captured_url=link, new_sub=sid, said_at=said_at
            ):
                self.log("reconcile", post_id, "vendor_lookup_rejected", sid=sid)

    def settle(self, post: Post) -> None:
        if post.id not in self.reads.under:
            return  # its channel has no provider, which is in the log, or it went out after the reads
        if self.reads.under[post.id] != post.submission_id:
            self.log("reconcile", post.id, "skipped: stale poll (submission_id changed)")
            return
        if post.id in self.reads.unasked:
            # A failed question says nothing about the post, which may be live: it changes no state, and it writes no
            # error_reason, which three parsers read. The age rule never asked anybody, so it still holds.
            self.aged(post)
            return
        if not is_real_submission_id(post.submission_id):
            self.without_id(post)
            return
        said = self.reads.said[str(post.submission_id)]
        if said["status"] == "published":
            self.published(post, said)
        elif said["status"] == "failed":
            self.failed(post, said)
        else:
            self.pending(post, said["status"])

    def aged(self, post: Post) -> bool:
        """The move that the age of the last send alone decides."""
        if (term := _apply_age_terminal(post, self.now)) is None:
            return False
        update, outcome = term
        self.led.posts[post.id] = post.model_copy(update=update)
        self.log("reconcile", post.id, outcome)
        return True

    def without_id(self, post: Post) -> None:
        """Nobody can be asked about it. When it is old enough it goes out once more, or is dropped with its clip."""
        if self.aged(post):
            return
        if post.state is not PostState.needs_reconcile or not _past_escalate(post, self.now):
            why = "client token is not a backend id" if post.submission_id else "no submission_id"
            self.log("reconcile", post.id, f"skipped: {why}")
        elif self.led.can_promote(post):
            self.remint.append(post.id)
        else:
            _drop_unpromotable_birth(self.led, post, self.log)

    def published(self, post: Post, said: PostStatus) -> None:
        link = self.reads.links[str(post.submission_id)]
        if not link.url:
            if not self.aged(post):
                self.log("reconcile", post.id, "left: published, no link yet")
            return
        if not link.proven:
            if url := safe_public_url(link.url):
                self.led.posts[post.id] = post.model_copy(update={"public_url": url})
            self.led.set_post_state(post.id, PostState.needs_reconcile, error_reason=_UNVERIFIED_TIKTOK)
            self.log("reconcile", post.id, "unverified_identity_parked")
            return
        published_at, by = _went_out(post, said.get("publishedAt"), self.now)
        # The post's own id is proven, so the hint of another one has done its work.
        update: Object = {"public_url": link.url, "published_at": published_at, "reconcile_candidate_id": None}
        if post.platform in _MEDIA_ID_PLATFORMS and link.platform_id:
            update["media_id"] = link.platform_id
        self.led.posts[post.id] = post.model_copy(update=update)
        self.led.set_post_state(post.id, PostState.published)
        archive_published(self.cfg, self.led, self.led.posts[post.id])
        self.log("reconcile", post.id, "published", at=by)

    def failed(self, post: Post, said: PostStatus) -> None:
        if post.state in (PostState.failed, PostState.error):
            self.log("reconcile", post.id, "left: still failed")
            return
        detail = said.get("errorMessage", "no detail")
        # Another post that Zernio named as the same content was never asked about, so it may be live. A failed post can
        # be queued again, and the clip would go up twice: this one waits for the operator instead.
        candidate = (post.reconcile_candidate_id or "").strip()
        if candidate:
            reason = (
                f"reconciled: this row's own submission reports failed ({str(detail)[:100]}), but an UNVERIFIED duplicate "
                f"candidate={candidate} remains unchecked — held for an operator identity decision, NOT "
                f"re-queueable"
            )
            self.led.set_post_state(post.id, PostState.needs_reconcile, error_reason=reason[:400])
            self.log("reconcile", post.id, "failed_held_unverified_candidate", candidate=candidate)
            return
        reason = f"reconciled: poster reports failed ({detail})"
        # A create that failed burns its Idempotency-Key, so the next send is a new one under a new key.
        update: Object = {"send_generation": post.send_generation + 1}
        kind = ErrorKind.unknown
        if post.platform is Platform.tiktok:
            update["submission_id"] = None
            kind = ErrorKind.transient
        self.led.posts[post.id] = post.model_copy(update=update)
        self.led.set_post_state(post.id, PostState.failed, error_kind=kind, error_reason=reason)
        self.log("reconcile", post.id, "failed", err=reason[:120])

    def pending(self, post: Post, status: str) -> None:
        """Not out yet, or an answer nobody knows: only its age moves it."""
        if post.state in (PostState.failed, PostState.error):
            if status == "scheduled":
                self.led.set_post_state(post.id, PostState.queued, error_reason=None, error_kind=None)
                self.log("reconcile", post.id, "requeued: vendor recovered to QUEUE")
                return
        elif self.aged(post):
            return
        self.log("reconcile", post.id, f"left: {status}")

    def crashed(self, post: Post, exc: Exception) -> None:
        self.log("reconcile", post.id, "apply_crashed", level="error", err=f"{type(exc).__name__}: {exc}"[:200])


def reconcile_posts(led: Ledger, cfg: Config, reads: Reads, *, now: datetime | None = None) -> Ledger:
    """Apply what a pass has read, under the ledger's lock. It asks nobody. A post that changed hands since it was read is
    left for the next pass."""
    now = now or cfg.host.now()
    log = get_logger(cfg)
    this = _Settling(cfg, led, reads, now, log)
    this.bind_found()
    out = [
        p
        for p in led.posts.values()
        if p.state in RECONCILABLE
        or (p.platform is Platform.tiktok and p.state is PostState.failed and is_real_submission_id(p.submission_id))
    ]
    run_each(out, this.settle, this.crashed)
    _remint_birth_tokens(led, cfg, this.remint, now, log)
    return led
