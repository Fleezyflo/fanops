"""Which moments of a video become clips, and with which hook. `request_moments` asks the model to pick and `ingest_moments`
checks its picks; `request_moment_hooks` and `ingest_moment_hooks` do the same for the hook of each. New picks take the place
of the old ones, except where the video was asked for more: those come beside the clips that it has."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from pathlib import Path

from fanops.accounts import Account, Accounts
from fanops.agentstep import (
    clear_attempts,
    discard_gate,
    discard_gates_for,
    gate_keys_for,
    latest_request_id,
    read_request,
    read_response,
    write_request,
)
from fanops.config import Config
from fanops.control import load_guidance
from fanops.hookcheck import is_weak_hook
from fanops.ids import child_id
from fanops.keyframes import extract_keyframes
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import (
    AccountVoice,
    GoodClip,
    Moment,
    MomentDecision,
    MomentHookDecision,
    MomentHookRequest,
    MomentPick,
    MomentRequest,
    MomentState,
    PickAccount,
    Source,
    SourceErrorKind,
    SourceState,
    on_screen_hook,
)
from fanops.persona_directives import caption_directive, casting_directive
from fanops.prompts import _bounded_cue_span
from fanops.signals import filter_peaks_by_intensity
from fanops.speech_trust import excerpt_for_window, trusted_segments, window_has_trusted_speech
from fanops.transcribe_engine import asr_retry_marker
from fanops.window_math import fit_window, ranges_of

# M1b PASS 1: how many SOURCE stills the PICK author gets — a whole-source survey (a picking aid: judge
# which windows are visually strong). Bounded so the opus+vision call stays under the claude -p image
# ceiling.
_AUTHOR_FRAME_COUNT = 6
# M1b PASS 2: how many stills the HOOK author gets — sampled over the PICKED+FITTED window only (fewer
# than the survey: one window, the author's actual eyes for THIS clip's opening).
_HOOK_FRAME_COUNT = 3


def source_frames(cfg: Config, src: Source) -> list[str]:
    """Stills spread over the whole video: what the pick question shows, to judge which windows look strong. A video that is
    not on disk, or whose length nobody knows, has none, and the question goes without."""
    if not (src.source_path and os.path.exists(src.source_path) and (src.duration or 0) > 0):
        return []
    return extract_keyframes(cfg, src.id, src.source_path, 0.0, src.duration or 0.0, count=_AUTHOR_FRAME_COUNT)


def _pick_spans(pick) -> list[tuple[float, float]]:
    """S2: a segments==[] pick is a synthetic one-element [(start,end)] for segment-set comparisons."""
    if pick.segments:
        return list(pick.segments)
    return [(pick.start, pick.end)]


def _frame_counts_for_spans(n: int, spans: list[tuple[float, float]]) -> list[int]:
    """Distribute `n` hook stills across spans by length (total budget, NOT per-span n)."""
    weights = [e - s for s, e in spans]
    total = sum(weights)
    if total <= 0 or n <= 0:
        return [0] * len(spans)
    raw = [n * w / total for w in weights]
    counts = [int(x) for x in raw]
    rem = n - sum(counts)
    order = sorted(range(len(spans)), key=lambda i: (raw[i] - int(raw[i]), weights[i]), reverse=True)
    for j in range(rem):
        counts[order[j % len(order)]] += 1
    return counts


def moment_frames(cfg: Config, src: Source, m: Moment) -> list[str]:
    """Stills of what the moment's clip shows: what its hook question and its caption question show. A clip joined from
    several ranges shares them out by the length of each."""
    if not (src.source_path and os.path.exists(src.source_path) and (src.duration or 0) > 0):
        return []
    spans = ranges_of(m, src.duration)
    frames: list[str] = []
    for (start, end), count in zip(spans, _frame_counts_for_spans(_HOOK_FRAME_COUNT, spans), strict=True):
        if count > 0:
            frames.extend(extract_keyframes(cfg, src.id, src.source_path, start, end, count=count))
    if not frames:
        window = f"{m.start:.2f}-{m.end:.2f}"
        get_logger(cfg)("source", src.id, "hook_window_frames_empty", level="warning", window=window)
    return frames


def _content_token(start: float, end: float, segments: list[tuple[float, float]]) -> str:
    """S2: bare envelope token for single-window; segment-hash suffix when spans present."""
    from fanops.ids import _hash

    base = f"{start:.2f}-{end:.2f}"
    if segments:
        span_key = "|".join(f"{s:.2f}-{e:.2f}" for s, e in segments)
        return f"{base}\x1f{_hash('seg', span_key)}"
    return base


def _token(pick: MomentPick) -> str:
    return _content_token(pick.start, pick.end, pick.segments or [])


def _owned_moment_id(source_id: str, owner: str | None, token: str) -> str:
    """P3: owner handle in the id so two personas at the same timecode yield two moments. owner=None
    -> bare-token id (persona-blind picks stay byte-identical to the pre-P3 construction)."""
    if owner is None:
        return child_id("moment", source_id, token)
    return child_id("moment", source_id, f"{owner}\x1f{token}")


def _hook_gate_key(source_id: str, m: Moment) -> str:
    owner = (m.affinities or [None])[0]
    return f"{source_id}.{owner}.{m.content_token}" if owner else f"{source_id}.{m.content_token}"


def _peak_in_window(p, cs: float, ce: float) -> bool:
    """True iff a signal peak's timecode falls in [cs,ce]. Fail-open PER PEAK: a malformed peak (not a
    dict, missing/non-numeric `t`) is simply excluded, never an exception — a bad peak must not error the
    whole source's hook gate (the never-wedge contract)."""
    try:
        return isinstance(p, dict) and cs <= float(p.get("t")) <= ce
    except (TypeError, ValueError):
        return False


def _peak_in_segments(p, segments: list[tuple[float, float]]) -> bool:
    """True iff a peak's timecode falls inside any supercut span. Fail-open per peak (same contract)."""
    try:
        t = float(p.get("t"))
        return isinstance(p, dict) and any(s <= t <= e for s, e in segments)
    except (TypeError, ValueError):
        return False


# ffprobe durations round; a pick may overrun probed EOF by this much before it's "past the end".
_EOF_TOLERANCE_S = 0.5
# two picks overlapping by more than this fraction of the SHORTER window are near-duplicate clips;
# keep the first (start-ordered), drop the later. The cross-pick guard validate_pick can't do.
_MAX_OVERLAP_FRAC = 0.5
_CUE_PREC = 3  # same as fanops.prompts._CUE_PREC — printed cue timestamps


def _cue_edge_sets(src: Source) -> tuple[set[float], set[float]]:
    """Where the trusted lines of the transcript begin and end. A pick starts at one of the first and ends at one of the
    second, so a video without any can get no pick."""
    starts: set[float] = set()
    ends: set[float] = set()
    for s in trusted_segments(src.transcript, src_lang=src.language):
        span = _bounded_cue_span(s.get("start"), s.get("end"), src.duration)
        if span is None:
            continue
        st, en = span
        starts.add(st)
        ends.add(en)
    return starts, ends


def _spans_overlap(a: tuple[float, float], b: tuple[float, float]) -> bool:
    overlap = min(a[1], b[1]) - max(a[0], b[0])
    if overlap <= 0:
        return False
    return overlap > _MAX_OVERLAP_FRAC * min(a[1] - a[0], b[1] - b[0])


def _picks_overlap(p: MomentPick, q: MomentPick) -> bool:
    """S2: overlap on SEGMENT SETS ([] coerced to [(start,end)] — single-window byte-identical)."""
    for sa in _pick_spans(p):
        for sb in _pick_spans(q):
            if _spans_overlap(sa, sb):
                return True
    return False


def _pick_owner(p: MomentPick) -> str | None:
    """The pick's single owner handle — matches ingest's `(pick.personas or [None])[0]`. None = persona-blind."""
    return (p.personas or [None])[0]


def _drop_overlaps(picks: list[MomentPick]) -> list[MomentPick]:
    """WITHIN-OWNER near-duplicate filter (MOL-169): keep start-ordered picks, dropping any whose segment
    set overlaps an already-kept pick OF THE SAME OWNER by more than _MAX_OVERLAP_FRAC of the shorter span.
    Two DIFFERENT owners overlapping in time are two legitimate moments (single-owner rebuild) — never
    cross-owner dropped. Keeps the FIRST of a same-owner overlapping pair; persona-blind picks share the
    None owner (byte-identical to the pre-owner dedup)."""
    kept_by_owner: dict[str | None, list[MomentPick]] = {}
    out: list[MomentPick] = []
    for p in sorted(picks, key=lambda x: (x.start, x.end)):
        peers = kept_by_owner.setdefault(_pick_owner(p), [])
        if not any(_picks_overlap(p, q) for q in peers):
            peers.append(p)
            out.append(p)
    return out


def validate_pick(pick: MomentPick, src: Source) -> str | None:
    """Why the pick cannot be cut from this video, or None when it can. It has no shortest or longest length. It must begin
    and end where a trusted line does, and say why it was picked."""
    if not (math.isfinite(pick.start) and math.isfinite(pick.end)):
        return f"non-finite timestamp ({pick.start}->{pick.end})"
    if pick.end <= pick.start:
        return f"end<=start ({pick.start}->{pick.end})"
    if pick.start < 0:
        return f"start<0 ({pick.start})"
    # A video whose length nobody knows has nothing to compare with.
    if src.duration and pick.end > src.duration + _EOF_TOLERANCE_S:
        return f"end>{src.duration} ({pick.end})"
    if not (pick.reason or "").strip():
        return "blank reason"
    if (pick.transcript_excerpt or "").strip() and not window_has_trusted_speech(src, pick.start, pick.end):
        return "no trusted speech"
    starts, ends = _cue_edge_sets(src)
    if not starts:
        return "no trusted speech"
    for s, e in _pick_spans(pick):
        if round(float(s), _CUE_PREC) not in starts:
            return "start not a cue start"
        if round(float(e), _CUE_PREC) not in ends:
            return "end not a cue end"
    return None


def _usable_picks(cfg: Config, src: Source, picks: list[MomentPick], account: str) -> tuple[list[MomentPick], set[str]]:
    """The picks that can be cut, and why the others cannot. The log has a line for each of those."""
    usable: list[MomentPick] = []
    refused: set[str] = set()
    for pick in picks:
        why = validate_pick(pick, src)
        if why is None:
            usable.append(pick)
            continue
        refused.add(why)
        window = f"{pick.start:.2f}-{pick.end:.2f}"
        log = get_logger(cfg)
        log("moments", src.id, "pick_refused", level="warning", account=account, window=window, reason=why)
    return usable, refused


# AGENT-2: the pick prompt must stay under the claude -p context ceiling. A long source's whole transcript
# can blow the prompt and wedge the gate. Bound it to a char budget, SAMPLING segments near a signal peak (the
# picker reads signals to find energy, so keep the segments around them) and dropping the rest with a marker. A
# transcript already under budget is returned UNCHANGED (small inputs byte-identical).
_TRANSCRIPT_CHAR_BUDGET = 60000  # generous: a real talk source fits; a pathological one is trimmed, not wedged


def _is_num(v) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _bounded_transcript(
    transcript: list, peaks: list, *, src_lang=None, cfg=None, source_id: str | None = None
) -> tuple:
    """Return (segments_to_send, dropped_count). Keeps segments whose [start,end] midpoint is nearest a peak's
    `t` until the char budget is spent; preserves chronological order. Empty/under-budget -> (transcript, 0).
    Full-trust segments only — untrusted ASR is dropped before budgeting."""
    raw = transcript or []
    segs = trusted_segments(raw, src_lang=src_lang)
    dropped_untrusted = len(raw) - len(segs)
    if dropped_untrusted and cfg:
        get_logger(cfg)("source", source_id or "-", "speech_untrusted_dropped", count=dropped_untrusted)
    if sum(len(str(s.get("text", ""))) for s in segs) <= _TRANSCRIPT_CHAR_BUDGET:
        return segs, 0
    pts = sorted({float(p.get("t")) for p in (peaks or []) if isinstance(p, dict) and _is_num(p.get("t"))})

    def _near(s):
        try:
            mid = (float(s.get("start", 0)) + float(s.get("end", 0))) / 2
        except (TypeError, ValueError):
            return 1e9
        return min((abs(mid - t) for t in pts), default=0.0)

    ranked = sorted(enumerate(segs), key=lambda it: _near(it[1]))  # nearest-peak first, stable on index
    spent, keep_idx = 0, set()
    for i, s in ranked:
        c = len(str(s.get("text", "")))
        if spent + c > _TRANSCRIPT_CHAR_BUDGET:
            break
        spent += c
        keep_idx.add(i)
    kept = [s for i, s in enumerate(segs) if i in keep_idx]  # restore chronological order
    return kept, len(segs) - len(kept)


def _pick_account(a: Account) -> PickAccount:
    """What the pick question is told about one account (`prompts.pick_lens`)."""
    wants = casting_directive(a)
    return PickAccount(
        handle=a.handle, voice=caption_directive(a), select_rule=wants.select_rule, scope_lens=wants.scope_lens
    )


def _targeted_active_accounts(led: Ledger, cfg: Config, source_id: str, accounts):
    """Batch target_accounts ∩ active accounts when casting ON; None -> legacy bare gate (casting OFF /
    accounts None / no actives). Directive is NOT a filter — directive-less actives still get a gate."""
    if accounts is None or not cfg.account_casting:
        return None
    actives = list(accounts.active())
    if not actives:
        return None
    src = led.sources.get(source_id)
    tgt: list[str] = []
    if src and getattr(src, "batch_id", None):
        b = led.get_batch(src.batch_id)
        if b is not None:
            tgt = list(b.target_accounts or [])
    if not tgt:
        return actives
    want = set(tgt)
    return [a for a in actives if a.handle in want]


def _taken(led: Ledger, src: Source, account: Account | None) -> list[tuple[float, float]]:
    """The ranges of the video that an account has as clips. A moment that belongs to nobody is everybody's."""
    return [
        span
        for m in led.moments_of(src.id)
        if m.state is not MomentState.retired
        and (account is None or not m.affinities or account.handle in m.affinities)
        for span in ranges_of(m, src.duration)
    ]


def nothing_more(led: Ledger, cfg: Config, source_id: str, reason: str) -> Ledger:
    """A video that was asked for more clips gave none: it goes back to the clips that it has."""
    get_logger(cfg)("amplify", source_id, "minted", new=0, reason=reason)
    led.set_source_state(source_id, SourceState.moments_decided)
    return led


def request_moments(
    led: Ledger,
    cfg: Config,
    source_id: str,
    accounts: Accounts | None = None,
    *,
    more_like: Mapping[str, list[Moment]] | None = None,
) -> Ledger:
    """Ask which moments of a video to cut: one question for each account the video is for, or a single one where accounts do
    not choose for themselves. `more_like` asks for more of a video that has clips: by account, those that viewers wanted."""
    src = led.sources[source_id]
    discard_gates_for(cfg, "moments", source_id)
    if not _cue_edge_sets(src)[0]:
        reason = "it has no trusted speech, so no pick could be used"
        if more_like:
            return nothing_more(led, cfg, source_id, reason)
        led.stop_source(cfg, source_id, SourceErrorKind.no_speech, reason)
        return led
    frames = source_frames(cfg, src)
    peaks = src.signal_peaks or []
    targets = _targeted_active_accounts(led, cfg, source_id, accounts)
    if more_like and targets:
        targets = [a for a in targets if a.handle in more_like]
    if targets == []:
        get_logger(cfg)("source", source_id, "no_targeted_active_accounts", level="warning")
        led.set_source_state(source_id, SourceState.moments_empty, error_reason="none of its accounts is active")
        return led
    for a in targets or [None]:
        shown = peaks if a is None else filter_peaks_by_intensity(peaks, a.intensity or None)
        transcript, dropped = _bounded_transcript(
            src.transcript or [], shown, src_lang=src.language, cfg=cfg, source_id=source_id
        )
        if dropped:
            total = len(src.transcript or [])
            get_logger(cfg)(
                "source", source_id, "transcript_truncated", dropped=dropped, total=total, handle=a and a.handle
            )
        wanted = [m for handle, ms in (more_like or {}).items() if a is None or a.handle == handle for m in ms]
        question = MomentRequest(
            duration=src.duration or 0.0,
            transcript=transcript,
            transcript_total=len(src.transcript or []),
            signal_peaks=shown,
            language=src.language,
            guidance=load_guidance(cfg),
            frames=frames,
            account=a and _pick_account(a),
            more_like=[GoodClip(ranges=ranges_of(m, src.duration), reason=m.reason) for m in wanted],
            taken=_taken(led, src, a) if wanted else [],
        )
        key = source_id if a is None else f"{source_id}.{a.handle}"
        write_request(cfg, kind="moments", key=key, payload=question.model_dump())
    led.set_source_state(source_id, SourceState.moments_requested)
    return led


def _reconcile_valid_picks(
    led: Ledger, cfg: Config, source_id: str, deduped: list[MomentPick], *, more: bool
) -> Ledger:
    """Make the picks the moments of the video, or with `more` add them to those it has. Their hooks are asked for next."""
    keep: dict[str, Moment] = {}
    owner_n: dict[str, int] = {}
    for pick in deduped:
        o = _pick_owner(pick) or ""
        owner_n[o] = owner_n.get(o, 0) + 1
    if owner_n:
        get_logger(cfg)("source", source_id, "owner_picks", **owner_n)
    src = led.sources[source_id]
    log = get_logger(cfg)
    for pick in deduped:
        token = _token(pick)
        owner = (pick.personas or [None])[0]
        mid = _owned_moment_id(source_id, owner, token)
        excerpt = excerpt_for_window(src, pick.start, pick.end) or ""
        llm_excerpt = (pick.transcript_excerpt or "").strip()
        if llm_excerpt and not excerpt:
            log("source", source_id, "excerpt_overwritten", token=token)
        keep[mid] = Moment(
            id=mid,
            parent_id=source_id,
            state=MomentState.picked,
            content_token=token,
            start=pick.start,
            end=pick.end,
            reason=pick.reason,
            transcript_excerpt=excerpt,
            signal_score=pick.signal_score,
            affinities=list(pick.personas),
            segments=list(pick.segments),
            peaks_in_window=sum(_peak_in_segments(p, _pick_spans(pick)) for p in src.signal_peaks or []),
        )
    log("moments", source_id, "picked", picks=len(keep), peaks=sum(m.peaks_in_window for m in keep.values()))
    if more:
        for m in keep.values():
            discard_gate(cfg, "moment_hooks", _hook_gate_key(source_id, m))
        n = led.reconcile_moments(source_id, keep | {m.id: m for m in led.moments_of(source_id)})
        log("amplify", source_id, "minted", new=n["new"])
    else:
        discard_gates_for(cfg, "moment_hooks", f"{source_id}.")
        n = led.reconcile_moments(source_id, keep)
        log("moments", source_id, "replaced", new=n["new"], kept=n["kept"], dropped=n["dropped"], waiting=n["waiting"])
    led.set_source_state(source_id, SourceState.picks_decided)
    return led


def _sanitize_source_title(raw: str | None) -> str | None:
    from fanops.text import sanitize_generated_text

    t = sanitize_generated_text(raw, max_words=8)
    return t[:80] if t else None


def _maybe_stamp_source_title(led: Ledger, source_id: str, dec: MomentDecision) -> None:
    src = led.sources[source_id]
    if src.title is not None:
        return
    title = _sanitize_source_title(dec.source_title)
    if title:
        src.title = title


def _ingest_moments_dotted(led: Ledger, cfg: Config, source_id: str, keys: list[str]) -> Ledger:
    """Atomic union over per-account pick gates — owner from key, personas pinned to owner."""
    src = led.sources[source_id]
    all_picks: list[MomentPick] = []
    refused: set[str] = set()
    log = get_logger(cfg)
    prefix = f"{source_id}."
    for key in sorted(keys):
        dec = read_response(cfg, "moments", key, MomentDecision)
        if dec is None:
            return led
        _maybe_stamp_source_title(led, source_id, dec)
        owner = key.removeprefix(prefix)
        for pick in dec.picks:
            echoed = _pick_owner(pick)
            if echoed and echoed != owner:
                log("moments", f"{source_id}.{owner}", "owner_mismatch", level="warning", echoed=echoed)
        stamped = [pick.model_copy(update={"personas": [owner]}) for pick in dec.picks]
        usable, why = _usable_picks(cfg, src, stamped, owner)
        all_picks.extend(usable)
        refused |= why
        log("moments", f"{source_id}.{owner}", "contrib", n=len(usable), refused=len(stamped) - len(usable))
    return _settle_picks(led, cfg, source_id, all_picks, refused, more=asked_for_more(cfg, keys[0]))


def asked_for_more(cfg: Config, key: str) -> bool:
    """Whether a pick question asked for more clips, beside those that the video has."""
    return bool(read_request(cfg, "moments", key, MomentRequest).more_like)


def _new_scene(led: Ledger, src: Source, pick: MomentPick) -> bool:
    """Whether the pick shows something else than the clips that the account has from this video."""
    mine = [m for m in led.moments_of(src.id) if m.state is not MomentState.retired]
    owner = _pick_owner(pick)
    had = [span for m in mine if owner in (m.affinities or [owner]) for span in ranges_of(m, src.duration)]
    return not any(_spans_overlap(new, old) for new in _pick_spans(pick) for old in had)


def _settle_picks(
    led: Ledger, cfg: Config, source_id: str, picks: list[MomentPick], refused: set[str], *, more: bool
) -> Ledger:
    """What becomes of a video whose pick questions are all answered: its picks become moments, or it stops. When every
    pick was refused, or there was none, the model is not asked again before somebody presses Try again in the Library.
    A video that was asked for `more` keeps what it has, and takes only scenes that are no clip yet."""
    deduped = _drop_overlaps(picks)
    if more:
        deduped = [p for p in deduped if _new_scene(led, led.sources[source_id], p)]
    if len(deduped) < len(picks):
        get_logger(cfg)("source", source_id, "overlaps_dropped", count=len(picks) - len(deduped))
    if deduped:
        return _reconcile_valid_picks(led, cfg, source_id, deduped, more=more)
    if more:
        return nothing_more(led, cfg, source_id, "; ".join(sorted(refused)) or "no other scene")
    if refused:
        led.stop_source(cfg, source_id, SourceErrorKind.refused, f"no pick could be used: {'; '.join(sorted(refused))}")
    else:
        get_logger(cfg)("source", source_id, "zero_moments", level="warning")
        led.set_source_state(source_id, SourceState.moments_empty, error_reason="the model found nothing to pick")
    return led


def ingest_moments(led: Ledger, cfg: Config, source_id: str) -> Ledger:
    """M1b PASS 1 ingest — validate + reconcile picks into `picked` moments. Per-account gates aggregate
    atomically when `{source_id}.*` keys exist; else the legacy bare source gate (casting OFF)."""
    dotted = gate_keys_for(cfg, "moments", f"{source_id}.")
    if dotted:
        return _ingest_moments_dotted(led, cfg, source_id, dotted)
    dec = read_response(cfg, "moments", source_id, MomentDecision)
    if dec is None:
        return led
    _maybe_stamp_source_title(led, source_id, dec)
    picks, refused = _usable_picks(cfg, led.sources[source_id], dec.picks, "-")
    return _settle_picks(led, cfg, source_id, picks, refused, more=asked_for_more(cfg, source_id))


def _hook_account(m: Moment, accounts: Accounts | None) -> AccountVoice | None:
    """The account the moment is for, as the hook question names it (`prompts.account_voice`). None when it is for no account
    or that one has no voice: then the hook is written in nobody's."""
    if accounts is None or not m.affinities:
        return None
    for a in accounts.active():
        if a.handle == m.affinities[0] and (voice := caption_directive(a)):
            return AccountVoice(handle=a.handle, voice=voice)
    return None


def hooks_so_far(cfg: Config, source_id: str) -> list[str]:
    """The hooks that this video's other clips have got already. Its questions are asked one after the other."""
    keys = gate_keys_for(cfg, "moment_hooks", f"{source_id}.")
    answers = (read_response(cfg, "moment_hooks", key, MomentHookDecision) for key in keys)
    return [hook for answer in answers if answer is not None and (hook := on_screen_hook(answer.hook))]


def source_needs_asr_retry(led: Ledger, cfg: Config, source_id: str) -> bool:
    """A picked window has no trusted speech, and the video was transcribed without separating its voice from the music:
    doing that now may find the words that the hook question needs. Once per video."""
    src = led.sources[source_id]
    if not cfg.isolate_vocals or src.vocals or not (src.source_path and os.path.exists(src.source_path)):
        return False
    stem_mp3 = cfg.agent_io / "transcripts" / f"{Path(src.source_path).stem}.mp3"
    if stem_mp3.exists() or asr_retry_marker(cfg, src.source_path).exists():
        return False
    return any(
        not window_has_trusted_speech(src, *fit_window(m.start, m.end, src.duration))
        for m in led.moments_in_state(MomentState.picked)
        if m.parent_id == source_id
    )


def request_moment_hooks(led: Ledger, cfg: Config, source_id: str, accounts=None) -> Ledger:
    """M1b PASS 2 request — open ONE frame-seeing hook gate per `picked` moment of this source. Each
    request carries the picked WINDOW + stills extracted over that window (fit_window — the same cut the
    renderer makes), plus the per-account personas (the hook-authoring context that used to ride the
    single-pass gate). Write-ONCE per moment (guard: a request already on disk is never
    re-stamped, so an in-flight answer is never invalidated). The source stays `picks_decided`;
    ingest_moment_hooks promotes it once every pick's hook has landed.

    A question is asked once: whatever its answer says is final, an empty one included. The author gets a LIVE transcript
    excerpt (trust recomputed)."""
    src = led.sources[source_id]
    guidance = load_guidance(cfg)
    for m in list(led.moments.values()):
        if m.parent_id != source_id or m.state is not MomentState.picked:
            continue
        key = _hook_gate_key(source_id, m)
        if latest_request_id(cfg, "moment_hooks", key) is not None:
            continue  # write-ONCE: never re-stamp an existing (pending/answered) gate
        owner = (m.affinities or [None])[0]
        if owner:
            discard_gate(cfg, "moment_hooks", f"{source_id}.{m.content_token}")
        cs, ce = fit_window(m.start, m.end, src.duration)
        env_peaks = [p for p in (src.signal_peaks or []) if _peak_in_window(p, cs, ce)]
        if m.segments:
            span_peaks = [p for p in (src.signal_peaks or []) if _peak_in_segments(p, m.segments)]
            peaks = span_peaks if span_peaks else env_peaks  # fail-open to envelope peaks
        else:
            peaks = env_peaks
        # The envelope [start, end] covers the gaps. A supercut renders the spans.
        rendered = list(m.segments) or None
        excerpt = excerpt_for_window(src, cs, ce, spans=rendered)
        stored = m.transcript_excerpt or ""
        if rendered:
            if excerpt != stored:
                led.moments[m.id] = m.model_copy(update={"transcript_excerpt": excerpt})
                m = led.moments[m.id]
        elif excerpt and excerpt != stored:
            led.moments[m.id] = m.model_copy(update={"transcript_excerpt": excerpt})
            m = led.moments[m.id]
        question = MomentHookRequest(
            start=m.start,
            end=m.end,
            reason=m.reason,
            transcript_excerpt=excerpt if rendered else (excerpt or m.transcript_excerpt),
            language=src.language,
            guidance=guidance,
            frames=moment_frames(cfg, src, m),
            signal_peaks=peaks,
            account=_hook_account(m, accounts),
        )
        write_request(cfg, kind="moment_hooks", key=key, payload=question.model_dump())
    return led


def _hook_lang_base(text: str) -> str | None:
    """Detect base language of a short hook string via Unicode script analysis (mirrors caption._lang_base).
    Arabic-script majority (>40% of alphabetic chars in U+0600-U+06FF) → 'ar'; Latin-only → 'en';
    None for indeterminate (no alpha chars at all). Reliable ONLY for the Arabic vs. Latin split."""
    alpha = sum(1 for c in text if c.isalpha())
    if not alpha:
        return None
    ar = sum(1 for c in text if "\u0600" <= c <= "\u06ff")
    return "ar" if ar / alpha > 0.4 else "en"


def _hook_script_mismatch(hook: str, src_lang: str) -> bool:
    """True when the hook script contradicts a source language this detector can name.

    `_hook_lang_base` only splits Arabic vs everything else, and labels the rest `en`.
    Comparing that label with `!=` to a whisper code (`fr`, `es`, `zh`, …) nulls a Latin
    hook on every file that is not exactly `en`. `en` and `ar` stay exact. Any other
    source code: an Arabic-script hook is still a mismatch; a non-Arabic hook is not
    evidence of English and is kept. A missing source language is handled by the caller."""
    hook_lang = _hook_lang_base(hook)
    if hook_lang is None:
        return False
    if src_lang in ("ar", "en"):
        return hook_lang != src_lang
    return hook_lang == "ar"


def ingest_moment_hooks(led: Ledger, cfg: Config, source_id: str, accounts=None) -> Ledger:
    """M1b PASS 2 ingest — apply the window-grounded hooks to a source's `picked` moments and promote them
    to `decided`. ATOMIC PER SOURCE (review fix): we wait until EVERY pick's gate has a valid answer, then
    author all of them in ONE deterministic (start,end)-ordered pass — exactly like the old single-pass
    ingest_moments. Doing it incrementally (a pick promotes the instant its own gate lands) made the
    cross-clip + opening-template dedup ORDER-DEPENDENT (an exact dup could ship twice, or a different
    pick get stripped, by pure response-arrival order). While any pick is still pending the source stays
    `picks_decided` (VISIBLE in awaiting.moment_hooks — never a silent wedge). A null author hook promotes
    CLEAN (hook=None) through the dedup loop — never a retry wedge."""
    picked = sorted(
        [m for m in led.moments.values() if m.parent_id == source_id and m.state is MomentState.picked],
        key=lambda m: (m.start, m.end),
    )  # stable pick order -> deterministic dedup
    if not picked:
        return led
    # ATOMIC: gather every pick's decision first; if ANY hasn't landed (read_response None), wait — no
    # partial promotion, so the dedup below always sees the WHOLE source at once (order-independent).
    decisions: dict[str, MomentHookDecision] = {}
    for m in picked:
        dec = read_response(cfg, "moment_hooks", _hook_gate_key(source_id, m), MomentHookDecision)
        if dec is None:
            return led  # not all hooks in yet -> leave the source picks_decided
        decisions[m.id] = dec
    # Cross-clip hook de-dup: seed `used` from every other clip's hook (an EXACT repeat reads like a bot);
    # `cluster_used` (the opening-template scope) starts empty and accumulates within THIS atomic pass —
    # byte-identical to the old single-pass loop. Both grow as we accept hooks in pick order.
    from fanops.caption_ingest import (
        _lang_base,
        brand_risk_flag,
    )  # function-local: avoids module cycle; _lang_base for lang gate

    src_lang = _lang_base(led.sources[source_id].language if source_id in led.sources else None)
    used = {(m.hook or "").strip().lower() for m in led.moments.values() if m.hook and m.id not in decisions}
    cluster_used: set[str] = set()
    for m in picked:
        dec = decisions[m.id]
        hook = on_screen_hook(dec.hook)
        hook_removed = None
        # Reject only MECHANICAL slop (is_weak_hook: exact cross/within-source dup, opening-template cluster)
        # OR an off-BRAND hook (brand_risk_flag). RF5: the post-generation PERSPECTIVE strip is REMOVED — the
        # generator owns perspective now (viewer-POV demos/echoes/voice), so a third-person hook
        # is NOT nulled here; any stray one is caught in Studio Review, never stripped at ingest. The stripped
        # (mechanical/brand) hook is still PRESERVED so Review can restore it.
        if hook and (
            is_weak_hook(hook, used, cluster_scope=cluster_used) or brand_risk_flag(hook)
        ):  # HIGH (audit): the burned hook gets the SAME brand-risk screen captions get
            hook_removed = hook
            hook = None  # ...the clip still ships CLEAN by default
        if hook and (not src_lang or _hook_script_mismatch(hook, src_lang)):
            hook_removed = hook
            hook = None  # unknown language or wrong script → ships CLEAN
        if hook:
            used.add(hook.lower())
            cluster_used.add(hook.lower())
            clear_attempts(cfg, "moment_hooks", _hook_gate_key(source_id, m))
        led.moments[m.id] = m.model_copy(update={"hook": hook, "hook_removed": hook_removed})
        led.set_moment_state(m.id, MomentState.decided)
    led.set_source_state(source_id, SourceState.moments_decided)  # every pick's hook landed atomically
    return led
