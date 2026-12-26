"""The three hashtags a post ships with. Each names something in the post's clip and is active on the post's own
platform. A post with fewer than three is held.

- Candidates: the names in the video's `catalog`, without the artist's own. A video without `catalog_at` has none
  yet.
- Relevance: which of them name something in this clip. The model judges a clip once, one video in each call
  (`judge_relevance_if_due`), and `00_control/clip_tag_relevance.json` keeps the answer with the `catalog_at` it was
  given for. A new catalog asks again. A video whose own call failed is marked `judge_failed_at` there.
- Activity: the platform's own number for the tag (`tag_activity.recent_activity`), which has to be above zero. The
  three highest ship.
- Hold: the reason names one cause (`_cause`), and stays the same while that does.
- Demand: the relevant names of the posts that are not out yet, the next one's first (`demand`). `hashtag_refresh`
  counts those on Instagram.

How a post did never changes what a tag is worth."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import NamedTuple, TypedDict

from pydantic import BaseModel

from fanops.config import Config
from fanops.controlio import file_lock, read_json, write_json_atomic
from fanops.errors import ControlFileError, LockBusyError, ToolchainMissingError
from fanops.hashtags import Measurement, artist_tag_norms, dedupe_norm, load_measurements
from fanops.ledger import Ledger
from fanops.llm import answer_as, claude_json_meta
from fanops.llm_errors import LlmCallHeldError, LlmError, LlmRateLimitError
from fanops.log import get_logger
from fanops.models import Platform, Post, Source
from fanops.source_tags_sidecar import Catalog, NamedVideo, has_catalog, load_catalog, retry_due
from fanops.speech_trust import excerpt_for_window
from fanops.tag_activity import Activity, Store, counting_source, counting_stop, load_activity, recent_activity
from fanops.timeutil import iso_z

# What the relevance call raises: the LLM failing, its CLI missing, or an answer of another shape.
_JUDGE_ERRORS = (LlmError, ToolchainMissingError, OSError, ValueError, TypeError)
TAGS_PER_POST = 3  # with fewer the post is held
TAGS_INCOMPLETE = "tags_incomplete"  # how the reason of such a hold begins
RELEVANCE_NAME = "clip_tag_relevance.json"
_CAUSES = (  # an unmeasured name's reason -> the hold's cause, first match wins
    ("count_failed", "some names could not be counted"),
    ("stale", "counts expired"),
    ("never_measured", "not counted yet"),
    ("no_recent_reel", "no recent reels"),
    ("undated", "counts undated"),
)
_UNSENT = ("awaiting_approval", "queued")  # the posts that can still ship, so the clips worth judging


class _ClipNames(BaseModel):
    id: str
    names: list[str]


class _Judgment(BaseModel):
    """The judge's answer."""

    clips: list[_ClipNames]


class Judged(TypedDict, total=False):
    """A row of `clip_tag_relevance.json`: a clip's names, or when the judging of a video failed."""

    catalog_at: str  # of the catalogue they were taken from
    tags: list[str]
    judged_at: str
    judge_failed_at: str


class Reads(NamedTuple):
    catalogue: dict[str, NamedVideo]  # by video
    relevance: dict[str, Judged]  # by clip
    store: Store  # TikTok's and YouTube's readings
    measurements: dict[str, Measurement]  # Instagram's, by name


type Judge = Callable[[Source | None, list[str], dict[str, str]], dict[str, list[str]]]


class TagLine(NamedTuple):
    tags: list[str]  # the highest first
    reason: str | None  # why the post is held, or None
    waits: Sequence[tuple[str, Activity]] = ()  # the clip's names without activity: what a held post waits for


def relevance_path(cfg: Config) -> Path:
    """Where the judgments are kept."""
    return cfg.control / RELEVANCE_NAME


def load_relevance(cfg: Config) -> dict[str, Judged]:
    """Read the judgments, {} when there are none yet. A file that cannot be read raises ControlFileError: that is not
    the same as none."""
    p = relevance_path(cfg)
    return read_json(p, dict[str, Judged]) if p.exists() else {}


def load_reads(cfg: Config) -> Reads:
    """Every file that `tag_line` needs, read once for a batch."""
    return Reads(load_catalog(cfg), load_relevance(cfg), load_activity(cfg), load_measurements(cfg))


def _held(n: int, why: str) -> str:
    return f"{TAGS_INCOMPLETE}: {n}/{TAGS_PER_POST} ({why})"


def _cause(plat: str, store: Store, short: list[tuple[str, Activity]]) -> str:
    """Why names without a number have none, in fixed words: a held post's reason changes only when its cause does,
    because every change is written to the ledger. While a name is not counted, the platform's hold or YouTube's
    missing key comes first, then the name's own reason (`_CAUSES`). A counted zero is `no new videos`. When every
    name is active there are `too few names`."""
    if not short:
        return "too few names"
    unread = [a.reason for _name, a in short if a.value is None]
    if not unread:
        return "no new videos"
    stop = counting_stop(store, plat)
    if stop is not None:
        return f"{plat} counting stopped: {stop['reason']}"
    if plat == "youtube" and counting_source(store, plat)["key_missing"]:
        return "youtube key missing"
    return next((words for reason, words in _CAUSES if reason in unread), min(r or "" for r in unread))


def _relevant(
    cfg: Config, led: Ledger, post: Post, catalogue: dict[str, NamedVideo], relevance: dict[str, Judged]
) -> tuple[list[str], str | None]:
    """The names that name something in this post's clip, or why there are none yet. `tag_line` ranks them, and `demand`
    has them counted."""
    clip = led.clips.get(post.parent_id)
    moment = led.moments.get(clip.parent_id) if clip else None
    row = catalogue.get(moment.parent_id) if moment else None
    if clip is None or not has_catalog(row):
        return [], "no catalog for this video yet"
    judged = relevance.get(clip.id, {})
    if judged.get("catalog_at") != row["catalog_at"]:
        return [], "clip relevance not judged yet"
    catalog = set(dedupe_norm(row["catalog"])) - artist_tag_norms(cfg.settings.FANOPS_ARTIST_NAME)
    return [t for t in dedupe_norm(judged.get("tags", [])) if t in catalog], None


def tag_line(
    cfg: Config, led: Ledger, post: Post, *, reads: Reads | None = None, now: datetime | None = None
) -> TagLine:
    """The tags that this post ships now, or why it is held."""
    reads = reads if reads is not None else load_reads(cfg)
    now = now or cfg.host.now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)  # a time without a zone is UTC
    relevant, why = _relevant(cfg, led, post, reads.catalogue, reads.relevance)
    if why is not None:
        return TagLine([], _held(0, why))
    plat = post.platform.value
    active: list[tuple[float, str]] = []
    short: list[tuple[str, Activity]] = []
    for t in relevant:
        a = recent_activity(plat, t, store=reads.store, measurements=reads.measurements, now=now)
        if a.value is not None and a.value > 0:
            active.append((a.value, t))
        else:
            short.append((t, a))
    active.sort(key=lambda vt: (-vt[0], vt[1]))
    tags = [t for _v, t in active[:TAGS_PER_POST]]
    if len(tags) < TAGS_PER_POST:
        why = f"active on {plat}; {len(relevant)} name this clip; {_cause(plat, reads.store, short)}"
        return TagLine(tags, _held(len(tags), why), short)
    return TagLine(tags, None)


def demand(cfg: Config, led: Ledger, platform: Platform | str) -> dict[str, int]:
    """How many of the posts that are not out yet can ship each tag on `platform`, in the order of their slots."""
    catalogue, relevance = load_catalog(cfg), load_relevance(cfg)
    out: dict[str, int] = {}
    for p in sorted(led.posts.values(), key=lambda p: (p.scheduled_time or "~", p.id)):  # one without a slot comes last
        if p.state.value in _UNSENT and p.platform == platform:
            for t in _relevant(cfg, led, p, catalogue, relevance)[0]:
                out[t] = out.get(t, 0) + 1
    return out


def due_lines(cfg: Config, led: Ledger, reads: Reads, now: datetime) -> list[tuple[Post, TagLine]]:
    """The unsent posts due within seven days, the next first, each with its line as it stands now."""
    week = iso_z(now + timedelta(days=7))
    due = [p for p in led.posts.values() if p.state.value in _UNSENT and p.scheduled_time and p.scheduled_time <= week]
    due.sort(key=lambda p: p.scheduled_time or "")
    return [(p, tag_line(cfg, led, p, reads=reads, now=now)) for p in due]


def log_waiting(cfg: Config) -> None:
    """The last word of a pass on tags: for each platform the posts due within seven days (`<platform>_due`), and how
    many of them have no three tags yet (`<platform>`)."""
    counts: dict[str, int] = {}
    for post, line in due_lines(cfg, Ledger.load(cfg), load_reads(cfg), cfg.host.now()):
        plat = post.platform.value
        counts[plat] = counts.get(plat, 0) + (line.reason is not None)
        counts[f"{plat}_due"] = counts.get(f"{plat}_due", 0) + 1
    if counts:
        get_logger(cfg)("tags", "-", "waiting", level="info", **counts)


def _judge(source: Source | None, catalog: list[str], windows: dict[str, str], *, cfg: Config) -> dict[str, list[str]]:
    """Ask the model which of these names name something in each clip. An answer without a list of clips raises
    LlmSchemaError."""
    title, language = ((source.title or "").strip(), source.language or "") if source else ("", "")
    title_line = f"title: {title}\n" if title else ""
    clips = "\n".join(f"- id: {cid}\n  transcript: {text}" for cid, text in windows.items())
    prompt = (
        "You decide which of THIS video's hashtags name something in each clip a fan account reposts.\n"
        "A hashtag fits a clip when the clip shows or talks about it: a person, the event or case, "
        "the topic, or the genre.\n"
        "Use only hashtags from the list. Never write a new one.\n"
        f"{title_line}"
        f"language: {language}\n"
        f"hashtags: {' '.join(catalog)}\n"
        f"clips:\n{clips}\n"
        "Return every clip id with the hashtags that fit it, an empty list when none does."
    )
    said, _model = claude_json_meta(prompt, _Judgment.model_json_schema(), cfg=cfg)
    return {clip.id: ["".join(name.split()) for name in clip.names] for clip in answer_as(_Judgment, said).clips}


def _record(cfg: Config, sid: str, records: dict[str, list[str]], *, catalog_at: str, now: datetime) -> None:
    """Write down the judgments of one video's clips, under the file's lock."""
    with file_lock(cfg, cfg.control / (RELEVANCE_NAME + ".lock")):
        table = load_relevance(cfg)
        stamp = iso_z(now)
        for cid, tags in records.items():
            table[cid] = {"catalog_at": catalog_at, "tags": tags, "judged_at": stamp}
        table.pop(sid, None)
        write_json_atomic(relevance_path(cfg), table)


def _note_judge_failed(cfg: Config, sid: str, *, now: datetime) -> None:
    """Mark a video whose own call failed, so that the next pass takes another one and comes back to it (`retry_due`)."""
    with file_lock(cfg, cfg.control / (RELEVANCE_NAME + ".lock")):
        table = load_relevance(cfg)
        table[sid] = {"judge_failed_at": iso_z(now)}
        write_json_atomic(relevance_path(cfg), table)


def _clip_text(led: Ledger, clip_id: str) -> str:
    """Everything that is said in the clip, which the moment's `transcript_excerpt` is too short for. That one stands in
    where no line can be trusted."""
    m = led.moments.get(led.clips[clip_id].parent_id)
    if m is None:
        return ""
    src = led.sources.get(m.parent_id)
    text = ""
    if src is not None:  # the pick is the cut (fit_window only clamps it to the file's end)
        spans = list(m.segments) if m.segments and len(m.segments) >= 2 else None
        text = excerpt_for_window(src, m.start, m.end, spans=spans, max_chars=sys.maxsize)
    return (text or m.transcript_excerpt or "").strip()


def judge_relevance_if_due(
    cfg: Config, *, judge_fn: Judge | None = None, now: datetime | None = None
) -> dict[str, str | int]:
    """The step of a pass: ask the model about the clips of one video, the one whose next post is due first. A clip that
    the answer leaves out has no names, and so do all of them when the catalog is empty.

    It never raises: a file that cannot be read and a call that failed are logged and come back as {"error": …}. A
    video whose own call failed waits, so that another has its turn. A refusal of the plan or the login says nothing
    about the video, and a call that the breaker held is in the log already."""
    log = get_logger(cfg)
    try:
        now = now or cfg.host.now()
        led = Ledger.load(cfg)
        catalogue = load_catalog(cfg)
        cache = load_relevance(cfg)
        due: dict[str, tuple[str, set[str], Catalog]] = {}  # by video: its first slot, its clips and its names
        for p in led.posts.values():
            if p.state.value not in _UNSENT:
                continue
            clip = led.clips.get(p.parent_id)
            moment = led.moments.get(clip.parent_id) if clip else None
            sid = moment.parent_id if moment else ""
            row = catalogue.get(sid)
            if clip is None or not has_catalog(row):
                continue
            if not retry_due(cache.get(sid, {}).get("judge_failed_at"), now):
                continue
            if cache.get(clip.id, {}).get("catalog_at") == row["catalog_at"]:
                continue
            first, ids, _ = due.get(sid, ("~", set[str](), row))
            due[sid] = (min(first, p.scheduled_time or "~"), ids | {clip.id}, row)
        if not due:
            return {}
        sid = min(due, key=lambda s: (due[s][0], s))
        _, clips, row = due[sid]
        banned = artist_tag_norms(cfg.settings.FANOPS_ARTIST_NAME)
        catalog = [t for t in dedupe_norm(row["catalog"]) if t not in banned]
        clip_ids = sorted(clips)
        named: dict[str, list[str]] = {}
        if catalog:
            windows = {cid: _clip_text(led, cid) for cid in clip_ids}
            try:
                named = (judge_fn or partial(_judge, cfg=cfg))(led.sources.get(sid), catalog, windows)
            except LlmRateLimitError:  # says nothing about this video
                raise
            except _JUDGE_ERRORS:
                _note_judge_failed(cfg, sid, now=now)
                raise
        allowed = set(catalog)
        records = {cid: [t for t in dedupe_norm(named.get(cid, [])) if t in allowed] for cid in clip_ids}
        _record(cfg, sid, records, catalog_at=row["catalog_at"], now=now)
        omitted = sum(cid not in named for cid in clip_ids)
        log(
            "tag_relevance",
            sid,
            "judged",
            clips=len(clip_ids),
            named=sum(1 for v in records.values() if v),
            omitted=omitted if catalog else 0,
        )
        return {"source": sid, "clips": len(clip_ids)}
    except (*_JUDGE_ERRORS, ControlFileError, LockBusyError) as exc:
        if not isinstance(exc, LlmCallHeldError):  # the breaker has logged it
            log("tag_relevance", "-", "error", level="error", err=type(exc).__name__, detail=str(exc)[:160])
        return {"error": type(exc).__name__}
