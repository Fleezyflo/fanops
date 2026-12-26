# src/fanops/models.py
"""Units (Source→Moment→Clip→Post) + agent-step request/response contracts.
Separate state enums per unit (no shared linear enum). failed (Post) is distinct from
analyzed. Every unit has an `error` state for per-unit quarantine."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Literal, NotRequired, TypedDict, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, SkipValidation, field_serializer, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from fanops.errors import ErrorKind
from fanops.ids import content_id
from fanops.shapes import is_object
from fanops.text import safe_public_url

# Supercut per-span noise floor — a segment shorter than this is noise. Not a clip-length band.
_MIN_MOMENT_S = 0.5


def _validate_segments(segments: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Finite, each ≥ _MIN_MOMENT_S, strictly ascending + non-overlapping (same-source-order rule)."""
    out: list[tuple[float, float]] = []
    prev_end = -math.inf
    for seg in segments:
        s, e = float(seg[0]), float(seg[1])
        if not (math.isfinite(s) and math.isfinite(e)):
            raise ValueError(f"segment timestamps must be finite, got ({s}, {e})")
        if e <= s:
            raise ValueError(f"segment end<=start ({s}->{e})")
        if (e - s) < _MIN_MOMENT_S:
            raise ValueError(f"segment too short ({e - s:.2f}s)")
        if s < prev_end:
            raise ValueError(f"segments must be ascending and non-overlapping ({s} < {prev_end})")
        out.append((s, e))
        prev_end = e
    return out


def _canon_affinity_list(handles: list[str]) -> list[str]:
    """Canonical account-handle list for Moment.affinities (strip '@', lowercase)."""
    if not handles:
        return []
    return sorted({s for h in handles if (s := canonical_handle(h))})


def _segments_dump(segs: list[tuple[float, float]]) -> list[list[float]]:
    return [[s, e] for s, e in segs]


class SourceState(StrEnum):
    pending = "pending"  # U4: catalogued-on-arrival (id/sha/duration real) but held until operator
    # releases — invisible to every pipeline stage reducer (keys on catalogued+).
    catalogued = "catalogued"
    transcribed = "transcribed"
    signalled = "signalled"
    moments_requested = "moments_requested"
    picks_decided = "picks_decided"  # M1b (frame-seeing two-pass): pass-1 picks reconciled into `picked`
    # moments; the per-pick `moment_hooks` gates are now in flight. Pass-2
    # (ingest_moment_hooks) promotes the source to moments_decided once
    # every picked moment's hook has landed (or decided clean on a valid null).
    moments_decided = "moments_decided"
    moments_empty = "moments_empty"  # V2 M1/F8: the model returned [] (nothing worth posting) — VISIBLE
    # + re-runnable (retry-source), NOT a silent moments_decided. Non-
    # terminal: a prior good moment set is preserved (no cascade-delete).
    retired = "retired"
    error = "error"


class MomentState(StrEnum):
    picked = "picked"  # M1b: a moment is BORN here in pass-1 (window chosen, hook NOT yet authored). It is
    # NOT renderable — `produce._cut_clips` cuts only `decided` moments, so a picked
    # moment naturally waits for its frame-seeing hook. ingest_moment_hooks promotes
    # picked -> decided once the per-pick moment_hooks gate lands (hook, or a valid clean null).
    decided = "decided"
    clipped = "clipped"
    retired = "retired"
    error = "error"


class ClipState(StrEnum):
    rendered = "rendered"
    captions_requested = "captions_requested"
    captioned = "captioned"
    queued = "queued"
    held = "held"
    retired = "retired"
    error = "error"


# T2.9 — the SOURCE-side reading of ClipState, owned by the enum itself (not scattered into the reader
# module, where a set silently rots out of date the way the terminal-state set this replaces did). The
# question it answers is "does this FOOTAGE still need work", NOT "do these POSTS need the operator"
# — the post-side question is asked separately, of Post rows.
#
# Clip states that still require PIPELINE or OPERATOR work on the source. `queued` is DONE from the source's
# point of view — its posts are minted and the
# daemon owns them; `held` is parked by the operator with its own release path (`fanops unhold`). Neither is
# work on the source, so neither may veto the moments_decided -> inventory demotion.
WORK_REMAINING_CLIP = frozenset(
    (
        ClipState.rendered,  # the caption request has not been written
        ClipState.captions_requested,  # answer outstanding (a pending gate buckets
        # blocked_on_gates first, so this catches a
        # STUCK gate — actionable)
        ClipState.captioned,  # crosspost has not minted its posts
    )
)


class SourceErrorKind(StrEnum):
    """Why the work on a video stopped (`Source.error_kind`), set where it stops (`Ledger.stop_source`)."""

    busy = "busy"  # another process was working on it
    timeout = "timeout"  # a step was stopped at its time limit
    toolchain = "toolchain"  # a program is missing or cannot start
    refused = "refused"  # the model gave no pick that can be used
    no_speech = "no_speech"  # none of its speech can be trusted, so no pick could be used
    bad_file = "bad_file"  # a step ran and left nothing that can be used


class PostState(StrEnum):
    # awaiting_approval: a crossposted post is BORN here (post-approval-lifecycle). It is NOT publishable
    # — publish_due/publish_now iterate only `queued`, so an unapproved post is structurally never
    # submitted (even on a live backend). The operator promotes it to `queued` via Ledger.approve_post
    # (the human gate). `queued` thus means
    # "approved + scheduled", not merely "created".
    awaiting_approval = "awaiting_approval"
    queued = "queued"
    submitting = "submitting"
    submitted = "submitted"
    published = "published"
    analyzed = "analyzed"
    failed = "failed"
    error = "error"
    # rejected: the operator discarded an awaiting_approval post (Ledger.reject_post). Terminal, never
    # fires, kept as a record. Distinct from `retired` (taken out of use before it was sent) and
    # from `failed` (a publish attempt that didn't land, re-queueable).
    rejected = "rejected"
    # needs_reconcile: an ambiguous publish failure (5xx / network timeout AFTER the request body
    # was sent) — the post MAY already be live on the platform. The backend has no idempotency key
    # (AUDIT C1), so it must NOT be blindly re-POSTed (double-publish risk). A human/poll step
    # checks GET /v2/posts/:id before resubmitting. Distinct from `failed` (definitely not posted,
    # safe to re-queue) for exactly that reason.
    needs_reconcile = "needs_reconcile"
    # retired: a post taken out of use on purpose before it was sent. publish_due only iterates `queued`,
    # so it is never submitted. Distinct from `failed` (re-queueable).
    retired = "retired"


# MOL-802 — the POST-side state sets, owned by the enum they partition, exactly as T2.9's clip-side pair
# above is owned by ClipState. They used to live in their readers (ledger.Ledger, studio.actions), which is
# where a state set silently rots: the reader has no reason to revisit its set when a new PostState member
# lands, so the new member gets whatever the set's complement happens to mean. Each set below therefore
# NAMES its complement instead of inferring it, and test_post_state_sets fails the suite — naming the
# member — the moment a PostState exists that a pair does not classify.
#
# Three separate questions are asked of PostState, and they are kept separate on purpose:
#   live?       — is this post on a platform (or possibly on one), so its row must never be deleted
#   protected?  — may a re-decision cascade delete this row at all (the live set plus the operator's work)
#   revertable? — may the operator send this post back to Review
# REVIEW_REVERT_BLOCKED currently has the same MEMBERS as LIVE_POST_STATES. That is a coincidence of the
# present rules, not an identity: collapsing them would make a future change to one silently change the
# other. Two questions, two sets.

# "Live on the platform / carries the performance record" — such a post is NEVER cascade-deleted (deleting
# it orphans a live post: untrackable by track, unreclaimable by gc, and the lift signal is destroyed). A
# dropped moment that still has any such descendant is RETIRED (suppressed from future work), not deleted.
# needs_reconcile is IN (AUDIT C1): that post MAY be live on the platform (ambiguous publish), so deleting
# its ledger row would orphan a possibly-live post — preserve + retire.
# A TUPLE, not a frozenset, and in this order: the protected superset below is built by concatenation, and the
# pin tests assert tuple equality.
LIVE_POST_STATES = (
    PostState.published,
    PostState.analyzed,
    PostState.submitted,
    PostState.submitting,
    PostState.needs_reconcile,
)

# Cascade-protection superset (content-lifecycle Phase 1). The separate tuple is for EXPLICITNESS + an
# independent pin test, NOT because an external caller depends on the narrow set. A re-decided source's
# cascade must NEVER silently delete the operator's awaiting_approval (un-reviewed) / queued (approved,
# not-yet-shipped) / retired (taken out of use) posts — deliberate records.
# PRESERVE-and-RETIRE exactly like a live post, at BOTH cascade checks (post-loop AND clip-drop).
PROTECTED_POST_STATES = (*LIVE_POST_STATES, PostState.awaiting_approval, PostState.queued, PostState.retired)

# The protected posts that have NEVER touched a platform: no remote object, no lift record, nothing for the preserve rule to
# protect. They are protected from DELETION (the operator's un-reviewed work is not thrown away) but they must not stay
# ACTIONABLE under a moment the pipeline has retired. Preserve-and-retire carries DOWN to these; the live/ambiguous states in
# LIVE_POST_STATES keep their state, because that record is the whole reason preserve exists.
UNSHIPPED_POST_STATES = (PostState.awaiting_approval, PostState.queued)

# Studio's bulk send-to-review refuses these: the revert clears public_url/metrics/published_at, so running
# it on a post that IS (or may be) on a platform would erase the only local record of something still live.
# needs_reconcile is blocked for the AUDIT C1 reason — unknown remote state is not a licence to wipe.
REVIEW_REVERT_BLOCKED = frozenset(
    {
        PostState.published,
        PostState.analyzed,
        PostState.needs_reconcile,
        PostState.submitting,
        PostState.submitted,
    }
)


class Platform(StrEnum):
    instagram = "instagram"
    tiktok = "tiktok"
    youtube = "youtube"


def kept_by(metrics: Metrics) -> str:
    """`2 shares, 1 save`: the sign that viewers wanted the clip. Empty when nobody saved or shared the post."""
    counts = ((int(metrics.get(f"{word}s") or 0), word) for word in ("share", "save"))
    return ", ".join(f"{n} {word}{'' if n == 1 else 's'}" for n, word in counts if n > 0)


# AUDIT (g): hard per-surface MAX clip length (seconds). At crosspost time a clip whose PLAYABLE duration (its moment
# window, end - start — Clip has no duration field) exceeds the cap for a platform is SKIPPED for THAT surface only (it
# can still post to platforms whose cap it satisfies). Values are the real short-form ceilings.
# Enforcement is FAIL-OPEN on unknown duration: if the window is 0/None/unmeasurable (or the
# moment is missing), the clip is NOT skipped — never silently drop a post over an unprobed length.
PLATFORM_MAX_SECONDS = {
    Platform.instagram: 90,
    Platform.tiktok: 600,
    Platform.youtube: 180,  # Shorts ceiling (3 min); was 60s (pre-Oct-2024 rule)
}


# ---- what the units hold ----
class Word(TypedDict):
    word: str
    start: float | None  # speech recognition gives some words no time
    end: float | None


class Segment(TypedDict):
    """One line of a transcript."""

    start: float
    end: float
    text: str
    words: NotRequired[list[Word]]
    # How sure speech recognition was of it, and what `speech_trust` made of that.
    avg_logprob: NotRequired[float]
    no_speech_prob: NotRequired[float]
    compression_ratio: NotRequired[float]
    trust_tier: NotRequired[str]
    trusted: NotRequired[bool]


class Transcript(TypedDict):
    """The file that speech recognition writes about a video."""

    language: str | None
    segments: list[Segment]


class Peak(TypedDict):
    """Something happens in a video here (`signals`)."""

    t: float
    kind: str
    score: float
    energy: NotRequired[float]


class SourceMeta(TypedDict, total=False):
    bytes: int
    transcribed: bool


class SurfaceCaption(TypedDict):
    caption: str


type Metrics = dict[str, float]


class MetricsRow(TypedDict):
    """What a platform counted for a post at one of the ages in `metrics_schedule.CADENCE_OFFSETS`."""

    offset: str
    captured_at: str
    views: NotRequired[float]
    likes: NotRequired[float]
    comments: NotRequired[float]
    shares: NotRequired[float]
    saves: NotRequired[float]
    reach: NotRequired[float]
    retention: NotRequired[float]  # only in old rows


class NumbersRow(TypedDict):
    """What a provider counts for one post now, under the id by which it knows the post."""

    postSubmissionId: str
    metrics: Mapping[str, float | None]


class TikTokLeg(TypedDict):
    """The TikTok account that a provider names on a post."""

    accountId: str | None
    username: str | None
    platformPostId: NotRequired[str | None]
    publishedAt: NotRequired[str | None]


class PostStatus(TypedDict):
    """How a submission stands, as its provider says it. `scheduled` is every state that decides nothing yet."""

    status: Literal["published", "failed", "scheduled"]
    errorMessage: NotRequired[str]  # of a failed one
    publicUrl: NotRequired[str | None]  # and these of a published one
    publishedAt: NotRequired[str]
    releaseId: NotRequired[str]  # the platform's own id
    tiktokUsername: NotRequired[str]
    tiktokAccounts: NotRequired[list[TikTokLeg]]


# ---- units ----
# LEDGER FORWARD-COMPAT (audit x-f4): the ledger models do NOT set model_config extra=... — they rely on
# pydantic v2's DEFAULT, which is extra="ignore" (unknown fields are silently DROPPED on load, not an error).
# This is load-bearing: an OLDER binary loading a ledger written by a NEWER schema (extra fields present) must
# parse it, dropping the keys it doesn't know, never crash. Do NOT switch any ledger model to extra="forbid"
# — it would turn a forward-rolled ledger into a hard ControlFileError on the old binary. Pinned by
# tests/test_models_extra_ignore.py::test_unknown_field_is_ignored.
class Source(BaseModel):
    id: str
    # MOL-819: freeze `state` so a direct `.state =` raises; owners use model_copy / Ledger.set_*_state.
    # Field-level (not model_config frozen): non-state attrs still mutate in place elsewhere.
    state: SourceState = Field(default=SourceState.catalogued, frozen=True)
    source_path: str
    source_origin: str = "drop"  # drop | url | scan (HOW it arrived — intake channel)
    batch_id: str | None = None  # Account-First Studio: the named ingest Batch this source belongs to.
    # WRITE-ONCE at _mint_candidate; None == ungrouped.
    title: str | None = None  # U1: pipeline-generated descriptive title, write-once at first moment ingest.
    sha256: str | None = None
    duration: float | None = None
    width: int | None = None  # FIX F68 — probed at ingest for safe reframe
    height: int | None = None
    language: str | None = None  # FIX F33 — Whisper-detected (en/ar/...)
    # Both were checked when their file was read: a whole transcript is not checked again at each opening of the ledger.
    transcript: SkipValidation[list[Segment] | None] = None  # None = not transcribed; [] = ran, no speech
    signal_peaks: SkipValidation[list[Peak] | None] = None
    error_reason: str | None = None
    error_kind: SourceErrorKind | None = None  # belongs to `error_reason`
    attempts: int = 0  # how often in a row the work on it was busy or ran out of time
    # What speech recognition found out about the video.
    vocals: bool = False  # the voice was separated from its music, so a window without speech is music
    model: str | None = None  # the model that wrote the transcript
    # What was wrong with the file when it came in (`ingest`). What its questions lack is worked out when it is shown
    # (`agentstep.failed_questions`).
    degraded_reason: str | None = None
    meta: SourceMeta = Field(default_factory=SourceMeta)
    created_at: str | None = None  # content-lifecycle: ISO-8601 UTC ingest day, set at
    # _mint_candidate. None on old ledgers ->
    # migration v2->v3 backfill (file mtime, else stamp). The Review
    # day-anchor ("clips I dropped in").

    @property
    def resumes(self) -> bool:
        """It stopped for a reason that passes, and not for the third time in a row: the next pass goes on with it. Any
        other video in `error` waits for Try again in the Library."""
        passes = self.error_kind in (SourceErrorKind.busy, SourceErrorKind.timeout)
        return self.state is SourceState.error and passes and self.attempts < 3


class Moment(BaseModel):
    # validate_assignment kept for non-state fields (affinities, etc.); moot only under whole-model freeze.
    model_config = ConfigDict(validate_assignment=True)
    id: str
    parent_id: str  # source id
    state: MomentState = Field(default=MomentState.decided, frozen=True)  # MOL-819: see Source.state
    content_token: str = ""  # the stable token its id was built from
    # (reconcile always sets it; default "" lets a
    #  hand-built Moment omit it harmlessly)
    start: float
    end: float
    reason: str  # WHY worth posting (required)
    transcript_excerpt: str = ""
    hook: str | None = None  # punchy top-third line for the clip, AUTHORED by the
    # frame-seeing hook gate (viewer-POV). None = a clean
    # (hookless) clip. Optional/None -> old ledgers load fine.
    hook_removed: str | None = None  # the model's hook that is_weak_hook STRIPPED (dup/opening-
    # template cluster) instead of discarding it. Preserved so
    # Studio Review can show "hook removed" + let the operator
    # restore it (the 29% blank rate is mostly good hooks the
    # mechanical guard killed, not dead footage). None = nothing
    # was stripped (old ledgers load fine).
    signal_score: float = 0.0
    affinities: list[str] = Field(default_factory=list)  # Account-First: handles this moment was CAST to.
    # the single-owner crosspost gate input (P5 pick + P13 operator
    # cast_add/cast_remove); [] = persona-blind -> fans to all.
    # SUBSET of the batch target; stamped at pick, operator-mutable.
    error_reason: str | None = None
    render_attempts: int = 0  # how often in a row its clip could not be cut (`produce.note_refusal`)
    peaks_in_window: int = 0  # how many of the video's peaks (`Source.signal_peaks`) lie in what the clip shows
    asked_for_more: bool = (
        False  # viewers wanted its clip, and the video was asked for more like it (`adjust.ask_for_more`)
    )
    segments: list[tuple[float, float]] = Field(
        default_factory=list
    )  # the ranges of a joined clip, in their order; a clip of one range is `start` and `end` alone

    @field_validator("affinities", mode="before")
    @classmethod
    def _canon_affinities(cls, v: list[str]) -> list[str]:
        return _canon_affinity_list(v or [])

    @model_validator(mode="after")
    def _apply_segments_envelope(self) -> Moment:
        if self.segments:
            segs = _validate_segments(self.segments)
            object.__setattr__(self, "segments", segs)
            object.__setattr__(self, "start", segs[0][0])
            object.__setattr__(self, "end", segs[-1][1])
        return self

    @field_serializer("segments")
    def _dump_segments(self, segs: list[tuple[float, float]]) -> list[list[float]]:
        return _segments_dump(segs)


class Clip(BaseModel):
    id: str
    parent_id: str  # moment id
    state: ClipState = Field(default=ClipState.rendered, frozen=True)  # MOL-819: see Source.state
    path: str
    cut_seconds: float | None = None  # P1 provenance: the rendered window length (ce-cs).
    # OBSERVATIONAL only — length is not varied, so not P4-ranked.
    held: bool = False
    held_reason: str | None = None
    media_url: str | None = None  # FIX F44 — cached hosted URL, uploaded once
    meta_captions: dict[str, SurfaceCaption] = Field(default_factory=dict)  # by surface
    error_reason: str | None = None
    framing: str = ""  # what its picture follows (`framing.Strategy`); of a joined clip, each of its ranges


class Post(BaseModel):
    id: str
    parent_id: str  # clip id
    state: PostState = Field(default=PostState.awaiting_approval, frozen=True)  # MOL-819: see Source.state
    # RF1: BORN awaiting_approval (no-auto-publish invariant);
    # the prior `queued` default inverted the human gate — a Post()
    # with no explicit state was publishable on the next publish_due.
    account: str  # canonical handle, e.g. "a"
    account_id: str  # hosted-backend id (FIX F06)
    platform: Platform
    caption: str
    sent_content: str | None = None  # exact vendor `content` from the last send, stamped
    # before the request. None until a publish attempt.
    # Old ledgers load as None (no migration).
    media_urls: list[str] = Field(default_factory=list)
    scheduled_time: str | None = None
    submission_id: str | None = None  # set BEFORE network return is confirmed (dedupe)
    reconcile_candidate_id: str | None = None  # report 11 §5: an UNPROVEN pointer handed back by a backend
    # duplicate/ambiguity signal (a Zernio 409's details.existingPostId).
    # EVIDENCE ONLY, never an identity: a 409 proves only that the backend
    # holds a MATCHING record — not platform publication, not ownership by
    # THIS post, not completion. Deliberately NOT submission_id: reconcile's
    # poll set includes needs_reconcile, so a candidate parked in
    # submission_id would be polled, found live (of course — that is WHY we
    # got the 409) and promoted to `published` with ANOTHER post's permalink.
    # Never copied into submission_id, never a poll key, never a promotion
    # source, without an explicit operator identity decision. None on old
    # ledgers and on every non-duplicate path.
    public_url: str | None = None
    media_id: str | None = None  # Leg 2 (Insight): the platform's own id of THIS live post (the
    # Instagram media id, the YouTube video id), stamped at publish or
    # reconcile promotion from the status body. The identity the Graph
    # insights read and the Zernio stats sweep key on. None until
    # promoted / for TikTok (back-compat: old ledgers load fine).
    post_type: str | None = None  # Declared INPUT at mint; service vocabulary post|story. None =
    # undeclared / non-IG (TikTok: Zernio createPost has no post-type enum).
    error_reason: str | None = None  # Display-only prose. NOTHING classifies from this field (MOL-781).
    error_kind: ErrorKind | None = None  # MOL-781: typed failure kind; written with failed/error via set_post_state
    send_generation: int = 0  # creates of this incarnation whose Idempotency-Key is burnt: the
    # vendor confirmed it failed (reconcile's `failed` write) or Zernio
    # answered 422 idempotency_key_reused (publish's key_burnt verdict,
    # carried by _NET_POST_FIELDS). The next send is a new create under a
    # new key (zernio._request_name). 0 on old ledgers: keys unchanged.
    metrics: Metrics = Field(default_factory=dict)  # what its platform counts for it now
    metrics_series: list[MetricsRow] = Field(
        default_factory=list
    )  # and what it counted at each age at which it was read
    # How the clip was made (one writer = crosspost). None on old ledgers and when it is not known.
    cut_seconds: float | None = None  # rendered clip length (observational; length not varied)
    batch_id: str | None = None  # Account-First Studio: DENORMALIZED from the source at crosspost (carried by
    # repost_post); the single join key the Studio surfaces group by. None == ungrouped.
    created_at: str | None = None  # content-lifecycle: ISO-8601 UTC BIRTH day (wall-clock), set at crosspost
    # add_post / repost / crosspost_to_account. NOT part of the content-
    # addressed pid. None on old ledgers -> migration backfill (scheduled_time
    # else stamp).
    published_at: str | None = None  # content-lifecycle: ISO-8601 UTC TRUE publish time, stamped at the
    # run.py published transition. The Posted-archive day-anchor ("what shipped
    # Tuesday") — scheduled_time is INTENT day, not publish day. None until
    # published; old/in-flight rows fall back to scheduled_time in the grouper.
    submission_started_at: str | None = None  # MOL-709: ISO-8601 UTC of the MOST RECENT outbound CLAIM
    # (queued->submitting, run.py's sole claim site). The day-anchor a
    # publish-side daily quota counts IN-FLIGHT attempts by: published_at
    # answers "did it ship", scheduled_time answers "when was it meant to"
    # — neither answers "have we already spent a slot for this account
    # today", which is what a volume ceiling needs. RE-STAMPED on every
    # claim, deliberately: a post un-claimed back to `queued` (no
    # integration id) and claimed again days later is a NEW outbound
    # attempt and must consume the NEW day's budget — a stamp frozen at the
    # first claim would let an extra post through today. A post STRANDED
    # `submitting` is never re-claimed (publish_due iterates `queued`
    # only), so its stamp keeps pointing at its true attempt. None on old
    # ledgers and on every post that was never claimed.
    edited_at: str | None = None  # ISO-8601 UTC; set on operator caption/hook edits

    @field_validator("account", mode="before")
    @classmethod
    def _canon_post_account(cls, v: str) -> str:
        return canonical_handle(v)

    @model_validator(mode="after")
    def _enforce_published_url_invariant(self) -> Post:
        # R1: PostState.published / analyzed is a TERMINAL SUCCESS state. Its meaning is "the
        # operator has a permalink they can verify" — not just "the backend acknowledged". Bind that meaning
        # at the type level so no door (_publish_one, actions.mark_published, commands.posts.cmd_resolve, a stray
        # Post(...) constructor) can produce the ghost row Post(state=published, public_url="").
        # A terminal-positive row therefore requires a REAL permalink. failed/error/retired/etc are NEGATIVE or
        # archival terminals and may legitimately lack a URL, so they're NOT gated here.
        if self.state in POST_TERMINAL_REQUIRES_URL and not safe_public_url(self.public_url):
            raise ValueError(
                f"Post(id={self.id!r}, state={self.state.value}) requires a https public_url — "
                f"'published'/'analyzed' mean the operator has a real permalink. "
                f"Empty / non-https cannot rest. A post without one yet stays submitted until the "
                f"reconciler back-fills it (R1 invariant)."
            )
        return self


# R1: the terminal-positive set — states that imply "publish landed; here's a permalink".
# Defined at module scope so the @model_validator above can reference it cleanly.
POST_TERMINAL_REQUIRES_URL = frozenset({PostState.published, PostState.analyzed})


def is_real_submission_id(sid: str | None) -> TypeGuard[str]:
    # CULM-3: a REAL backend post id, NOT the birth client idempotency token (crosspost stamps
    # submission_id="fanops_<hash>" so an ambiguous publish stays pollable). Analytics + status are keyed by
    # the REAL id; a fanops_ token 404s. A published/analyzed post must carry a real id before pull_metrics
    # attributes, else learning silently freezes (the post never reaches a non-degraded analyzed shape).
    if not sid:
        return False
    return not sid.startswith("fanops_")


_ACCOUNT_HANDLE_RE = re.compile(r"^[a-z0-9._-]+$")


def canonical_handle(handle: str | None) -> str:
    """The handle as the ledger and accounts.json write it: lower case, no '@'. Whether it is allowed, `validate_account_handle`
    says."""
    return (handle or "").strip().lstrip("@").lower()


def validate_account_handle(handle: str) -> str:
    """Strict WRITE-boundary canonicalizer — lowercase, no '@', charset [a-z0-9._-]. Raises ValueError on
    blank or illegal characters (mirrors persona_store's _norm_focus validator at the control-file edge)."""
    h = canonical_handle(handle)
    if not h:
        raise ValueError("handle is required")
    if not _ACCOUNT_HANDLE_RE.fullmatch(h):
        raise ValueError(f"invalid handle: {handle!r}")
    return h


class Batch(BaseModel):
    id: str  # content-addressed (batch_id) — the durable key
    name: str  # operator label, required non-blank (validated in create_batch)
    # [] == ALL-ACTIVE-ACCOUNTS sentinel; else exact HANDLES (Account.handle == Surface.account == Post.account)
    target_accounts: list[str] = Field(default_factory=list)
    created_at: str | None = None  # ISO-8601 UTC birth (microsecond); None on a hand-built Batch
    error_reason: str | None = None


def batch_id(name: str, created_at: str) -> str:
    """Content-addressed id keyed on (name, microsecond-precision created_at): a re-submit of the same
    (name, birth) yields the same id (idempotent), two distinct create_batch calls cannot collide.
    Deterministic across processes (ids.content_id)."""
    return content_id("batch", name, created_at)


# ---- What claude is asked, and what it answers. A question's file holds these fields, and `agentstep` adds `request_id` and
# `opened_at`. Every field stands in the text of the question (`prompts`), but `frames`, which go along as pictures. ----
class AccountVoice(BaseModel):
    """How the account sounds that a clip is for."""

    handle: str
    voice: str = ""


class PickAccount(AccountVoice):
    """And which moments it wants."""

    select_rule: str = ""
    scope_lens: str = ""


class GoodClip(BaseModel):
    """A clip that viewers saved or shared: the ranges of the video that it shows, and why they were picked."""

    ranges: list[tuple[float, float]]
    reason: str


class MomentRequest(BaseModel):
    """Which moments of a video to cut."""

    duration: float = 0.0
    transcript: list[Segment] = Field(default_factory=list)
    transcript_total: int = 0  # of how many lines `transcript` is a part, when the video has more than fit
    signal_peaks: list[Peak] = Field(default_factory=list)
    language: str | None = None
    guidance: str = ""
    frames: list[str] = Field(default_factory=list)
    account: PickAccount | None = None
    more_like: list[GoodClip] = Field(default_factory=list)  # asked for more: what viewers saved or shared
    taken: list[tuple[float, float]] = Field(default_factory=list)  # and the ranges the account has as clips


class Answer(BaseModel):
    """What `responder` writes into an answer's file beside what claude said. claude is not asked for it."""

    request_id: SkipJsonSchema[str | None] = None
    gave_up: SkipJsonSchema[str | None] = None  # there will be no answer, and why


class MomentPick(BaseModel):
    # M1b (frame-seeing two-pass): the PICK pass chooses WINDOWS only. Hook authoring moved to the
    # per-pick `moment_hooks` gate (MomentHookDecision), which sees the picked WINDOW's frames — the
    # author can no longer write a hook for footage it never saw. (Pydantic ignores any vestigial `hook`
    # field an old response still carries, so a stale answer never breaks the load.)
    start: float
    end: float
    reason: str
    transcript_excerpt: str = ""
    signal_score: float = 0.0
    personas: list[str] = Field(default_factory=list)  # P1: owner handle(s); single-owner convention (len<=1).
    # 0 = persona-blind; 1 -> Moment.affinities at birth.
    segments: list[tuple[float, float]] = Field(
        default_factory=list
    )  # the ranges of a joined clip, in their order; one range is `start` and `end` alone

    @field_validator("start", "end")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("timestamp must be a finite number (no NaN/Infinity)")
        return v

    @field_validator("personas")
    @classmethod
    def _single_owner(cls, v: list[str]) -> list[str]:
        if len(v) > 1:
            raise ValueError("MomentPick.personas must have at most one owner handle")
        return v

    @model_validator(mode="after")
    def _apply_segments_envelope(self) -> MomentPick:
        if self.segments:
            segs = _validate_segments(self.segments)
            self.segments = segs if len(segs) > 1 else []
            self.start = segs[0][0]
            self.end = segs[-1][1]
        return self

    @field_serializer("segments")
    def _dump_segments(self, segs: list[tuple[float, float]]) -> list[list[float]]:
        return _segments_dump(segs)


class MomentDecision(Answer):
    picks: list[MomentPick] = Field(default_factory=list)
    source_title: str | None = None  # U1: neutral descriptive title of the footage (model-authored)


# One question per picked moment, so that whoever writes the hook sees the pictures of that very clip. Its key is
# {source_id}.{owner}.{token}, without the owner for a moment that belongs to no account.
class MomentHookRequest(BaseModel):
    """The line on the screen over the start of one clip."""

    start: float
    end: float
    reason: str = ""
    transcript_excerpt: str = ""
    language: str | None = None
    guidance: str = ""
    frames: list[str] = Field(default_factory=list)
    signal_peaks: list[Peak] = Field(default_factory=list)
    account: AccountVoice | None = None
    used_hooks: list[str] = Field(default_factory=list)  # `responder` adds them when it asks: they grow until then


class MomentHookDecision(Answer):
    hook: str | None = None  # the window-grounded on-screen RETENTION hook; None/"" -> this pick ships CLEAN (valid)


def on_screen_hook(text: str | None) -> str | None:
    """Viewer-facing hook text. A MomentHookDecision envelope stuffed into the hook string is not text.

    One unwrap: a string inner hook is kept; null or a non-string inner hook ships clean.
    A hook that is the same string after unwrap is dropped so a self-envelope cannot recurse."""
    raw = (text or "").strip()
    if not raw:
        return None
    if len(raw) >= 2 and raw[0] == "{" and raw[-1] == "}":
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if is_object(obj) and "hook" in obj and "request_id" in obj:
            inner = obj.get("hook")
            if not isinstance(inner, str) or inner.strip() == raw:
                return None
            return on_screen_hook(inner)
    return raw


class CaptionSurface(BaseModel):
    surface: str  # "account/platform"
    platform: str | None = None
    persona: str | None = None  # how the account sounds


class CaptionRequest(BaseModel):
    """One sentence for each channel that posts a clip."""

    start: float = 0.0
    end: float = 0.0
    reason: str = ""
    transcript_excerpt: str = ""
    language: str | None = None
    guidance: str = ""
    frames: list[str] = Field(default_factory=list)
    surfaces: list[CaptionSurface] = Field(default_factory=list)


class CaptionItem(BaseModel):
    """The sentence for one channel, and the language that the model says it is in."""

    surface: str
    caption: str
    language: str


class CaptionSet(Answer):
    items: list[CaptionItem] = Field(default_factory=list)
