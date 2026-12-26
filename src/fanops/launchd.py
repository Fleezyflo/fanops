"""The launchd jobs of FanOps on this Mac: where their descriptions lie, what the pump's one says, and `launchctl`, which loads
and unloads them. The pump, its keeper and the Studio are three such jobs (`daemon`, `daemon_siblings`, `daemon_studio`)."""

from __future__ import annotations

import logging
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path
from typing import TypedDict
from xml.parsers.expat import ExpatError

from fanops.config import Config
from fanops.controlio import write_text_atomic
from fanops.errors import ToolchainMissingError
from fanops.shapes import as_object

_log = logging.getLogger(__name__)

PUMP_LABEL = "com.fanops.run"
MIN_INTERVAL_S = 60  # launchd starts no job more often than this
UNLOADED_ALARM = "installed but NOT loaded — should be running"
_LAUNCHCTL_TIMEOUT = 30.0

# A description that is missing, unreadable, torn, or whose top level is not a dict.
PLIST_ERRORS = (OSError, ValueError, ExpatError, AttributeError)
# launchctl missing, failing, or answering something that does not parse.
LAUNCHCTL_ERRORS = (ToolchainMissingError, subprocess.SubprocessError, OSError, ValueError)


def plist_path(cfg: Config, label: str = PUMP_LABEL) -> Path:
    return cfg.home / "Library/LaunchAgents" / f"{label}.plist"


def fanops_bin() -> str:
    # The `fanops` next to the running interpreter — so the daemon uses the SAME venv that installed it,
    # never a different one earlier on PATH.
    return str(Path(sys.executable).parent / "fanops")


_FFMPEG_FULL_BIN = Path("/opt/homebrew/opt/ffmpeg-full/bin")


def _ffmpeg_full_dir(cfg: Config) -> str | None:
    """Homebrew ffmpeg-full (libass / subtitles). None when the keg is absent — CI, Linux."""
    return str(_FFMPEG_FULL_BIN) if cfg.host.which(str(_FFMPEG_FULL_BIN / "ffmpeg")) else None


def job_path(cfg: Config) -> str:
    """Full PATH to bake into the plist (launchd gives a bare one). Order: venv bin, ~/.local/bin
    when it holds `claude` (the native-install symlink — tracks the operator's CURRENT CLI), the
    bin dirs holding `claude`/`cursor-agent` per `cfg.host.which`, homebrew (ffmpeg/whisper), then the
    system defaults. De-duped, absolute — nothing depends on a sourced shell profile at fire time.
    ffmpeg-full's bin precedes `/opt/homebrew/bin` so lite `ffmpeg` never wins (no on-screen hook).

    The stable shim dir goes AHEAD of the which()-derived parent because which() answers from THIS
    process's PATH: under the keeper's baked plist PATH that re-derives the same stale pin forever
    (2026-07-12: an nvm v18 dir pinned claude 2.0.30, which predates --json-schema, and every
    moment_hooks/captions gate call failed for days). The existence check is PATH-independent, so a
    plist rewrite from ANY environment converges on the current claude."""
    parts = [str(Path(sys.executable).parent)]
    stable = cfg.home / ".local" / "bin"
    if (stable / "claude").exists():
        parts.append(str(stable))
    for _bin in ("claude", "cursor-agent"):
        found = cfg.host.which(_bin)
        if found:
            parts.append(str(Path(found).parent))
    parts += [
        _ffmpeg_full_dir(cfg) or "",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    return ":".join(dict.fromkeys(p for p in parts if p))


def parse_interval(raw: str) -> int:
    """'10m'->600, '90s'->90, '2h'->7200, bare '600'->600. Rejects < 60s with a clean ValueError
    (the ThrottleInterval floor) rather than a silent clamp, so a typo'd cadence fails loudly."""
    raw = raw.strip().lower()
    units = {"s": 1, "m": 60, "h": 3600}
    digits = raw[:-1] if (raw and raw[-1] in units) else raw
    if not digits.isdigit():
        raise ValueError(f"invalid interval {raw!r} — use '10m', '90s', '2h', or bare seconds")
    secs = int(raw[:-1]) * units[raw[-1]] if raw and raw[-1] in units else int(raw)
    if secs < MIN_INTERVAL_S:
        raise ValueError(f"interval must be >= {MIN_INTERVAL_S}s (launchd ThrottleInterval floor), got {raw!r}")
    return secs


def installed_interval(cfg: Config) -> int | None:
    """Seconds between two turns of the installed pump: FANOPS_DAEMON_INTERVAL in its description, or `StartInterval` in one
    from before the pump stayed resident. None when there is no description, or none that can be read: then `daemon status`
    still answers."""
    p = plist_path(cfg)
    if not p.exists():
        return None
    try:
        pl = plistlib.loads(p.read_bytes())
    except PLIST_ERRORS as exc:  # corrupt on-disk plist must never crash `daemon status`
        _log.warning("installed_interval: could not read %s (%s)", p, exc)
        return None
    raw = as_object(pl.get("EnvironmentVariables")).get("FANOPS_DAEMON_INTERVAL")
    if raw is not None:
        try:
            return parse_interval(str(raw))
        except ValueError as exc:
            _log.warning("installed_interval: %s names no interval (%s)", p, exc)
    val = pl.get("StartInterval")  # legacy pre-M2-B installs
    return val if isinstance(val, int) else None


def tick_s(cfg: Config) -> int:
    """Seconds between two turns of the pump, as it is installed."""
    return installed_interval(cfg) or cfg.settings.FANOPS_DAEMON_INTERVAL


def backlog_grace_s(cfg: Config) -> int:
    """Seconds that a due post may wait before it is late: two turns of the pump. `publish_due` gives a post that is later
    a new time, and the doctor names it."""
    return 2 * tick_s(cfg)


def launchctl(cfg: Config, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    wait = _LAUNCHCTL_TIMEOUT if timeout is None else float(timeout)
    try:
        return cfg.host.run(["launchctl", *args], timeout=wait)
    except (FileNotFoundError, OSError) as e:
        raise ToolchainMissingError("launchctl not found on PATH — `fanops daemon` is macOS-only (launchd)") from e
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            ["launchctl", *args], returncode=124, stdout="", stderr="launchctl timed out"
        )


def grep_int(text: str, key: str) -> int | None:
    # launchctl list <label> prints a plist-style dump: `"PID" = 4321;`. Pull the int, None if absent.
    m = re.search(rf'"{key}"\s*=\s*(-?\d+)', text)
    return int(m.group(1)) if m else None


def require_darwin(cfg: Config) -> None:
    if cfg.host.platform != "darwin":
        raise RuntimeError("fanops daemon is macOS-only (launchd); no systemd --user port yet")


def is_loaded(cfg: Config, label: str) -> bool:
    return launchctl(cfg, "print", f"gui/{os.getuid()}/{label}").returncode == 0


class JobStatus(TypedDict):
    """Whether launchd has a job."""

    label: str
    short: str
    installed: bool  # its description is on disk
    loaded: bool
    pid: int | None
    verdict: str
    alarm: bool  # it is installed, and launchd dropped it


def job_status(cfg: Config, label: str, short: str) -> JobStatus:
    installed = plist_path(cfg, label).exists()
    try:
        loaded = is_loaded(cfg, label)
        pid = grep_int(launchctl(cfg, "list", label).stdout, "PID") if loaded else None
    except LAUNCHCTL_ERRORS as exc:
        _log.warning("job_status: launchctl does not say whether %s is loaded (%s)", label, exc)
        loaded, pid = False, None
    return {
        "label": label,
        "short": short,
        "installed": installed,
        "loaded": loaded,
        "pid": pid,
        "verdict": "not installed" if not installed else "loaded" if loaded else UNLOADED_ALARM,
        "alarm": installed and not loaded,
    }


def load_plist(cfg: Config, plist: Path, label: str) -> bool:
    """Idempotent load with proof: bootout, bootstrap (retry until print confirms), load -w fallback."""
    uid = os.getuid()
    launchctl(cfg, "bootout", f"gui/{uid}/{label}")  # idempotent; rc ignored
    for _ in range(3):
        launchctl(cfg, "bootstrap", f"gui/{uid}", str(plist))
        if is_loaded(cfg, label):
            return True
        cfg.host.sleep(2)
    launchctl(cfg, "load", "-w", str(plist))
    return is_loaded(cfg, label)


def renew_plist(cfg: Config, path: Path, label: str, wanted: str) -> bool:
    """Write an installed job's description anew and load it, when this code describes the job differently."""
    if plistlib.loads(path.read_bytes()) == plistlib.loads(wanted.encode()):
        return False
    write_text_atomic(path, wanted)
    load_plist(cfg, path, label)
    return True
