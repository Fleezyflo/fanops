"""Where something happens in a video: speech that starts again after a silence, as strong as the sound is at that moment, and
a cut to another scene. ffmpeg finds all of it in one run over the video. The pick question shows these peaks to the model."""

from __future__ import annotations

import json
import re
import subprocess
from bisect import bisect_left
from pathlib import Path
from typing import TypedDict

from fanops.config import Config
from fanops.controlio import read_json
from fanops.errors import ControlFileError, ToolchainMissingError, reason
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.media_probe import probe_dimensions
from fanops.models import Peak, Source, SourceState

_SOUND = "silencedetect=noise=-30dB:d=0.5,astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level"
_PICTURE = "scdet=threshold=10"
_SILENCE_END = re.compile(r"silence_end:\s*([0-9.]+)")
_SCENE = re.compile(r"lavfi\.scd\.score:\s*([0-9.]+),\s*lavfi\.scd\.time:\s*([0-9.]+)")
_MEASURED_AT = re.compile(r"pts_time:\s*([0-9.]+)")
_LOUDNESS = re.compile(r"Overall\.RMS_level=\s*(-?inf|-?[0-9.]+)")
# 0 and 1 on the scale of the peaks: quiet talk is about 0.2, the drop of a song over 0.9.
_QUIET_DB, _LOUD_DB = -50.0, -5.0

SIDECAR_V = 3  # of the file that keeps a video's peaks; one of another version is measured again
_MAX_PEAKS = 400  # the strongest: a video full of flashes has thousands, and the question to the model must stay short


def _strength(db: str) -> float:
    return round(max(0.0, min(1.0, (float(db) - _QUIET_DB) / (_LOUD_DB - _QUIET_DB))), 4)


def _loudness(said: str) -> tuple[list[float], list[float]]:
    """When the sound was measured, and how strong it was each time. ffmpeg says the time first, and then the level."""
    times: list[float] = []
    levels: list[float] = []
    at = None
    for line in said.splitlines():
        if when := _MEASURED_AT.search(line):
            at = float(when[1])
        elif at is not None and (level := _LOUDNESS.search(line)):
            times.append(at)
            levels.append(_strength(level[1]))
            at = None
    return times, levels


def peaks_of(said: str) -> list[Peak]:
    """The peaks in what ffmpeg said about a video, on one scale from 0 to 1, in the order of their time."""
    times, levels = _loudness(said)
    peaks: list[Peak] = []
    for end in _SILENCE_END.findall(said):
        after = bisect_left(times, float(end))
        nearest = min((n for n in (after - 1, after) if 0 <= n < len(times)), key=lambda n: abs(times[n] - float(end)))
        peaks.append({"t": float(end), "kind": "speech_resume", "score": levels[nearest], "energy": levels[nearest]})
    for score, time in _SCENE.findall(said):
        peaks.append({"t": float(time), "kind": "scene_cut", "score": round(min(1.0, float(score) / 100), 4)})
    strongest = sorted(peaks, key=lambda peak: peak["score"], reverse=True)[:_MAX_PEAKS]
    return sorted(strongest, key=lambda peak: peak["t"])


def filter_peaks_by_intensity(peaks: list[Peak], intensity: str | None) -> list[Peak]:
    """The strongest third of the peaks for an account that wants loud moments, the weakest for one that wants calm ones, and
    all of them for any other."""
    if not peaks or intensity not in ("high", "low"):
        return peaks
    scores = sorted(peak["score"] for peak in peaks)
    if intensity == "high":
        return [peak for peak in peaks if peak["score"] >= scores[2 * len(scores) // 3]]
    return [peak for peak in peaks if peak["score"] <= scores[len(scores) // 3]]


class Sidecar(TypedDict):
    """The file that keeps a video's peaks."""

    v: int
    peaks: list[Peak]
    duration: float | None


def read_sidecar(path: Path) -> Sidecar | None:
    """What an earlier run found in this video. A file of an older version is no answer."""
    said = read_json(path, Sidecar)
    return said if said["v"] == SIDECAR_V else None


def _adopt_sidecar(cfg: Config, src: Source, sidecar: Path) -> bool:
    """Take over what an earlier run found in this video. Without a file that can be read the video is looked at again, and the
    file is written anew."""
    if not sidecar.exists():
        return False
    try:
        said = read_sidecar(sidecar)
    except ControlFileError as e:
        get_logger(cfg)("signals", src.id, "unreadable", level="warning", file=sidecar.name, err=reason(e))
        return False
    if said is None:
        return False
    src.signal_peaks, src.duration = said["peaks"], said["duration"] or src.duration
    return True


def _measure(cfg: Config, src: Source) -> list[Peak]:
    """Run ffmpeg over the whole video. It says what it finds and writes no file. The limit is for one that hangs: four times as
    long as the video plays, and ten minutes at least."""
    command = ["ffmpeg", "-hide_banner", "-i", src.source_path, "-af", _SOUND, "-vf", _PICTURE, "-f", "null", "-"]
    began = cfg.host.monotonic()
    try:
        ran: subprocess.CompletedProcess[str] = cfg.host.run(command, timeout=max(600.0, 4 * (src.duration or 0.0)))
    except OSError as e:
        raise ToolchainMissingError(f"ffmpeg cannot be started ({reason(e)}), so the video cannot be measured") from e
    peaks = peaks_of(ran.stderr)
    seconds = round(cfg.host.monotonic() - began, 1)
    get_logger(cfg)("signals", src.id, "measured", seconds=seconds, peaks=len(peaks))
    return peaks


def detect_signals(led: Ledger, cfg: Config, source_id: str) -> Ledger:
    """Give the video its peaks: the ones on disk, or those that ffmpeg finds now. That can take as long as the video, so it runs
    on the producer's copy of the ledger, before the real one is locked."""
    src = led.sources[source_id]
    sidecar = cfg.agent_io / "signals" / f"{source_id}.json"
    if not _adopt_sidecar(cfg, src, sidecar):
        src.signal_peaks = _measure(cfg, src)
        if not src.duration:
            src.duration = probe_dimensions(cfg.host, src.source_path)[2] or src.duration
        try:
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            sidecar.write_text(json.dumps({"v": SIDECAR_V, "peaks": src.signal_peaks, "duration": src.duration}))
        except OSError as e:  # without the file ffmpeg looks again when the video comes by here once more
            get_logger(cfg)("signals", source_id, "unwritable", level="warning", file=sidecar.name, err=reason(e))
    src.attempts = 0
    led.set_source_state(source_id, SourceState.signalled)
    return led
