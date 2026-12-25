"""The one door to the Mac and the network: programs, requests, the clock, the platform.

`Config` carries it as `cfg.host`. A test hands in a `Host` of its own and needs to replace nothing."""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter

_log = logging.getLogger(__name__)


class _IPv4Only(HTTPAdapter):
    """Reaches a server over IPv4 alone. A Mac without a working IPv6 route waits about 20 s for it on every connection."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        # Bound to an IPv4 address, a socket for an IPv6 one cannot be made, so the next address is tried at once.
        super().init_poolmanager(*args, source_address=("0.0.0.0", 0), **kwargs)


class _Session(requests.Session):
    """Opens a connection for each request, as `requests.get` does. On a kept one that the server is closing, a send
    fails without saying whether it arrived."""

    def get_adapter(self, url: str) -> HTTPAdapter:
        return _IPv4Only() if url.startswith("https://graph.facebook.com/") else HTTPAdapter()


class Host:
    platform: str = sys.platform
    draws_text: bool | None = None  # `overlay.ffmpeg_has_textfilter` keeps ffmpeg's answer here

    def run(
        self,
        argv: Sequence[str | Path],
        *,
        timeout: float,
        input: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a program to its end and return its exit code and output. A program that is missing raises
        `FileNotFoundError`. One still running after `timeout` seconds is killed and raises `subprocess.TimeoutExpired`."""
        try:
            return subprocess.run(
                [str(a) for a in argv],
                check=False,
                timeout=timeout,
                input="" if input is None else input,  # an empty file, never this process's terminal
                env=env,
                cwd=cwd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            program = Path(argv[0]).name  # the name alone: the arguments may hold a key or a caption
            said = {"stage": "host", "unit_id": program, "outcome": "timeout"}
            _log.warning("%s was killed at its limit of %s s", program, timeout, extra=said)
            raise

    def which(self, program: str) -> str | None:
        return shutil.which(program)

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    @cached_property
    def http(self) -> requests.Session:
        return _Session()
