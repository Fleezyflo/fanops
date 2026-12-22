# src/fanops/signals.py
"""Free, local signal pass: ffmpeg silencedetect (speech onsets) + scdet (scene cuts).
scdet prints lavfi.scd.score/time on stderr at -loglevel info — showinfo does NOT print a
scene score (the v1 bug). Optional loudness (ebur128) can be added later; silence+scene
cover beat drops and visual cuts."""

from __future__ import annotations
import json, re, shutil, subprocess
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import SourceState
from fanops.media_probe import probe_dimensions
from fanops.errors import ToolchainMissingError
from fanops.audio_energy import energy_cmd, parse_energy, rms_to_strength
from fanops.log import get_logger

_SIL_END = re.compile(r"silence_end:\s*([0-9.]+)")
_SCD = re.compile(r"lavfi\.scd\.score:\s*([0-9.]+),\s*lavfi\.scd\.time:\s*([0-9.]+)")

# Sidecar schema version (C2/H2). Theme 1 changed the peak `score` shape (energy-derived speech +
# normalized scene), so a pre-Theme-1 sidecar (no/lower `v`) MUST be a cache miss — else an
# already-ingested source serves the old constant 0.5 forever. Bump this on any peak-shape change.
_SIDECAR_V = 3  # AGENT-2/ASSET-8: peaks are now top-N-capped at persist; an old (v<3) sidecar is a cache miss
_MAX_PEAKS = 400  # CEILING on persisted peaks: a flashing/long source can mint thousands of scene_cuts. Keep the


# top-N by score (richest signal) so the moment prompt + ledger stay bounded; chronological order
# is preserved for window-scoping (rank to pick the top-N, then re-sort by t).
def _cap_peaks(peaks: list) -> list:
    """Top-_MAX_PEAKS by score, re-sorted chronologically. A set already <= cap is returned UNCHANGED (identical
    list), so today's short sources are byte-identical. Fail-soft per peak: a missing/non-numeric score sorts as
    0.0, never raises. Stable sort -> deterministic (no random tie-break)."""
    if len(peaks) <= _MAX_PEAKS:
        return peaks

    def _s(p):
        try:
            return float(p.get("score") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    top = sorted(peaks, key=_s, reverse=True)[:_MAX_PEAKS]
    return sorted(top, key=lambda p: p["t"])


# scdet score is a 0..100 change metric; energy strength is [0,1]. To let them compete in the SAME
# `score` field (impact_cut._impact_peak) we normalize scene scores into [0,1] — but ONLY in energy
# mode, so the no-energy fallback stays byte-identical to today (scene raw, speech 0.5).
_SCENE_SCALE = 100.0


def parse_silences(stderr: str) -> list[dict]:
    return [{"t": float(m), "kind": "speech_resume", "score": 0.5} for m in _SIL_END.findall(stderr)]


def parse_scene_changes(stderr: str) -> list[dict]:
    return [{"t": float(t), "kind": "scene_cut", "score": float(score)} for score, t in _SCD.findall(stderr)]


def _nearest_rms(t: float, windows: list[dict]):
    # The RMS of the energy window closest in time to `t` (or None if there are no windows).
    best = None
    best_d = None
    for w in windows:
        try:
            d = abs(float(w["t"]) - t)
        except (TypeError, ValueError, KeyError):
            continue
        if best_d is None or d < best_d:
            best_d = d
            best = w.get("rms")
    return best


def apply_energy(peaks: list[dict], windows: list[dict]) -> list[dict]:
    """Pure: return a NEW peak list scored on real energy. In ENERGY MODE (windows present) a
    speech_resume peak's `score` becomes the loudness strength of its nearest energy window (with an
    `energy` field), and a scene_cut's `score` is normalized to [0,1] — so audio and scene peaks are
    COMMENSURABLE in impact_cut's single `score` field. With NO windows the peaks are returned
    unchanged (today's behavior: speech 0.5, scene raw) — the enhancement fails soft, never alters."""
    if not windows:
        return [dict(p) for p in peaks]
    out: list[dict] = []
    for p in peaks:
        q = dict(p)
        if p.get("kind") == "speech_resume":
            rms = _nearest_rms(float(p["t"]), windows)
            strength = rms_to_strength(rms) if rms is not None else 0.0
            q["score"] = strength
            q["energy"] = strength
        elif p.get("kind") == "scene_cut":
            try:
                q["score"] = round(min(1.0, float(p["score"]) / _SCENE_SCALE), 4)
            except (TypeError, ValueError):
                pass
        out.append(q)
    return out


def _peak_rank_score(p: dict) -> float:
    """Rank key for intensity filtering — prefers apply_energy's `energy`, else `score`. Fail-soft -> 0.0."""
    try:
        if p.get("energy") is not None:
            return float(p["energy"])
        return float(p.get("score") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def filter_peaks_by_intensity(peaks: list[dict], intensity: str | None) -> list[dict]:
    """P4b: select a SUBSET of scored signal_peaks by content_focus INTENSITY (high=loud, low=calm).
    neutral/None/medium -> peaks UNCHANGED (byte-identical). Deterministic tercile on the existing score."""
    if not peaks:
        return peaks
    tier = (intensity or "").strip().lower()
    if tier in ("", "neutral", "medium", "none"):
        return peaks
    if tier not in ("high", "low"):
        return peaks
    scored = [(p, _peak_rank_score(p)) for p in peaks]
    scores = sorted(s for _, s in scored)
    n = len(scores)
    lo_thr = scores[n // 3]
    hi_thr = scores[(2 * n) // 3]
    if tier == "high":
        kept = [p for p, s in scored if s >= hi_thr]
    else:
        kept = [p for p, s in scored if s <= lo_thr]
    return sorted(kept, key=lambda p: p["t"])


def _silence_cmd(src: str) -> list[str]:
    # -vn: silencedetect is a pure AUDIO filter — without it ffmpeg decodes the whole video stream to the
    # null sink (MOL-119: a 13GB/1728x3072 source blew the 600s cap doing exactly that). Audio-only decode
    # of a 24-min source is seconds, so the timeout stops being reachable here.
    return ["ffmpeg", "-hide_banner", "-vn", "-i", src, "-af", "silencedetect=noise=-30dB:d=0.5", "-f", "null", "-"]


def _scene_cmd(src: str) -> list[str]:
    # scdet at info loglevel emits lavfi.scd.score/time lines on stderr.
    return ["ffmpeg", "-hide_banner", "-loglevel", "info", "-i", src, "-vf", "scdet=threshold=10", "-f", "null", "-"]


# Hard bound per signal pass: detect_signals runs inside advance()'s ledger transaction, so an
# unbounded ffmpeg hang on a corrupt source held the flock forever. A timeout raises
# TimeoutExpired, which propagates BY DESIGN to the per-source quarantine (same retriable
# SourceState.error treatment as ToolchainMissingError below).
_FFMPEG_TIMEOUT = 600.0
# MOL-120: the scene (video) pass MUST decode the whole stream, so its ffmpeg time is proportional to
# source duration — a fixed 600s cap trips on any heavy source (the 1455s DJI file would die at scdet
# right after MOL-119 fixes the audio passes). _scene_timeout scales the cap to ~4x realtime (ample
# software-decode headroom) with the 600s value as a floor. It is a HANG guardrail, not a perf budget;
# it runs LOCK-FREE in the producer, so a long ceiling holds no flock (the in-lock hazard is MOL-122).
_SCENE_TIMEOUT_X = 4.0


def _scene_timeout(duration: float | None) -> float:
    return max(_FFMPEG_TIMEOUT, (duration or 0.0) * _SCENE_TIMEOUT_X)


def _run_ffmpeg(cmd: list[str], timeout: float = _FFMPEG_TIMEOUT) -> subprocess.CompletedProcess:
    """Run an ffmpeg signal-detection command, translating a PRE-LAUNCH FileNotFoundError/OSError
    (ffmpeg absent from PATH) into a typed ToolchainMissingError. detect_signals runs INSIDE the
    pipeline's per-source quarantine, so this typed error is caught there and the source goes to
    SourceState.error with a clear 'toolchain missing' reason (instead of a bare 'FileNotFoundError:
    ffmpeg'); the pass never crashes. A HUNG ffmpeg is killed at _FFMPEG_TIMEOUT and the raised
    TimeoutExpired propagates to that same quarantine. check=False semantics otherwise: a nonzero
    RETURNCODE is fine (we parse stderr regardless)."""
    try:
        return subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
    except (FileNotFoundError, OSError) as e:
        raise ToolchainMissingError(
            f"ffmpeg not found on PATH — install ffmpeg to detect signals ({type(e).__name__})"
        ) from e


def detect_signals(led: Ledger, cfg: Config, source_id: str, *, in_lock: bool = False) -> Ledger:
    src = led.sources[source_id]
    # Phase D (out-of-lock): signal detection is DETERMINISTIC per (content-addressed) source. A
    # lock-free pre-warm pass writes the per-source sidecar BEFORE the ledger transaction; if it's
    # present + parseable, adopt it and SKIP the two ffmpeg passes — keeping them OUT of the lock. A
    # corrupt sidecar is not adopted (parse failure falls through to a real run, which overwrites it).
    sidecar = cfg.agent_io / "signals" / f"{source_id}.json"
    if sidecar.exists():
        try:
            d = json.loads(sidecar.read_text())
            if d.get("v") != _SIDECAR_V:  # C2/H2: stale (pre-energy) sidecar -> cache miss, recompute
                raise KeyError("stale sidecar version")
            src.signal_peaks = d["peaks"]
            src.duration = d.get("duration") or src.duration
            from fanops.agentstep import clear_attempts

            clear_attempts(cfg, "signals_defer", source_id)
            led.set_source_state(source_id, SourceState.signalled)
            return led
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            pass  # corrupt/stale sidecar -> fall through to a real run
    # MOL-122: the reducer calls this INSIDE the ledger flock only to ADOPT the producer's warm sidecar. On a
    # cold/stale sidecar (producer failed), running the SLOW ffmpeg passes here would hold the flock for up to
    # the duration-scaled scene timeout — an hour on a long source, starving Studio + concurrent ticks. DEFER
    # that: leave the source `transcribed`; the next producer tick re-warms it, next reduce adopts (one tick of
    # latency vs a flock-length outage). BUT a genuinely-absent toolchain fails in microseconds and must still
    # quarantine (never spin transcribed forever) — so probe PATH cheaply first (a filesystem stat, no flock
    # risk) and raise the typed error in-lock exactly as a real run would. Log first (house norm).
    if in_lock:
        if shutil.which("ffmpeg") is None:
            raise ToolchainMissingError("ffmpeg not found on PATH — install ffmpeg to detect signals (in-lock probe)")
        from fanops.escalation import record_attempt, decide, EscalationPosture, ATTEMPT_CEILING

        n = record_attempt(cfg, "signals_defer", source_id)
        if decide("deterministic", n) is EscalationPosture.terminate:
            led.set_source_state(
                source_id,
                SourceState.error,
                error_reason=(f"signals producer failed (deterministic ceiling {ATTEMPT_CEILING}/{ATTEMPT_CEILING})"),
            )
            return led
        get_logger(cfg)("signals", source_id, "defer", reason="cold sidecar in-lock; deferring slow ffmpeg to producer")
        return led
    sil = _run_ffmpeg(_silence_cmd(src.source_path))
    sc = _run_ffmpeg(
        _scene_cmd(src.source_path), timeout=_scene_timeout(src.duration)
    )  # MOL-120: video pass scaled to duration
    peaks = parse_silences(sil.stderr) + parse_scene_changes(sc.stderr)
    # Theme 1 energy pass: a real loudness signal so peaks rank on impact, not a constant. It is an
    # ENHANCEMENT — it MUST fail soft (degrade to today's scoring), never quarantine a source. ffmpeg
    # is already proven present here (the two required passes ran), so a failure means astats is
    # unavailable/hung; either way apply_energy([], ...) leaves the peaks unchanged.
    try:
        er = _run_ffmpeg(energy_cmd(src.source_path))
        windows = parse_energy((er.stdout or "") + "\n" + (er.stderr or ""))
    except (ToolchainMissingError, subprocess.TimeoutExpired):
        windows = []
    peaks = apply_energy(peaks, windows)
    peaks.sort(key=lambda p: p["t"])
    peaks = _cap_peaks(peaks)  # AGENT-2/ASSET-8: bound the persisted + prompted peak set
    src.signal_peaks = peaks
    if not src.duration:  # FIX F76/F85 — guarantee duration here too
        _, _, dur = probe_dimensions(src.source_path)
        src.duration = dur or src.duration
    led.set_source_state(source_id, SourceState.signalled)
    # persist the sidecar so the in-lock commit pass skips the ffmpeg passes (Phase D). Best-effort:
    # a write failure just means the commit pass re-runs ffmpeg (today's behavior), never a crash.
    try:
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(json.dumps({"v": _SIDECAR_V, "peaks": peaks, "duration": src.duration}, default=str))
        try:
            from fanops.artifacts import stamp_stage

            rel = str(sidecar.relative_to(cfg.agent_io))
            stamp_stage(cfg, source_id, "signals", artifact=rel, schema=_SIDECAR_V, sha256=src.sha256)
        except (OSError, ValueError):
            pass
    except OSError:
        pass
    return led
