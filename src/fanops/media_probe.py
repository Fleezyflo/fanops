"""What a file is: whether FanOps takes it, its hash, and its length and size as ffprobe says them."""

from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

from fanops.config import Config
from fanops.errors import ToolchainMissingError
from fanops.host import Host

MEDIA_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".jpg", ".jpeg", ".png", ".heic", ".mp3", ".wav", ".m4a"}
_PII = re.compile(
    r"(?<![a-z])(?:passports?|licen[cs]es?|agreements?|contracts?|invoices?|tax(?:es)?|banks?|ssn|"
    r"(?:emirates|national).?id)(?![a-z])|\b(?:id|visa|nda)\b",
    re.IGNORECASE,
)


def is_excluded(name: str) -> bool:
    """Does the name of the file say that it is a private paper? Whole words count: "Taxi" and "Bankroll" are none."""
    return bool(_PII.search(name))


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# Seconds. ffprobe needs less than one, so a longer run means a broken file or a drive that does not answer.
_FFPROBE_TIMEOUT = 30.0


def _run_ffprobe(host: Host, args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run ffprobe. Raises ToolchainMissingError when it is not there. One that hangs has said nothing (its code is
    124), and one bad file does not stop the others."""
    try:
        return host.run(["ffprobe", *args], timeout=_FFPROBE_TIMEOUT)
    except OSError as e:
        raise ToolchainMissingError(
            f"ffprobe not found on PATH — install ffmpeg, which brings it along ({type(e).__name__})"
        ) from e
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(["ffprobe", *args], returncode=124, stdout="", stderr="ffprobe timed out")


_FFPROBE_TIMEOUT_RC = 124


def probe_dimensions(host: Host, path: str | Path) -> tuple[int, int, float]:
    """(width, height, seconds) of the picture as it is shown, zeros when ffprobe cannot tell. A phone held upright writes
    a lying picture, and beside it the angle by which ffmpeg turns it. The sound can run on after the last picture, so the
    file's own length counts only where the container does not know the picture's (Matroska)."""
    r = _run_ffprobe(
        host,
        [
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,duration:stream_side_data=rotation",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1",
            str(path),
        ],
    )
    said: dict[str, str] = {}
    for name, _, value in (line.partition("=") for line in r.stdout.split()):
        if value != "N/A":
            said.setdefault(name, value)  # the picture's own length stands before the file's
    try:
        w, h, seconds = int(said["width"]), int(said["height"]), float(said["duration"])
        turned = float(said.get("rotation", 0)) % 180 != 0
    except (KeyError, ValueError):
        return 0, 0, 0.0
    return (h, w, seconds) if turned else (w, h, seconds)


def has_video_stream(host: Host, path: Path) -> bool | None:
    """Whether the file holds a picture. ffmpeg would cut a clip without one from a file that holds only sound. None
    when ffprobe did not answer in time: then nobody knows, and the file waits."""
    r = _run_ffprobe(
        host,
        ["-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
    )
    if r.returncode == _FFPROBE_TIMEOUT_RC:
        return None
    # Some .mov files with HEVC make ffprobe say `video,`.
    return "video" in r.stdout.replace(",", " ").split()


def resolve_media_path(cfg: Config, stored: str | None) -> Path | None:
    """The file that a path in the ledger means, also when the workspace was moved."""
    if not stored:
        return None
    base = cfg.base.resolve()
    p = Path(stored)
    if p.exists():
        return p.resolve()
    name = p.name
    if not name:
        return None
    for root in (cfg.clips, cfg.sources):
        cand = root / name
        if cand.exists():
            r = cand.resolve()
            if r.is_relative_to(base):
                return r
    return None
