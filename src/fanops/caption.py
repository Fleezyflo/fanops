"""Caption stage. request_captions() asks the agent for a per-surface caption set (different
wording per surface — opsec + platform fit). An answer must have a sentence for every one of them, else the
responder asks again (`caption_ingest.unanswered`), and give_up_captions() ends a question that failed three times.
ingest_captions() stores the sentences keyed by the documented 'account/platform' contract (FIX F43) and
runs the brand-risk HOLD in BOTH English and Arabic (FIX F33)."""

from __future__ import annotations

import json
import logging
import os

from fanops.agentstep import read_response, request_path, write_request
from fanops.caption_ingest import _lang_base, _request_surfaces, brand_risk_flag, is_tags_only_caption
from fanops.config import Config
from fanops.control import load_guidance
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import CaptionSet, ClipState, Platform
from fanops.persona_directives import caption_directive

logger = logging.getLogger(__name__)

# P2 coherent variations. The CHEAP-TEXT axes a justified variant may move (render-expensive frame/
# length axes are a P4-gated follow-up, NOT here).
VARIATION_AXES = ("hook_string", "caption_angle", "hook_placement")


def _surface_str(account: str, platform: Platform) -> str:
    return f"{account}/{platform.value}"  # the documented lookup contract


def caption_request_stale(cfg: Config, clip_id: str, want_surfaces: list[tuple[str, Platform]]) -> bool:
    """True when the on-disk caption gate must be (re)opened: no request yet, or the requested surface
    set no longer matches what casting would ask for now (e.g. IG surfaces added after a TikTok-only
    request), or any surface lacks the request-record platform key (legacy hand-edited request).
    A current request awaiting an answer is NOT stale — the responder still needs to land."""
    want = {_surface_str(a, p) for a, p in want_surfaces}
    if not want:
        return False
    if not request_path(cfg, "captions", clip_id).exists():
        return True
    try:
        asked = _request_surfaces(cfg, clip_id)
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as exc:  # unreadable, or of another shape
        logger.warning("caption staleness: request surfaces unreadable for %s (%s); regenerating", clip_id, exc)
        return True
    if set(asked) != want:
        return True
    if not all(asked.values()):  # missing platform -> regenerate next pass
        return True
    try:
        req = json.loads(request_path(cfg, "captions", clip_id).read_text())
    except (OSError, ValueError) as exc:
        logger.warning("caption staleness: request unreadable for %s (%s); regenerating", clip_id, exc)
        return True
    led = Ledger.load(cfg)
    clip = led.clips.get(clip_id)
    moment = led.moments.get(clip.parent_id) if clip is not None else None
    src = led.sources.get(moment.parent_id) if moment is not None else None
    # A text-only caption request (no frames list) cannot see this clip. The source file is
    # on disk, so the next refresh rewrites the window-and-frames request. write_request mints
    # a new request_id and unlinks the old response. An empty list is the honest probe result.
    if isinstance(req.get("frames"), list) or src is None:
        return False
    return bool(src.source_path and os.path.exists(src.source_path))


def request_captions(
    led: Ledger, cfg: Config, clip_id: str, surfaces: list[tuple[str, Platform]], accounts=None
) -> Ledger:
    clip = led.clips[clip_id]
    moment = led.moments[clip.parent_id]
    src = led.sources[moment.parent_id]
    # Same window the hook gate already builds: fitted cut, in-window peaks, live excerpt, window stills.
    # The caption sentence stays the model's sentence — moment.hook is not copied and no caption hook field.
    from fanops.moments import _peak_in_segments, _peak_in_window, _window_frames
    from fanops.speech_trust import excerpt_for_window
    from fanops.window_math import fit_window

    cs, ce = fit_window(moment.start, moment.end, src.duration)
    raw_peaks = src.signal_peaks or []
    env_peaks = [p for p in raw_peaks if _peak_in_window(p, cs, ce)]
    if moment.segments:
        span_peaks = [p for p in raw_peaks if _peak_in_segments(p, moment.segments)]
        peaks = span_peaks if span_peaks else env_peaks
    else:
        peaks = env_peaks
    segs = list(moment.segments) if moment.segments else None
    rendered = segs if segs and len(segs) >= 2 else None
    excerpt = excerpt_for_window(src, cs, ce, spans=rendered or None)
    stored = moment.transcript_excerpt or ""
    if rendered:
        if excerpt != stored:
            led.moments[moment.id] = moment.model_copy(update={"transcript_excerpt": excerpt})
            moment = led.moments[moment.id]
    elif excerpt and excerpt != stored:
        led.moments[moment.id] = moment.model_copy(update={"transcript_excerpt": excerpt})
        moment = led.moments[moment.id]
    frames = _window_frames(cfg, src, cs, ce, segments=segs)
    # Per-surface persona (the UI-set fan voice). Rides the payload so it survives to ingest (which reads the
    # request back). Absent registry / None value -> no key (byte-identical to before).
    personas = {a.handle: caption_directive(a) for a in accounts.accounts} if accounts is not None else {}
    payload = {
        "clip_id": clip_id,
        "start": moment.start,
        "end": moment.end,
        "reason": moment.reason,
        "transcript_excerpt": excerpt if rendered else (excerpt or moment.transcript_excerpt),
        "signal_peaks": peaks,
        "frames": frames,
        "language": src.language,
        "guidance": load_guidance(cfg),
        "surfaces": [
            {
                "surface": _surface_str(acct, plat),
                "platform": plat.value,
                **({"persona": pv} if (pv := personas.get(acct)) else {}),
            }
            for acct, plat in surfaces
        ],
    }
    write_request(cfg, kind="captions", key=clip_id, payload=payload)
    led.set_clip_state(clip_id, ClipState.captions_requested)
    return led


def ingest_captions(led: Ledger, cfg: Config, clip_id: str) -> Ledger:
    """Store the answered sentence of every channel that was asked for. One in another language than the video's, or one
    that the brand check flags, parks the clip for a person to look at (`release_clip`). An answer takes nothing away: a
    channel it says nothing for keeps its sentence, or is asked for again."""
    cs = read_response(cfg, "captions", clip_id, CaptionSet)
    if cs is None:
        return led  # pending or stale
    clip = led.clips[clip_id]
    # the clip's source language is the contract the caption must match (AUDIT H5).
    src = led.sources.get(led.moments[clip.parent_id].parent_id)
    language = src.language if src else None
    asked = _request_surfaces(cfg, clip_id)  # what surfaces did we ask for? (the request is the truth)
    held_reason = None
    for item in cs.items:
        if item.surface not in asked or is_tags_only_caption(item.caption):
            continue
        # AUDIT H5: a caption declared in a language other than the source's is held for a human
        # (conservative — hold the WHOLE clip on first mismatch). Compare on the BASE language
        # subtag (en-US == EN == en) so a region/casing variant is NOT a false mismatch (Phase-C
        # adversarial finding). Only compare when BOTH languages are known. RESIDUAL (documented,
        # mitigated at the prompt — see prompts.caption_prompt): a None item.language is treated as
        # "not a declared mismatch" and passes — blanket-holding undeclared captions would
        # false-positive every legitimately-undeclared caption and halt an autonomous run; instead
        # our committed prompt REQUIRES the model to self-declare `language`, so our own path always
        # carries a tag (a wrong-language caption then carries a wrong tag and IS held here).
        src_base = _lang_base(language)
        item_base = _lang_base(item.language)
        if src_base and item_base and item_base != src_base:
            held_reason = f"caption language {item.language!r} != source language {language!r} for {item.surface}"
            break
        held_reason = held_reason or brand_risk_flag(item.caption, cfg)  # audit b: honor tuning.json override
        clip.meta_captions[item.surface] = {"caption": item.caption.strip()}
    clip.held, clip.held_reason = held_reason is not None, held_reason
    led.set_clip_state(clip_id, ClipState.held if held_reason else ClipState.captioned)
    return led


def give_up_captions(led: Ledger, cfg: Config, clip_id: str, error: str) -> None:
    """The question failed for the last time. A channel with a sentence from before keeps it. When one has none, the clip is
    parked with the last error until somebody has it asked again (`release_clip`)."""
    clip, log = led.clips[clip_id], get_logger(cfg)
    without = [channel for channel in _request_surfaces(cfg, clip_id) if channel not in clip.meta_captions]
    for channel in _request_surfaces(cfg, clip_id):
        if channel in without:
            log("caption", clip_id, "given_up", level="error", channel=channel, err=error)
        else:
            log("caption", clip_id, "kept", channel=channel)
    if without:
        clip.held, clip.held_reason = True, f"caption_given_up: {error}"
    led.set_clip_state(clip_id, ClipState.held if without else ClipState.captioned)


def release_clip(led: Ledger, clip_id: str) -> str | None:
    """A parked clip goes on with the sentences it has, and the caption stage asks for each one it lacks. Returns what is
    wrong when the clip is not parked."""
    clip = led.clips.get(clip_id)
    if clip is None:
        return f"no such clip: {clip_id}"
    if not clip.held:
        return f"clip {clip_id} is not held (state={clip.state.value})"
    clip.held, clip.held_reason = False, None
    led.set_clip_state(clip_id, ClipState.captioned)
    return None
