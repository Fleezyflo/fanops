"""The one ffmpeg command that makes a clip, and running it: `clip_command` is pure, so the same command can be worked out
without making the clip (`render_fingerprint.stamp_of`)."""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

from fanops.errors import RenderRefused
from fanops.host import Host
from fanops.media_probe import probe_dimensions

# Hard bound on one ffmpeg run. Ten minutes cover a joined clip of several minutes with headroom.
_FFMPEG_TIMEOUT = 600.0

# How far a clip's picture may be from its ranges, in seconds. A few frames are normal; the clip of a video that breaks off
# is seconds short.
LENGTH_TOLERANCE = 0.5


class Shot(NamedTuple):
    """A part of the video, in its seconds, and the filters that make its picture: one, or two of half the height that stand on
    top of each other."""

    start: float
    end: float
    pictures: tuple[str, ...]


def graph_of(shots: list[Shot]) -> str:
    """What kind of command the shots need, for the log."""
    if len(shots) > 1:
        return "segments"
    return "stack" if len(shots[0].pictures) > 1 else "single"


def _picture(shot: Shot, n: int) -> str:
    """The filter from the video's picture to the clip's. The number keeps the names of two stacked shots apart."""
    if len(shot.pictures) == 1:
        return shot.pictures[0]
    top, bottom = shot.pictures
    halves = f"split[a{n}][b{n}];[a{n}]{top}[top{n}];[b{n}]{bottom}[bottom{n}]"
    return f"{halves};[top{n}][bottom{n}]vstack=inputs=2"


def clip_command(video: str, file: str, shots: list[Shot], text: str = "") -> list[str]:
    """Cut the shots out of the video, one after the other, and burn `text` (the filter that draws the hook) into the result.
    `-ss` before `-i` jumps to the start without decoding what comes before, and `-to` then counts from there. Each joined shot
    is a jump of its own; `-fps_mode cfr` fills the one frame that joining leaves open, without which the picture runs behind
    the hook."""
    if len(shots) == 1:
        shot = shots[0]
        cut = ["-ss", f"{shot.start:.3f}", "-i", video, "-to", f"{shot.end - shot.start:.3f}"]
        cut += ["-vf", ",".join(filter(None, (_picture(shot, 0), text)))]
    else:
        cut: list[str] = []
        for shot in shots:
            cut += ["-ss", f"{shot.start:.3f}", "-t", f"{shot.end - shot.start:.3f}", "-i", video]
        parts = [f"[{n}:v]{_picture(shot, n)}[v{n}]" for n, shot in enumerate(shots)]
        ends = "".join(f"[v{n}][{n}:a]" for n in range(len(shots)))
        parts.append(f"{ends}concat=n={len(shots)}:v=1:a=1[{'joined' if text else 'vout'}][aout]")
        if text:
            parts.append(f"[joined]{text}[vout]")
        cut += ["-filter_complex", ";".join(parts), "-map", "[vout]", "-map", "[aout]", "-fps_mode", "cfr"]
    return ["ffmpeg", "-y", *cut, "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", file]


def run_cut(host: Host, command: list[str], shots: list[Shot]) -> None:
    """Run the command, whose last word is the file it makes. A cut that ffmpeg refuses, and one that is empty or not as long as
    its shots, raises `RenderRefused`."""
    ran = host.run(command, timeout=_FFMPEG_TIMEOUT)
    file = Path(command[-1])
    if ran.returncode != 0 or not file.exists() or not file.stat().st_size:
        raise RenderRefused("failed", f"ffmpeg rc={ran.returncode} graph={graph_of(shots)}", ran.stderr)
    seconds, measured = sum(s.end - s.start for s in shots), probe_dimensions(host, str(file))[2]
    if abs(measured - seconds) > LENGTH_TOLERANCE:
        raise RenderRefused("failed", f"the clip is {measured:.2f} s long instead of {seconds:.2f} s")
