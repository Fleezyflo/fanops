# src/fanops/ingest_shard.py
"""Long-source sharding: silence-snapped cut points + stream-copy segment files."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from fanops.config import Config
from fanops.errors import ToolchainMissingError
from fanops.host import Host
from fanops.log import get_logger
from fanops.media_probe import probe_dimensions

SHARD_MIN_S = 2700.0  # a video longer than 45 min is split, so that the pipeline does not wait for one giant source
_SHARD_TARGET_S = 1500.0  # ~25 min segment target
_SHARD_SNAP_WINDOW_S = 90.0  # silence snap radius around nominal window end
_SHARD_SIL_START = re.compile(r"silence_start:\s*([0-9.]+)")
_SHARD_SIL_END = re.compile(r"silence_end:\s*([0-9.]+)")


def _shard_silence_cmd(path: Path) -> list[str]:
    return [
        "ffmpeg",
        "-hide_banner",
        "-vn",
        "-i",
        str(path),
        "-af",
        "silencedetect=noise=-35dB:d=1.5",
        "-f",
        "null",
        "-",
    ]


def _run_ffmpeg(host: Host, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        return host.run(cmd, timeout=timeout)
    except OSError as e:
        raise ToolchainMissingError(
            f"ffmpeg not found on PATH — install ffmpeg to shard sources ({type(e).__name__})"
        ) from e


def _parse_silence_intervals(stderr: str) -> list[tuple[float, float]]:
    starts = [float(m) for m in _SHARD_SIL_START.findall(stderr)]
    ends = [float(m) for m in _SHARD_SIL_END.findall(stderr)]
    return [(s, e) for s, e in zip(starts, ends, strict=False) if e > s]  # a silence can run past the end: no end line


def _shard_ffmpeg_timeout(duration: float) -> float:
    return max(60.0, duration * 0.1 + 60.0)


def shard_points(host: Host, path: Path, duration: float) -> list[float]:
    """Where to cut a long video: every 25 minutes, moved into the longest silence near by."""
    try:
        r = _run_ffmpeg(host, _shard_silence_cmd(path), timeout=_shard_ffmpeg_timeout(duration))
        intervals = _parse_silence_intervals(r.stderr or "")
    except (ToolchainMissingError, subprocess.TimeoutExpired):
        intervals = []

    def _pick_cut(nominal: float) -> float:
        best = None
        best_len = -1.0
        for start, end in intervals:
            mid = (start + end) / 2.0
            if abs(mid - nominal) <= _SHARD_SNAP_WINDOW_S:
                seg_len = end - start
                if seg_len > best_len:
                    best_len = seg_len
                    best = mid
        return best if best is not None else min(nominal, duration - 0.001)

    points: list[float] = []
    k = 0
    while True:
        nominal = (k + 1) * _SHARD_TARGET_S
        if nominal >= duration:
            break
        cut = _pick_cut(nominal)
        if 0 < cut < duration:
            points.append(cut)
        k += 1
    return sorted(set(points))


def stem_is_shard_part(stem: str) -> bool:
    return bool(re.search(r"-p\d{2}$", stem))


def shard_file(cfg: Config, f: Path, points: list[float]) -> list[Path] | None:
    """Stream-copy `f` into inbox part files beside it. None, with the reason in the log, when one cannot be cut: then the
    others are deleted and the video comes in whole."""
    _w, _h, dur = probe_dimensions(cfg.host, f)
    duration = dur or 0.0
    bounds = [0.0, *sorted(points), duration]
    parts: list[Path] = []
    temps: list[Path] = []
    try:
        for i in range(len(bounds) - 1):
            start = bounds[i]
            seg_len = bounds[i + 1] - start
            if seg_len <= 0:
                continue
            dest = f.parent / f"{f.stem}-p{i + 1:02d}{f.suffix}"
            tmp = dest.with_name(dest.name + ".part")  # no video for a scan that comes by in the meantime
            temps.append(tmp)
            cmd = [
                "ffmpeg",
                "-y",
                "-ss",
                f"{start:.3f}",
                "-i",
                str(f),
                "-to",
                f"{seg_len:.3f}",
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                "-f",
                "mp4",
                str(tmp),
            ]
            r = _run_ffmpeg(cfg.host, cmd, timeout=_shard_ffmpeg_timeout(duration))
            if r.returncode != 0:
                raise RuntimeError(r.stderr)
            os.replace(tmp, dest)
            temps.remove(tmp)
            parts.append(dest)
        return parts
    except (ToolchainMissingError, subprocess.TimeoutExpired, OSError, RuntimeError) as e:
        why = str(e)[-800:]  # ffmpeg prints its banner first and the cause last
        get_logger(cfg)("ingest", f.name, "shard_failed", level="error", why=why)
    for p in parts + temps:
        try:
            if p.exists():
                p.unlink()
        except OSError as e:
            get_logger(cfg)("ingest", f.name, "shard_cleanup_failed", part=p.name, why=str(e)[:120])
    return None
