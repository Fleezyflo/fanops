"""The units that the ledger holds (Source → Moment → Clip → Post), each with its own states, and the questions that
claude is asked with their answers.

A post that `failed` was not published; one that was is `published`, and `analyzed` once its numbers are in. Every
unit has an `error` state, so that one that cannot go on stops alone."""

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

# Seconds. A shorter range of a joined clip is noise.
_MIN_MOMENT_S = 0.5


def _validate_segments(segments: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The ranges of a joined clip: finite, not shorter than `_MIN_MOMENT_S`, in the order of the video, and apart."""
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
    """Each account once, as `canonical_handle` writes it."""
    if not handles:
        return []
    return sorted({s for h in handles if (s := canonical_handle(h))})


def _segments_dump(segs: list[tuple[float, float]]) -> list[list[float]]:
    return [[s, e] for s, e in segs]


class SourceState(StrEnum):
    pending = "pending"  # it is in, and waits until the operator presses Make clips
    catalogued = "catalogued"
    transcribed = "transcribed"
    signalled = "signalled"
    moments_requested = "moments_requested"
    picks_decided = "picks_decided"  # its moments are picked, and the hook of each is being asked for
    moments_decided = "moments_decided"
    moments_empty = "moments_empty"  # the model found nothing worth a post. Try again in the Library asks once more
    retired = "retired"
    error = "error"


class MomentState(StrEnum):
    picked = "picked"  # its window is chosen. Without its hook it is not cut yet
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


# A clip in one of these states still needs work, so its video does too. A `queued` one has its posts, and a `held` one
# waits for the operator.
WORK_REMAINING_CLIP = frozenset(
    (
        ClipState.rendered,  # its caption question is not written yet
        ClipState.captions_requested,  # the answer is outstanding
        ClipState.captioned,  # its posts are not made yet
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
    # Every post starts here and is not sent: only a `queued` one is, and only `Ledger.approve_post` queues.
    awaiting_approval = "awaiting_approval"
    queued = "queued"
    submitting = "submitting"
    submitted = "submitted"
    published = "published"
    analyzed = "analyzed"
    failed = "failed"
    error = "error"
    # The operator discarded it in Review. It stays as a record.
    rejected = "rejected"
    # It was sent and no answer came back, so it may be live. It is never sent again as it stands: `reconcile` finds out
    # what became of it. A `failed` one is known not to be live.
    needs_reconcile = "needs_reconcile"
    # It was taken out of use before it was sent.
    retired = "retired"


# The sets of post states. Each answers a question of its own, so two with the same members stay two. Every state is
# either in a set or named as its opposite in `tests/test_post_state_sets.py`, which fails for a new state that is in
# neither.

# It is on a platform, or may be. Its row is the only record of that, so it is never deleted: a moment that such a post
# came from retires instead.
LIVE_POST_STATES = (
    PostState.published,
    PostState.analyzed,
    PostState.submitted,
    PostState.submitting,
    PostState.needs_reconcile,
)

# A new pick deletes none of these: beside the ones above, what waits for the operator, what they approved, and what
# they retired.
PROTECTED_POST_STATES = (*LIVE_POST_STATES, PostState.awaiting_approval, PostState.queued, PostState.retired)

# Protected, but never sent: under a retired moment they are kept and cannot go out.
UNSHIPPED_POST_STATES = (PostState.awaiting_approval, PostState.queued)

# These are not sent back to Review. That clears the link, the numbers and the time, and would erase the only record of
# a post that is live or may be.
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


# The longest clip that a platform takes, in seconds. A longer one gets no post there. A clip whose length nobody knows
# is not kept back.
PLATFORM_MAX_SECONDS = {
    Platform.instagram: 90,
    Platform.tiktok: 600,
    Platform.youtube: 180,  # a Short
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


# The units. A field that this code does not know is dropped when a row is read, which is pydantic's default: do not
# forbid extra fields here. `Ledger` refuses a file from a newer version before that can lose anything.
class Source(BaseModel):
    id: str
    # Set by `Ledger.set_source_state` and its siblings alone. Assigning to it raises.
    state: SourceState = Field(default=SourceState.catalogued, frozen=True)
    source_path: str
    source_origin: str = "drop"  # how it came in: drop, url or scan
    batch_id: str | None = None  # the batch it came in with
    title: str | None = None  # what it shows, in the model's words. Written once, with its first picks
    sha256: str | None = None
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    language: str | None = None  # as speech recognition heard it: en, ar, …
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
    created_at: str | None = None  # when it came in

    @property
    def resumes(self) -> bool:
        """It stopped for a reason that passes, and not for the third time in a row: the next pass goes on with it. Any
        other video in `error` waits for Try again in the Library."""
        passes = self.error_kind in (SourceErrorKind.busy, SourceErrorKind.timeout)
        return self.state is SourceState.error and passes and self.attempts < 3


class Moment(BaseModel):
    model_config = ConfigDict(validate_assignment=True)
    id: str
    parent_id: str  # source id
    state: MomentState = Field(default=MomentState.decided, frozen=True)
    content_token: str = ""  # what its id was made from
    start: float
    end: float
    reason: str  # why it is worth a post
    transcript_excerpt: str = ""
    hook: str | None = None  # the line on the screen over the start of its clip. None: the clip has none
    hook_removed: str | None = None  # a hook that `is_weak_hook` took away. Review offers it back
    signal_score: float = 0.0
    # The accounts it was picked for. Empty: for every one of its batch.
    affinities: list[str] = Field(default_factory=list)
    error_reason: str | None = None
    render_attempts: int = 0  # how often in a row its clip could not be cut (`produce.note_refusal`)
    peaks_in_window: int = 0  # how many of the video's peaks (`Source.signal_peaks`) lie in what the clip shows
    # Viewers wanted its clip, and the video was asked for more like it (`adjust.ask_for_more`).
    asked_for_more: bool = False
    # The ranges of a joined clip, in their order. A clip of one range is `start` and `end` alone.
    segments: list[tuple[float, float]] = Field(default_factory=list)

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
    state: ClipState = Field(default=ClipState.rendered, frozen=True)
    path: str
    cut_seconds: float | None = None  # how long its file is
    held: bool = False
    held_reason: str | None = None
    media_url: str | None = None  # where its file was uploaded to
    meta_captions: dict[str, SurfaceCaption] = Field(default_factory=dict)  # by surface
    error_reason: str | None = None
    framing: str = ""  # what its picture follows (`framing.Strategy`); of a joined clip, each of its ranges


class Post(BaseModel):
    id: str
    parent_id: str  # clip id
    state: PostState = Field(default=PostState.awaiting_approval, frozen=True)
    account: str
    account_id: str  # the account's id at its provider
    platform: Platform
    caption: str
    sent_content: str | None = None  # the text as it was last sent, tags included
    media_urls: list[str] = Field(default_factory=list)
    scheduled_time: str | None = None
    submission_id: str | None = None  # the provider's id, or the token it was made with (`is_real_submission_id`)
    # Another post at the provider, which it called a duplicate of this one. That is a hint, not an identity: it proves
    # neither that the other post is live nor that it is this one. So it is never polled as this post's id, and only
    # `reconcile` acts on it, after it has read the post behind it.
    reconcile_candidate_id: str | None = None
    public_url: str | None = None
    # The platform's own id of the live post (Instagram, YouTube). Its numbers are found by it.
    media_id: str | None = None
    post_type: str | None = None  # of an Instagram post: post or story
    error_reason: str | None = None
    error_kind: ErrorKind | None = None  # belongs to `error_reason`, and decides what happens next
    send_generation: int = 0  # how many sends used up their Idempotency-Key. The next one goes under a new key
    metrics: Metrics = Field(default_factory=dict)  # what its platform counts for it now
    # And what it counted at each age at which it was read.
    metrics_series: list[MetricsRow] = Field(default_factory=list)
    cut_seconds: float | None = None  # how long the clip was when the post was made
    batch_id: str | None = None  # the batch of its video
    created_at: str | None = None  # when it was made
    # When it went out, as the platform says it. `scheduled_time` is when it was meant to.
    published_at: str | None = None
    # When it was last sent. Each claim sets it anew, so that the send counts for that day.
    submission_started_at: str | None = None
    edited_at: str | None = None  # when the operator last changed its caption or hook

    @field_validator("account", mode="before")
    @classmethod
    def _canon_post_account(cls, v: str) -> str:
        return canonical_handle(v)

    @model_validator(mode="after")
    def _enforce_published_url_invariant(self) -> Post:
        # Checked here, so that no writer can leave a post `published` that nobody can open.
        if self.state in POST_TERMINAL_REQUIRES_URL and not safe_public_url(self.public_url):
            raise ValueError(
                f"Post(id={self.id!r}, state={self.state.value}) requires a https public_url — "
                f"'published'/'analyzed' mean the operator has a real permalink. "
                f"Empty / non-https cannot rest. A post without one yet stays submitted until the "
                f"reconciler back-fills it."
            )
        return self


# A post in one of these states has a link that opens it.
POST_TERMINAL_REQUIRES_URL = frozenset({PostState.published, PostState.analyzed})


def is_real_submission_id(sid: str | None) -> TypeGuard[str]:
    # The provider's own id, by which it can be asked about the post. The `fanops_…` token that a post is made with is
    # not one: no provider knows it.
    if not sid:
        return False
    return not sid.startswith("fanops_")


_ACCOUNT_HANDLE_RE = re.compile(r"^[a-z0-9._-]+$")


def canonical_handle(handle: str | None) -> str:
    """The handle as the ledger and accounts.json write it: lower case, no '@'. Whether it is allowed,
    `validate_account_handle` says."""
    return (handle or "").strip().lstrip("@").lower()


def validate_account_handle(handle: str) -> str:
    """The canonical handle, for a file that the operator's input is written to. Raises ValueError for an empty one and
    for one with other characters than a-z, 0-9, '.', '_' and '-'."""
    h = canonical_handle(handle)
    if not h:
        raise ValueError("handle is required")
    if not _ACCOUNT_HANDLE_RE.fullmatch(h):
        raise ValueError(f"invalid handle: {handle!r}")
    return h


class Batch(BaseModel):
    id: str
    name: str  # the operator's name for it
    # The handles it is for. Empty: every active account.
    target_accounts: list[str] = Field(default_factory=list)
    created_at: str | None = None
    error_reason: str | None = None


def batch_id(name: str, created_at: str) -> str:
    """The same name at the same microsecond gives the same id, so a request that arrives twice makes one batch."""
    return content_id("batch", name, created_at)


# ---- What claude is asked, and what it answers. A question's file holds these fields, and `agentstep` adds
# `request_id` and `opened_at`. Every field stands in the text of the question (`prompts`), but `frames`, which go along
# as pictures. ----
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
    # One range, or several of a joined clip. The hook is asked for later, one question per pick, with pictures of the
    # pick itself.
    start: float
    end: float
    reason: str
    transcript_excerpt: str = ""
    signal_score: float = 0.0
    personas: list[str] = Field(default_factory=list)  # the account it is for, one at most. Empty: for every one
    # The ranges of a joined clip, in their order. One range is `start` and `end` alone.
    segments: list[tuple[float, float]] = Field(default_factory=list)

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
    source_title: str | None = None  # a neutral title of the footage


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
    hook: str | None = None  # None or empty: the clip has none


def on_screen_hook(text: str | None) -> str | None:
    """The hook as text. A model sometimes puts the whole answer, as JSON, into the hook: then the hook inside it
    counts. One that holds itself, or none, gives no hook."""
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
