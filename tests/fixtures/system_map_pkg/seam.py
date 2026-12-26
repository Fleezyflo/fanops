"""Settings, programs and requests reached through what `cfg` carries, as in fanops.config and fanops.host."""

from __future__ import annotations

import os
import subprocess
from functools import cached_property
from pathlib import Path

import requests
from pydantic import BaseModel

from system_map_pkg import helpers


class Settings(BaseModel):
    FANOPS_SWITCH: bool = False
    FANOPS_NAME: str = ""


class Host:
    def run(self, argv, *, timeout):
        """The door itself is no call to a program."""
        return subprocess.run(argv, timeout=timeout)

    @cached_property
    def http(self) -> requests.Session:
        return requests.Session()


class Config:
    control: Path

    def __init__(self, root, env=None, host=None):
        self.root = Path(root)
        self.control = self.root / "00_control"
        self.env = os.environ if env is None else env
        self.host = Host() if host is None else host

    @property
    def settings(self) -> Settings:
        return Settings.model_validate(dict(self.env))


def outside(cfg: Config):
    """Everything outside goes through `cfg`."""
    (cfg.control / "state.json").read_text()
    for path in cfg.control.glob("state.*.json"):
        path.read_text()
    cfg.host.run(["ffmpeg", "-version"], timeout=5)
    cfg.host.http.get("https://api.zernio.com/v2/accounts", timeout=5)
    if cfg.env.get("FANOPS_ASKED") and cfg.settings.FANOPS_NAME:
        helpers.greeting()
    if cfg.settings.FANOPS_SWITCH:
        helpers.behind_a_setting()
