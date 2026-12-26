"""Host-level poll-timer siblings and the daemon keeper — plist render/install/status.

Extracted from daemon.py (SA-C8-7)."""

from __future__ import annotations

import logging
import plistlib
from pathlib import Path

from fanops import launchd
from fanops.config import Config
from fanops.controlio import write_text_atomic
from fanops.launchd import plist_path

_log = logging.getLogger(__name__)

KEEPER_LABEL = "com.fanops.keeper"
KEEPER_POLL_INTERVAL_S = 120

# ── M2-D: host-level poll-timer siblings (explicitly NOT KeepAlive residents) ────────────────
# Decision (MOL-355): a sibling is a StartInterval poll-timer — NOT the KeepAlive+--loop model used by
# com.fanops.run (M2-B). It is a short cron-style job: launchd fires it, it runs one bounded unit of work,
# exits cleanly, sleeps until the next StartInterval. The keeper is the one sibling.
# Silent death is still caught: M2-C readiness alarms treat plist-on-disk + launchctl-not-loaded as
# ALARM for every installed agent in the fleet (main pump + siblings).
SIBLING_POLL_INTERVAL_S = 300  # default StartInterval for a sibling that names none
SIBLING_POLL_AGENTS: tuple[dict[str, str | int], ...] = (
    {"label": KEEPER_LABEL, "short": "daemon keeper", "poll_interval_s": KEEPER_POLL_INTERVAL_S},
)


def keeper_plist_path(cfg: Config) -> Path:
    return plist_path(cfg, KEEPER_LABEL)


def render_keeper_plist(cfg: Config) -> str:
    """StartInterval poll-timer: fire-and-exit `fanops daemon ensure` every 120s to re-assert main pump."""

    fb, path = launchd.fanops_bin(), launchd.job_path(cfg)
    pl = {
        "Label": KEEPER_LABEL,
        "ProgramArguments": [fb, "daemon", "ensure"],
        "StartInterval": KEEPER_POLL_INTERVAL_S,
        "RunAtLoad": True,
        "WorkingDirectory": str(cfg.root),
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": str(cfg.reports / "daemon-keeper.err"),
        "EnvironmentVariables": {"PATH": path, "HOME": str(cfg.home)},
    }
    return plistlib.dumps(pl).decode()


def _install_keeper(cfg: Config) -> dict:

    kp = keeper_plist_path(cfg)
    kp.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(kp, render_keeper_plist(cfg))
    return {"keeper_loaded": launchd.load_plist(cfg, kp, KEEPER_LABEL), "keeper_plist": str(kp)}


def ensure_keeper_loaded(cfg: Config) -> bool:
    """Load the installed keeper when launchd has dropped it, and renew it when this code describes it differently. The pump
    asks for both in every turn: the keeper cannot load itself, and a reload would end its own run."""
    if cfg.host.platform != "darwin":
        return False

    kp = keeper_plist_path(cfg)
    if not kp.exists():
        return False
    if launchd.renew_plist(cfg, kp, KEEPER_LABEL, render_keeper_plist(cfg)) or launchd.is_loaded(cfg, KEEPER_LABEL):
        return True
    return launchd.load_plist(cfg, kp, KEEPER_LABEL)


def sibling_agent_status(cfg: Config, label: str, *, short: str = "", poll_interval_s: int | None = None) -> dict:
    """Readiness for one host-level poll-timer sibling. plist-on-disk + not-loaded = ALARM."""

    if poll_interval_s is None:
        for spec in SIBLING_POLL_AGENTS:
            if spec["label"] == label:
                poll_interval_s = int(spec.get("poll_interval_s", SIBLING_POLL_INTERVAL_S))
                break
    installed = plist_path(cfg, label).exists()
    try:
        # `print gui/UID/label` is the loaded probe (`_confirm_loaded`). `list label` is PID-only —
        # a StartInterval job is loaded-and-idle with no PID, and list has been observed to miss it.
        loaded = launchd.is_loaded(cfg, label)
        pid = None
        if loaded:
            r = launchd.launchctl(cfg, "list", label)
            pid = launchd.grep_int(r.stdout, "PID") if r.returncode == 0 else None
    except launchd.LAUNCHCTL_ERRORS as exc:  # launchctl blip -> report not-loaded (fail-open)
        _log.warning("sibling_agent_status: launchctl probe %s failed (%s)", label, exc)
        loaded, pid = False, None
    if not installed:
        verdict = "not installed"
    elif not loaded:
        verdict = launchd.UNLOADED_ALARM
    else:
        verdict = "loaded"
    iv = poll_interval_s if poll_interval_s is not None else SIBLING_POLL_INTERVAL_S
    return {
        "label": label,
        "short": short or label,
        "installed": installed,
        "loaded": loaded,
        "pid": pid,
        "verdict": verdict,
        "poll_interval_s": iv,
        "alarm": installed and not loaded,
    }


def sibling_agents_status(cfg: Config) -> list[dict]:
    """All known poll-timer siblings — doctor + Studio readiness surfaces (fail-open off-darwin)."""
    if cfg.host.platform != "darwin":
        return []

    out: list[dict] = []
    for spec in SIBLING_POLL_AGENTS:
        iv = spec.get("poll_interval_s", SIBLING_POLL_INTERVAL_S)
        try:
            out.append(sibling_agent_status(cfg, str(spec["label"]), short=str(spec["short"]), poll_interval_s=int(iv)))
        except launchd.LAUNCHCTL_ERRORS as exc:  # one sibling's probe failing must not sink the rest
            _log.warning("sibling_agents_status: %s status failed (%s)", spec.get("label"), exc)
            out.append(
                {
                    "label": spec["label"],
                    "short": spec["short"],
                    "installed": False,
                    "loaded": False,
                    "verdict": "unknown",
                    "poll_interval_s": int(iv),
                    "alarm": False,
                }
            )
    return out
