"""Render a Moment into platform-ready clips. Frame-accurate ffmpeg cut: -ss BEFORE -i
(fast seek) + -to AFTER -i (output-relative, version-stable — the v1 bug had -to before -i).
Reframe is chosen from the PROBED source dimensions so vertical/odd sources don't break. A moment has one clip."""

from __future__ import annotations

import json
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

from fanops import framing, overlay
from fanops.artifacts import stamp_stage
from fanops.clip_ffmpeg import _FFMPEG_TIMEOUT, _supercut_span_entries, render_reframed, render_supercut_reframed
from fanops.config import Config
from fanops.errors import RenderRefused, StageBusyError, ToolchainMissingError, WrongLength
from fanops.ids import child_id
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Clip, ClipState, Moment, MomentState, on_screen_hook
from fanops.reframe_vf import HEIGHT, WIDTH
from fanops.render_fingerprint import _fingerprint_matches, _render_fingerprint
from fanops.stage_lock import stage_lock
from fanops.window_math import fit_window

# The one shape every platform takes. The text is part of each clip's id and render fingerprint: another text would
# give every clip a new name.
SHAPE = "9:16"


def _build_ass_text(
    led: Ledger,
    cfg: Config,
    moment_id: str,
    cid: str,
    *,
    clip_start: float,
    clip_end: float,
    supercut_spans: list[tuple[float, float]] | None = None,
) -> tuple[str | None, bool]:
    """PURE derivation of this clip's burn-in .ass TEXT: everything _subtitles_vf does EXCEPT the write.
    Returns (ass_text_or_None, hook_burn_failed) — the same two values, same meanings, same order.

    Split out because `ass` is a FINGERPRINT FIELD (see _render_fingerprint). The only other way to
    derive it read-only would be to re-implement this rule inside a second module, free to drift from
    the renderer — and the fingerprint would then attest to text the renderer never produced. Same probe
    order (ffmpeg_has_textfilter BEFORE any build), same log lines, same hook_burn_failed semantics.

    READ-ONLY BY CONSTRUCTION: calls overlay.build_ass / build_supercut_ass, never overlay.write_ass."""
    m = led.moments[moment_id]
    hook = on_screen_hook(m.hook)
    segments: list = []  # transcript captions never burned (hook-only since PR 994)
    if not hook and not segments:  # no hook -> clean clip (transcript never burned)
        return None, False  # nothing wanted -> not a failure
    if not overlay.ffmpeg_has_textfilter(cfg.host):
        # Text was asked for but the toolchain can't burn it. Don't block the clip — log once and
        # render plain. (One line per clip; the probe runs once.)
        get_logger(cfg)(
            "clip", cid, "subs_skipped", reason="ffmpeg lacks the text filter — rendering without subtitles/hook"
        )
        return None, True  # WANTED but the toolchain can't burn it -> F9 flag
    tw, th = WIDTH, HEIGHT
    if hook:  # P1 T2: fail-open legibility guard — warn once, never block
        warns = overlay.hook_legibility_warnings(hook, width=tw, height=th)
        if warns:
            get_logger(cfg)("clip", cid, "hook_legibility", warning="; ".join(warns))
    ass_text = None
    if supercut_spans:
        try:
            ass_text = overlay.build_supercut_ass(
                segments, spans=supercut_spans, hook=hook, width=tw, height=th, font=cfg.subtitle_font
            )
        except (LookupError, TypeError, ValueError) as exc:  # a segment of another shape
            get_logger(cfg)("clip", cid, "supercut_subs_rebase_failed", reason=str(exc)[:180])
            ass_text = None
        if (not ass_text or not ass_text.strip()) and hook:
            ass_text = overlay.build_ass(
                [],
                hook=hook,
                clip_start=0.0,
                clip_end=sum(float(e) - float(s) for s, e in supercut_spans),
                width=tw,
                height=th,
                font=cfg.subtitle_font,
            )
    else:
        ass_text = overlay.build_ass(
            segments, hook=hook, clip_start=clip_start, clip_end=clip_end, width=tw, height=th, font=cfg.subtitle_font
        )
    if not ass_text or not ass_text.strip():
        return None, True  # WANTED but produced no burnable text -> F9 flag
    return ass_text, False


def _subtitles_vf(
    led: Ledger,
    cfg: Config,
    moment_id: str,
    cid: str,
    *,
    clip_start: float,
    clip_end: float,
    supercut_spans: list[tuple[float, float]] | None = None,
):
    """Build the burned-on-screen-text `-vf` fragment for this clip, or return None (reframe only).
    FAIL-OPEN by contract: a clip is NEVER blocked on its text. Two independent layers:
      • the RETENTION HOOK (m.hook) — the default on-screen text, a curiosity-gap line that drives
        watch-through (NOT a transcript). Burned whenever the moment has a hook.
      • the TRANSCRIPT captions — never burned (hook-only overlay since PR 994). The retention hook
        still burns regardless.
    Returns (vf_fragment_or_None, hook_burn_failed). hook_burn_failed is True when on-screen text WAS
    wanted (a hook) but could NOT be burned — ffmpeg lacks the text filter, or
    build_ass yielded empty — so render_moment flags the clip (F9) instead of shipping a fine-looking
    clip that silently lost its text. False when there was nothing to burn (clean clip) or it burned.

    BUILD -> WRITE -> vf. The derivation is _build_ass_text (pure); this adds the one side effect."""
    ass_text, hook_burn_failed = _build_ass_text(
        led, cfg, moment_id, cid, clip_start=clip_start, clip_end=clip_end, supercut_spans=supercut_spans
    )
    if ass_text is None:
        return None, hook_burn_failed
    ass_path = cfg.clips / f"{cid}.ass"
    overlay.write_ass(ass_text, ass_path)
    return overlay.subtitles_vf(ass_path), False


def _resolve_framing(cfg: Config, src, cs: float, ce: float):
    """Pick the reframe strategy for this window: (focus, track, content_type). Classify the window once,
    then route — active-speaker TRACK only for real multi-speaker talk; subject-lock FOCUS (zoomed) for a
    single/music/silent subject; motion-SALIENCY (a no-zoom 2-tuple) for music/silent/no-people with no face;
    else centered (None,None,None). Gated entirely by cfg.smart_framing so OFF is byte-identical to today.
    When smart_framing is ON, cv2 (the [framing] extra) is REQUIRED and the YuNet detector is CONSTRUCTED
    ONCE here (framing._framing_runtime_or_raise): a missing/too-old/corrupt OpenCV or a create() failure
    raises ToolchainMissingError BEFORE any centered output, so the operator never silently ships blind-centred
    clips they believe were subject-tracked. That one detector is threaded (`_rt`) into every detection call
    below — no function re-constructs it. The per-strategy calls stay fail-open ONLY for a genuine detection
    MISS after successful construction (no face found -> centered); a broken prerequisite never reaches them."""
    if not cfg.smart_framing:
        return None, None, None
    # The routing moved to framing._resolve: SAME calls, SAME order, SAME 3-tuple — plus the diagnostics
    # (which strategy ran, which failed, and WHY) this function used to throw away. capture_failures
    # DEFAULTS TO FALSE, so every exception still reaches render_moment. A flipped default would silently convert
    # production fail-loud into fail-open; test_framing_outcomes pins it.
    return framing._resolve(cfg, src, cs, ce).as_tuple()


def _source_on_disk(src) -> bool:
    """The file a render reads (`Source.source_path`, as ffmpeg opens it) is on disk."""
    return src is not None and bool(src.source_path) and Path(src.source_path).is_file()


def clip_id(moment_id: str) -> str:
    """The name of a moment's one clip, and of its file."""
    return child_id("clip", moment_id, SHAPE)


def render_moment(led: Ledger, cfg: Config, moment_id: str) -> tuple[Ledger, Clip]:
    """Cut the moment's clip, or take the file that the same cut left. A clip that could not be cut raises `RenderRefused`;
    the ledger and an earlier file then stay as they are. It does not wait for another process that is cutting it, because
    the caller may hold the ledger."""
    cid = clip_id(moment_id)
    try:
        with stage_lock(cfg, stage="render", key=cid, timeout=0):
            clip = _cut(led, cfg, led.moments[moment_id], cid)
    except StageBusyError as e:
        raise RenderRefused("busy", "another process is cutting this clip") from e
    except (ToolchainMissingError, OSError) as e:
        raise RenderRefused("toolchain", f"{type(e).__name__}: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise RenderRefused("failed", f"{e.cmd[0]} timed out after {e.timeout:.0f}s", e.stderr) from e
    except (WrongLength, subprocess.SubprocessError, *framing._cv_errors()) as e:
        raise RenderRefused("failed", f"{type(e).__name__}: {e}") from e
    led.clips[cid] = clip
    led.moments[moment_id] = led.moments[moment_id].model_copy(update={"render_attempts": 0})
    led.set_moment_state(moment_id, MomentState.clipped)
    return led, clip


def _cut(led: Ledger, cfg: Config, m: Moment, cid: str) -> Clip:
    """The clip row of the file at `<cid>.mp4`, which is cut unless its fingerprint says that it already is this cut."""
    src = led.sources[m.parent_id]
    cfg.clips.mkdir(parents=True, exist_ok=True)
    dst = cfg.clips / f"{cid}.mp4"
    file, spans = (cfg.host, src.source_path, str(dst)), list(m.segments)
    framed: dict[str, Any]
    if spans:  # MOL-178: each span is one absolute seek, and they are joined
        cs, ce = float(m.start), float(m.end)
        seconds = sum(float(e) - float(s) for s, e in spans)
        entries, content_type = _supercut_span_entries(cfg, src, spans)
        framed = {"supercut_segments": spans, "supercut_span_entries": entries}
        encode = partial(render_supercut_reframed, *file, spans, span_entries=entries, content_type=content_type)
    else:
        cs, ce = fit_window(m.start, m.end, src.duration)
        seconds = ce - cs
        focus, track, content_type = _resolve_framing(cfg, src, cs, ce)
        framed = {"focus": focus, "track": track, "content_type": content_type}
        encode = partial(render_reframed, *file, cs, ce, **framed)
    extra_vf, hook_burn_failed = _subtitles_vf(
        led, cfg, m.id, cid, clip_start=cs, clip_end=ce, supercut_spans=spans or None
    )
    ass_text = (cfg.clips / f"{cid}.ass").read_text(encoding="utf-8") if extra_vf else ""
    w, h = src.width or 0, src.height or 0
    fp = _render_fingerprint(src.source_path, cs, ce, SHAPE, w, h, ass_text, **framed)
    fp_path = cfg.clips / f"{cid}.render.json"
    clip = Clip(
        id=cid,
        parent_id=m.id,
        state=ClipState.rendered,
        path=str(dst),
        cut_seconds=round(seconds, 3),
        hook_burn_failed=hook_burn_failed,
    )
    if dst.exists() and dst.stat().st_size > 0 and _fingerprint_matches(fp_path, fp):
        return clip
    r = encode(src_w=w, src_h=h, extra_vf=extra_vf, timeout=_FFMPEG_TIMEOUT)
    if r.returncode != 0:
        raise RenderRefused("failed", f"ffmpeg rc={r.returncode}", r.stderr)
    fp_path.write_text(json.dumps({"fp": fp}))
    stamp_stage(cfg, src.id, "clip", artifact=f"clips/{cid}.render.json", schema=1, sha256=src.sha256)
    return clip
