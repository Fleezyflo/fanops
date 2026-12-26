"""The caption stage: ask for one sentence for each channel of a clip (`request_captions`), and take in the answer
(`ingest_captions`). An answer that leaves out a channel is asked for again (`caption_ingest.unanswered`). The brand
check reads each sentence, in English and in Arabic."""

from __future__ import annotations

import json
import logging
import os

from fanops.accounts import Accounts
from fanops.agentstep import read_response, request_path, write_request
from fanops.caption_ingest import brand_risk_flag, is_tags_only_caption, request_surfaces
from fanops.config import Config
from fanops.control import load_guidance
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import CaptionRequest, CaptionSet, CaptionSurface, ClipState, Platform
from fanops.moments import moment_frames
from fanops.persona_directives import caption_directive
from fanops.speech_trust import excerpt_for_window, lang_base
from fanops.window_math import fit_window

logger = logging.getLogger(__name__)


def _surface_str(account: str, platform: Platform) -> str:
    return f"{account}/{platform.value}"  # how a clip's captions are looked up


def caption_request_stale(cfg: Config, clip_id: str, want_surfaces: list[tuple[str, Platform]]) -> bool:
    """Whether the caption question has to be asked anew: there is none, it cannot be read, or it asks for other
    channels than the clip has now. One that is only waiting for its answer has not."""
    want = {_surface_str(a, p) for a, p in want_surfaces}
    if not want:
        return False
    if not request_path(cfg, "captions", clip_id).exists():
        return True
    try:
        asked = request_surfaces(cfg, clip_id)
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as exc:  # unreadable, or of another shape
        logger.warning("caption staleness: request surfaces unreadable for %s (%s); regenerating", clip_id, exc)
        return True
    if set(asked) != want:
        return True
    if not all(asked.values()):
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
    # A question without a list of pictures was asked before captions were written from pictures. An empty list is right
    # for a video that is gone.
    if isinstance(req.get("frames"), list) or src is None:
        return False
    return bool(src.source_path and os.path.exists(src.source_path))


def request_captions(
    led: Ledger, cfg: Config, clip_id: str, surfaces: list[tuple[str, Platform]], accounts: Accounts | None = None
) -> Ledger:
    clip = led.clips[clip_id]
    moment = led.moments[clip.parent_id]
    src = led.sources[moment.parent_id]
    # The same window as in the hook question. The hook itself does not go along: a caption is a sentence of its own.
    cs, ce = fit_window(moment.start, moment.end, src.duration)
    rendered = list(moment.segments) if len(moment.segments) >= 2 else None
    excerpt = excerpt_for_window(src, cs, ce, spans=rendered or None)
    stored = moment.transcript_excerpt or ""
    if rendered:
        if excerpt != stored:
            led.moments[moment.id] = moment.model_copy(update={"transcript_excerpt": excerpt})
            moment = led.moments[moment.id]
    elif excerpt and excerpt != stored:
        led.moments[moment.id] = moment.model_copy(update={"transcript_excerpt": excerpt})
        moment = led.moments[moment.id]
    voices = {a.handle: caption_directive(a) for a in accounts.accounts} if accounts is not None else {}
    question = CaptionRequest(
        start=moment.start,
        end=moment.end,
        reason=moment.reason,
        transcript_excerpt=excerpt if rendered else (excerpt or moment.transcript_excerpt),
        frames=moment_frames(cfg, src, moment),
        language=src.language,
        guidance=load_guidance(cfg),
        surfaces=[
            CaptionSurface(surface=_surface_str(acct, plat), platform=plat.value, persona=voices.get(acct) or None)
            for acct, plat in surfaces
        ],
    )
    write_request(cfg, kind="captions", key=clip_id, payload=question.model_dump())
    led.set_clip_state(clip_id, ClipState.captions_requested)
    return led


def ingest_captions(led: Ledger, cfg: Config, clip_id: str) -> Ledger:
    """Store the answered sentence of every channel that was asked for. One in another language than the video's, or one
    that the brand check flags, parks the clip for a person to look at (`release_clip`). An answer takes nothing away: a
    channel it says nothing for keeps its sentence, or is asked for again."""
    cs = read_response(cfg, "captions", clip_id, CaptionSet)
    if cs is None:
        return led  # no answer yet, or one to an earlier question
    if cs.gave_up is not None:
        give_up_captions(led, cfg, clip_id, cs.gave_up)
        return led
    clip = led.clips[clip_id]
    src = led.sources.get(led.moments[clip.parent_id].parent_id)
    language = src.language if src else None
    asked = request_surfaces(cfg, clip_id)
    held_reason = None
    for item in cs.items:
        if item.surface not in asked or is_tags_only_caption(item.caption):
            continue
        # One sentence in another language parks the whole clip.
        if lang_base(language) and lang_base(item.language) != lang_base(language):
            held_reason = f"caption language {item.language!r} != source language {language!r} for {item.surface}"
            break
        held_reason = held_reason or brand_risk_flag(item.caption)
        clip.meta_captions[item.surface] = {"caption": item.caption.strip()}
    clip.held, clip.held_reason = held_reason is not None, held_reason
    led.set_clip_state(clip_id, ClipState.held if held_reason else ClipState.captioned)
    return led


def give_up_captions(led: Ledger, cfg: Config, clip_id: str, error: str) -> None:
    """There will be no answer to this question. A channel with a sentence from before keeps it. When one has none, the clip is
    parked with the last error until somebody has it asked again (`release_clip`)."""
    clip, log = led.clips[clip_id], get_logger(cfg)
    without = [channel for channel in request_surfaces(cfg, clip_id) if channel not in clip.meta_captions]
    for channel in request_surfaces(cfg, clip_id):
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
