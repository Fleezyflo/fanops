"""Send the posts whose time has come (`publish_due`), or the one that the operator sends now (`publish_post`).

Each post takes three steps: `_claim` marks it `submitting` in the ledger, `_Attempt` uploads and sends it without
the ledger's lock, and `_finalize` writes down what came of it. A crash in between leaves a post that is
`submitting`, which `reconcile` follows up and nobody sends again."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import NamedTuple, TypedDict

import requests

from fanops.accounts import Accounts, settle_accounts
from fanops.caption_compose import HOOK_UNBURNED, send_decision, send_hold
from fanops.config import Config
from fanops.errors import AuthError, ErrorKind, ZernioApiError, redact
from fanops.launchd import backlog_grace_s
from fanops.ledger import Ledger
from fanops.log import get_logger, state
from fanops.models import Post, PostState, is_real_submission_id
from fanops.pipeline_run import paused, paused_path
from fanops.post.compress import media_path_for_post, upload_cap_bytes
from fanops.post.media import ensure_clip_media, media_cache_hit
from fanops.post.providers import Poster, get_poster, get_provider, is_direct
from fanops.post.publish_archive import archive_published
from fanops.post.publish_errors import channel_of, is_transient_publish_error, log_refused, refusal_before
from fanops.post.publish_requeue import requeue_failed_posts
from fanops.runner import run_each
from fanops.schedule import give_slots
from fanops.tag_line import TAGS_INCOMPLETE, load_reads
from fanops.text import safe_public_url
from fanops.timeutil import (
    aware_utc,
    is_scheduled_due,
    iso_z,
)
from fanops.timeutil import (
    parse_iso as _parse,
)

_PUBLISH_TRANSIENT_MAX = 3  # how often one attempt repeats what may pass

# What an attempt may write into the ledger: what a provider sets on its snapshot, and what is set here. Everything else
# that changed meanwhile stays as the others left it. `account_id` is among them, because a post records the id that it
# was sent under.
_NET_POST_FIELDS = (
    "state",
    "submission_id",
    "error_reason",
    "error_kind",
    "public_url",
    "media_urls",
    "published_at",
    "account_id",
    "reconcile_candidate_id",
    "media_id",
    "send_generation",
)


def _resolve_publish_account_id(accounts: Accounts, post: Post, *, cfg: Config | None = None) -> str | None:
    """The channel's current id at its provider: Go-Live may have connected it anew since the post was made. None when
    it has none, which the log says. Then the id on the post counts."""
    try:
        return accounts.resolve_account_id(post.account, post.platform)
    except KeyError as e:
        if cfg is not None:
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
        cap = upload_cap_bytes(cfg, post, backend)
        post.media_urls = [ensure_clip_media(led, cfg, post.parent_id, backend, cap=cap)]
        return
    # The poster uploads the file itself. Nothing is cached: the Clip's media_url belongs to the hosted backend.
    path = media_path_for_post(cfg, led, post)
    if path is None:
        raise ValueError(f"{post.platform.value} post {post.id} has no video file to upload")
    post.media_urls = [get_provider(backend).upload(cfg, path)]


def _missing_integration_id(account_id: str | None, post: Post) -> bool:
    """The channel has no id at its provider: the post would go to no account."""
    return not ((account_id or post.account_id or "").strip())


def _unclaim_no_integration(cfg: Config, post_id: str, post: Post, *, unclaim: bool) -> None:
    """Say so in the log. `unclaim`: the post was claimed already and goes back into the queue."""
    if unclaim:
        with Ledger.transaction(cfg) as led2:
            p2 = led2.posts.get(post_id)
            if p2 is not None and p2.state is PostState.submitting:
                led2.set_post_state(post_id, PostState.queued)
    get_logger(cfg)("publish", post_id, "no_integration_id", account=post.account, platform=post.platform.value)


def _note_queued_skip(cfg: Config, post: Post, reason: str, kind: ErrorKind | None = None) -> None:
    """Write on a due post why it stays in the queue."""
    if (post.error_reason, post.error_kind) == (reason, kind):
        return
    with Ledger.transaction(cfg) as led:
        p = led.posts.get(post.id)
        if p is not None and p.state is PostState.queued:
            led.set_post_state(post.id, PostState.queued, error_reason=reason, error_kind=kind)


def _claim(
    cfg: Config,
    post_id: str,
    backend: str,
    *,
    accounts: Accounts,
    tally: Counter[str],
    due_cutoff: datetime | None,
) -> _Claim | None:
    """Take the post for this attempt, in one transaction: it is decided under the lock, and `submitting` is on disk before
    anything goes out, so a crash never sends it a second time (reconcile finds out what became of it). None leaves it
    where it is, with the reason on it and in `tally`."""
    log = get_logger(cfg)
    with Ledger.transaction(cfg) as led:
        post = led.posts.get(post_id)
        if post is None or post.state is not PostState.queued:
            return None  # another one took it
        if due_cutoff is not None and not is_scheduled_due(post.scheduled_time, due_cutoff):
            return None  # it got a later time since the pass looked
        if not led.can_promote(post):
            log("publish", post_id, "skipped_retired_lineage", account=post.account)
            return None
        # Reconcile resolves what is `submitting`, and only on a channel whose provider is ready. A post claimed on
        # another one would never leave that state.
        if accounts.channel_provider_if_ready(post.account, post.platform) is None:
            log("publish", post_id, "skip_not_live_ready", account=post.account, platform=post.platform.value)
            reason = f"publish skipped: {backend} channel not live-ready (provider credentials missing)"
            led.set_post_state(post_id, PostState.queued, error_reason=reason)
            tally["not_live_ready"] += 1
            return None
        # It went out before, so it never goes out again under its own id. Posting the clip again is a new post
        # (`repost_post`).
        if is_real_submission_id(post.submission_id):
            log("publish", post_id, "skip_resubmit_existing_id", sub=post.submission_id)
            reason = (
                f"publish skipped: already submitted as {post.submission_id} — never re-sent; reconcile resolves it"
            )
            led.set_post_state(post_id, PostState.queued, error_reason=reason)
            tally["skip_resubmit_existing_id"] += 1
            return None
        # The text is decided here, from fresh reads, and the provider sends exactly `sent_content`.
        decision = send_decision(cfg, led, post, now=due_cutoff)
        if decision.reason is not None:
            kind = _hold_kind(decision.reason)
            log("publish", post_id, kind, account=post.account, platform=post.platform.value, reason=decision.reason)
            if post.error_reason != decision.reason:
                led.set_post_state(post_id, PostState.queued, error_reason=decision.reason)
            tally[kind] += 1
            return None
        post.sent_content = decision.text
        claim = _Claim(get_poster(cfg, backend), post.submission_started_at)  # a refusal here leaves it queued
        # The day this attempt counts for in the account's daily limit. A state alone names no day.
        post.submission_started_at = iso_z(cfg.host.now())
        # A reason from its wait in the queue says nothing about this attempt.
        led.set_post_state(post_id, PostState.submitting, error_reason=None)
        return claim


class _Claim(NamedTuple):
    """What the claim hands on: who sends, and when the attempt before this one was."""

    poster: Poster
    last: str | None


@dataclass
class _Attempt:
    """A claimed post on its way out, without the lock. `led` is a snapshot the poster writes on. Of it only
    `_NET_POST_FIELDS` of the post and the address of the clip's file go into the ledger (`_finalize`)."""

    cfg: Config
    led: Ledger
    post_id: str
    backend: str
    poster: Poster
    tally: Counter[str]
    tries: int = 0
    refusal: AuthError | None = None

    @property
    def post(self) -> Post:
        return self.led.posts[self.post_id]

    def note(self, exc: Exception) -> None:
        err = f"{type(exc).__name__}: {redact(str(exc), self.cfg.settings.ZERNIO_API_KEY)}"
        get_logger(self.cfg)("publish", self.post_id, "send_error", level="warning", attempt=self.tries, err=err)

    def hand_over(self, post: Post) -> None:
        """Upload the file and send the post, a few times when what fails can pass."""
        host, delay = self.cfg.host, 0.5
        while True:
            self.tries += 1
            try:
                _ensure_media(self.led, self.cfg, post, self.backend)
                self.led = self.poster.publish(self.led, self.post_id)
                return
            except (requests.RequestException, RuntimeError) as exc:
                if self.tries == _PUBLISH_TRANSIENT_MAX or not is_transient_publish_error(exc):
                    raise
                self.note(exc)
                host.sleep(delay + host.jitter(0, delay * 0.5))
                delay = min(delay * 2, 8.0)

    def send(self, post: Post) -> None:
        try:
            self.hand_over(post)
        except AuthError as exc:  # nothing went out. Its caller logs it, once for every post behind that login
            self.refusal = exc
            self.led.set_post_state(self.post_id, PostState.queued, error_reason=str(exc), error_kind=ErrorKind.auth)
            return
        post = self.post
        if post.state is not PostState.submitted:
            return  # the poster decided (needs_reconcile/failed)
        # Published only on a real https permalink (`safe_public_url`). A create usually answers without one: the post
        # stays `submitted`, and reconcile asks the provider for the link.
        post.public_url = safe_public_url(post.public_url)
        if post.public_url:
            post.published_at = iso_z(self.cfg.host.now())
            self.led.set_post_state(self.post_id, PostState.published)
            return
        log = get_logger(self.cfg)
        log("publish", self.post_id, "sent", provider=self.backend, submission_id=post.submission_id)

    def failed(self, _post: Post, exc: Exception) -> None:
        self.note(exc)
        post = self.post
        if post.state is PostState.needs_reconcile:
            return  # it may be live, and `failed` would send it again
        red = redact(str(exc), self.cfg.settings.ZERNIO_API_KEY)
        if not is_transient_publish_error(exc):
            kind = ErrorKind.bad_payload if isinstance(exc, ValueError) else ErrorKind.unknown
            if isinstance(exc, ZernioApiError) and exc.kind:
                kind = exc.kind
            reason = "publish failed: " + red
            self.led.set_post_state(self.post_id, PostState.failed, error_kind=kind, error_reason=reason)
        elif is_real_submission_id(post.submission_id):
            reason = "publish transient error (retries exhausted): " + red
            self.led.set_post_state(self.post_id, PostState.needs_reconcile, error_reason=reason)
        else:
            reason = "publish deferred: " + red
            self.led.set_post_state(self.post_id, PostState.queued, error_kind=None, error_reason=reason)
            if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
                self.tally["vendor_unreachable"] = 1


def _still_to_send(cfg: Config, led: Ledger, post_id: str, account_id: str | None, tally: Counter[str]) -> Post | None:
    """The claimed post as it stands when it goes out, with the channel's current id. None when somebody changed it since
    the claim."""
    log = get_logger(cfg)
    post = led.posts.get(post_id)
    if post is None or post.state is not PostState.submitting:
        return None
    if account_id and account_id != post.account_id:  # the channel was connected anew since the post was made
        log("publish", post_id, "account_id_refreshed", was=post.account_id, new=account_id)
        post.account_id = account_id
    if _missing_integration_id(None, post):
        _unclaim_no_integration(cfg, post_id, post, unclaim=True)
        tally["no_integration_id"] += 1
        return None
    if is_real_submission_id(post.submission_id):  # it stays `submitting`, and reconcile asks about that id
        log("publish", post_id, "skip_resubmit_existing_id", sub=post.submission_id)
        tally["skip_resubmit_existing_id"] += 1
        return None
    return post


def _finalize(cfg: Config, attempt: _Attempt, last_claim: str | None) -> None:
    """Write what came of the attempt into the ledger, as it is now: the attempt's own fields and the clip's address,
    nothing else of its snapshot. A post that left `submitting` meanwhile is somebody else's by now."""
    sent = attempt.post
    net = {f: getattr(sent, f) for f in _NET_POST_FIELDS}
    clip = attempt.led.clips.get(sent.parent_id)
    address = clip.media_url if clip is not None else None
    with Ledger.transaction(cfg) as led:
        post = led.posts.get(attempt.post_id)
        if post is None:
            return
        if post.state is PostState.submitting:
            # An unchanged id is not written, so that a channel connected anew meanwhile keeps its new one.
            update = {f: v for f, v in net.items() if not (f == "account_id" and v == post.account_id)}
            if attempt.refusal is not None:  # nothing went out, so it is not one of the account's sends of the day
                update["submission_started_at"] = last_claim
            led.posts[attempt.post_id] = post.model_copy(update=update)
        kept = led.clips.get(post.parent_id)
        if (
            kept is not None
            and address
            and media_cache_hit(address, attempt.backend)
            and not (kept.media_url and media_cache_hit(kept.media_url, attempt.backend))
        ):
            kept.media_url = address  # one upload per clip


def _publish_one(
    cfg: Config,
    post_id: str,
    backend: str,
    *,
    accounts: Accounts,
    account_id: str | None,
    tally: Counter[str] | None = None,
    due_cutoff: datetime | None = None,
) -> str | AuthError | None:
    """Publish ONE post: `_claim` it, send it without the ledger's lock (`_Attempt`), and write down what came of it
    (`_finalize`).

    A failure marks this post alone. A refused login (AuthError) took nothing: the post goes back to `queued` with the
    refusal on it. Returns the post's state after this attempt, the refusal when its login was refused, None when the post
    was not claimable; `tally` then counts why."""
    tally = Counter() if tally is None else tally
    pre = Ledger.load(cfg).posts.get(post_id)
    if pre is not None and pre.state is PostState.queued and _missing_integration_id(account_id, pre):
        _unclaim_no_integration(cfg, post_id, pre, unclaim=False)
        _note_queued_skip(cfg, pre, f"publish skipped: no {backend} integration id for this channel")
        tally["no_integration_id"] += 1
        return None
    claim = _claim(cfg, post_id, backend, accounts=accounts, tally=tally, due_cutoff=due_cutoff)
    if claim is None:
        return None
    led = Ledger.load(cfg)
    post = _still_to_send(cfg, led, post_id, account_id, tally)
    if post is None:
        return None
    attempt = _Attempt(cfg, led, post_id, backend, claim.poster, tally)
    run_each([post], attempt.send, attempt.failed)
    _finalize(cfg, attempt, claim.last)
    if attempt.post.state is PostState.published:
        archive_published(cfg, attempt.led, attempt.post)  # after the ledger, so that it can never undo the publish
    return attempt.refusal or attempt.post.state.value


def _due_or_fail(cfg: Config, post: Post, cutoff: datetime) -> bool:
    """Whether the post's time has come. A time without a zone is UTC, and one that cannot be read fails the post."""
    if not post.scheduled_time:
        # `approve_post` lets no post through without one. Should there be one all the same, it is not sent.
        get_logger(cfg)(
            "publish", post.id, "timeless_queued_parked", account=post.account, platform=post.platform.value
        )
        return False
    if aware_utc(post.scheduled_time) is None:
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
    return is_scheduled_due(post.scheduled_time, cutoff)


def _past_publish_grace(post: Post, cutoff: datetime, grace_s: int) -> bool:
    """Whether the post is later than a pump at work can explain (`launchd.backlog_grace_s`)."""
    dt = aware_utc(post.scheduled_time)
    if dt is None:
        return False
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=UTC)
    return (cutoff - dt).total_seconds() > grace_s


def _reslot_past_grace(cfg: Config, posts: list[Post], *, now: datetime) -> None:
    """Give the late posts a new slot. After this pass has sent the others, so that the new slots keep their distance to
    those sends and count them for the day."""
    if not posts:
        return
    with Ledger.transaction(cfg) as led:
        still = [p for post in posts if (p := led.posts.get(post.id)) is not None and p.state is PostState.queued]
        give_slots(cfg, led, still, now=now, by="overdue")


def _hold_kind(reason: str) -> str:
    """The first word of a hold's reason (`hook_unburned`, `tags_incomplete`), by which it is logged and counted."""
    return reason.split(":", 1)[0]


def _hold_due_sends(cfg: Config, led: Ledger, accounts: Accounts, due: list[Post], *, now: datetime) -> dict[str, str]:
    """The due posts that `send_hold` holds back, each with its reason, which is written on the post. Asked before the
    late posts get new slots, so that a held one keeps its slot.

    A post that cannot go out for another reason (no provider, no id there, sent before) is left to `_claim`, which
    writes that reason."""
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
    held: dict[str, str] = {}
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


class Sent(TypedDict, total=False):
    """What came of the due posts: `paused` or `not_live` alone, else how many went which way."""

    paused: bool
    not_live: bool
    due: int
    published: int
    no_provider: int
    no_integration_id: int
    skipped_existing_id: int
    not_live_ready: int
    skipped_retired_lineage: int
    respread: int
    hook_unburned: int
    tags_incomplete: int
    auth_refused: dict[str, str]  # each refused login with what its provider said


def _due_posts(cfg: Config, led: Ledger, cutoff: datetime, account: str | None, batch_id: str | None) -> list[Post]:
    """The queued posts whose time has come, of one account or one batch when the pass is for that. A post that is
    `submitting` is not among them: reconcile finds out what became of it, and sending it again could put it up twice."""
    return [
        post
        for post in led.posts_in_state(PostState.queued)
        if _due_or_fail(cfg, post, cutoff)
        and account in (None, "", post.account)
        and batch_id in (None, "", post.batch_id)
    ]


def _past_grace(cfg: Config, accounts: Accounts, due: list[Post], cutoff: datetime) -> list[Post]:
    """The due posts that are too late to go out now: they get a new slot, so that a pump that was down does not send its
    whole backlog in one pass. A post without a provider is not a send, and keeps its reason.

    What waits behind a refused login is late because of it. One post of that channel goes out all the same, unless
    another is due just now: it finds out whether the login is accepted again."""
    grace_s = backlog_grace_s(cfg)
    late = {
        p.id: p
        for p in due
        if _past_publish_grace(p, cutoff, grace_s) and accounts.effective_provider(p.account, p.platform)
    }
    trying = {channel_of(p) for p in due if p.id not in late}
    for post in [p for p in late.values() if p.error_kind is ErrorKind.auth]:
        if channel_of(post) not in trying:
            trying.add(channel_of(post))
            del late[post.id]
    return list(late.values())


@dataclass
class _Pass:
    """One pass over the due posts, and what it has found out on the way."""

    cfg: Config
    accounts: Accounts
    cutoff: datetime
    counts: Counter[str] = field(default_factory=Counter[str])
    tripped: set[str] = field(default_factory=set[str])  # providers that could not be reached
    refused: dict[str, AuthError] = field(default_factory=dict[str, AuthError])  # login -> what its provider said
    waiting: Counter[str] = field(default_factory=Counter[str])  # login -> posts behind it
    respread: list[Post] = field(default_factory=list[Post])
    unprovided: Counter[tuple[str, str]] = field(default_factory=Counter[tuple[str, str]])  # channel -> its due posts

    def offer(self, post: Post, *, late: bool) -> None:
        """Send one due post, or write on it why it stays."""
        cfg = self.cfg
        provider = self.accounts.effective_provider(post.account, post.platform)
        if provider is None:
            self.unprovided[post.account, post.platform.value] += 1
            _note_queued_skip(cfg, post, "publish skipped: live, but this channel has no provider")
            return
        if (refusal := refusal_before(self.refused, provider, post)) is not None:
            self.waiting[refusal.login] += 1
            _note_queued_skip(cfg, post, str(refusal), ErrorKind.auth)
            return
        if late:
            self.respread.append(post)
            return
        account_id = _resolve_publish_account_id(self.accounts, post, cfg=cfg)
        if provider in self.tripped:
            log = get_logger(cfg)
            log("publish", post.id, "skip_unreachable_circuit", account=post.account, platform=post.platform.value)
            reason = f"publish skipped: {provider} unreachable earlier this pass — retried next pass"
            _note_queued_skip(cfg, post, reason)
            return
        tally: Counter[str] = Counter()
        outcome = _publish_one(
            cfg, post.id, provider, accounts=self.accounts, account_id=account_id, tally=tally, due_cutoff=self.cutoff
        )
        if isinstance(outcome, AuthError):
            self.refused[outcome.login] = outcome
            self.waiting[outcome.login] += 1
        elif outcome == PostState.published.value:
            self.counts["published"] += 1
        if tally["vendor_unreachable"]:
            self.tripped.add(provider)
        self.counts += tally

    def log_what_stays(self) -> None:
        """One line for each channel without a provider, and for each refused login."""
        for (handle, platform), n in self.unprovided.items():
            state(self.cfg, "publish", f"{handle}/{platform}", "no_provider", posts=n)
        for login, refusal in self.refused.items():
            log_refused(self.cfg, "publish", refusal, self.waiting[login])


def publish_due(
    cfg: Config, *, now: str | None = None, account: str | None = None, batch_id: str | None = None
) -> Sent:
    """Send every queued post whose time has come, each through `_publish_one`. Returns how many went which way.

    What stays, stays `queued` with its reason: a post of a clip that was dropped, one that `send_hold` holds, one on a
    channel without a provider. A post past the doctor's grace gets a new slot and is not sent on this pass; the slots
    are given after the sends, so that they keep the gap and the daily limit to them.
    A refused login stops the posts behind it only: Zernio's key all of Zernio's, a connected account its own channel's.
    They stay due with the refusal on them, one line names the login, and `auth_refused` in the summary holds it. On the
    next pass one of them goes first, and when it is accepted the others get new slots.
    While the operator pause is on (`fanops pause`) it claims, uploads and sends nothing: one `publish paused` line and
    {"paused": True}. The same while publishing is off: one `publish not_live` line with the number of due posts, and
    {"not_live": True}."""
    if paused(cfg):
        get_logger(cfg)("publish", "-", "paused", marker=str(paused_path(cfg)))
        return {"paused": True}
    cutoff = _parse(now) if now else cfg.host.now()
    if not cfg.settings.FANOPS_LIVE:
        queued = Ledger.load(cfg).posts_in_state(PostState.queued)
        state(cfg, "publish", "-", "not_live", due=sum(is_scheduled_due(p.scheduled_time, cutoff) for p in queued))
        return {"not_live": True}
    accounts = Accounts.load(cfg)
    requeue_failed_posts(cfg)
    led = Ledger.load(cfg)
    queue = _due_posts(cfg, led, cutoff, account, batch_id)
    stranded = {p.id for p in queue if not led.can_promote(p)}
    for post in queue:
        if post.id in stranded:
            get_logger(cfg)("publish", post.id, "skipped_retired_lineage", account=post.account)
    queue = [p for p in queue if p.id not in stranded]
    held = _hold_due_sends(cfg, led, accounts, queue, now=cutoff)
    queue = [p for p in queue if p.id not in held]
    late = _past_grace(cfg, accounts, queue, cutoff)
    over = {p.id for p in late}
    due = [p for p in queue if p.id not in over]
    this = _Pass(cfg, accounts, cutoff, counts=Counter(_hold_kind(reason) for reason in held.values()))
    for post in due:
        this.offer(post, late=False)
    for post in late:
        this.offer(post, late=True)
    this.log_what_stays()
    _reslot_past_grace(cfg, this.respread, now=cutoff)
    return {
        "due": len(due),
        "published": this.counts["published"],
        "no_provider": this.unprovided.total(),
        "no_integration_id": this.counts["no_integration_id"],
        "skipped_existing_id": this.counts["skip_resubmit_existing_id"],
        "not_live_ready": this.counts["not_live_ready"],
        "skipped_retired_lineage": len(stranded),
        "respread": len(this.respread),
        "auth_refused": {login: str(refusal) for login, refusal in this.refused.items()},
        "hook_unburned": this.counts[HOOK_UNBURNED],
        "tags_incomplete": this.counts[TAGS_INCOMPLETE],
    }


def publish_post(cfg: Config, post_id: str) -> str | AuthError | None:
    """Send one queued post now, whatever its time: the operator's Publish now. Returns the state that it ends in, or
    the refusal when its login was refused, and then it is queued again. None when nothing was sent, because there is
    no such queued post, the operator has paused publishing, or publishing is off. The log says which."""
    if paused(cfg):
        get_logger(cfg)("publish", post_id, "paused", marker=str(paused_path(cfg)))
        return None
    if not cfg.settings.FANOPS_LIVE:
        get_logger(cfg)("publish", post_id, "not_live")
        return None
    settle_accounts(cfg)
    post = Ledger.load(cfg).posts.get(post_id)
    if post is None:
        return None
    accounts = Accounts.load(cfg)
    provider = accounts.effective_provider(post.account, post.platform)
    if provider is None:
        get_logger(cfg)("publish", post_id, "no_provider", account=post.account, platform=post.platform.value)
        return None
    outcome = _publish_one(
        cfg,
        post_id,
        provider,
        accounts=accounts,
        account_id=_resolve_publish_account_id(accounts, post, cfg=cfg),
    )
    if isinstance(outcome, AuthError):
        log_refused(cfg, "publish", outcome, waiting=1)
    return outcome
