"""The keeper: the launchd job that runs `fanops daemon ensure` every two minutes, and so keeps the pump and the Studio
loaded and on the merged code. launchd starts it on a timer, and it ends each time; the pump and the Studio stay."""

from __future__ import annotations

import plistlib
from pathlib import Path
from typing import TypedDict

from fanops import launchd
from fanops.config import Config
from fanops.controlio import write_text_atomic
from fanops.launchd import plist_path

KEEPER_LABEL = "com.fanops.keeper"
KEEPER_POLL_INTERVAL_S = 120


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


class KeeperInstalled(TypedDict):
    keeper_loaded: bool
    keeper_plist: str


def install_keeper(cfg: Config) -> KeeperInstalled:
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


def keeper_status(cfg: Config) -> launchd.JobStatus:
    return launchd.job_status(cfg, KEEPER_LABEL, "daemon keeper")
