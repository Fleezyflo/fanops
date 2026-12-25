"""The one door to the Mac and the network: programs, requests, the clock, the platform.

`Config` carries it as `cfg.host`. A test hands in a `Host` of its own and needs to replace nothing."""

from __future__ import annotations

import importlib
import logging
import random
import shutil
import socket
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


_KEYCHAIN = "fanops"  # the service that FanOps's entries stand under


class Host:
    """`env` is what programs get and where they are looked for: without a PATH there is none."""

    platform: str = sys.platform
    draws_text: bool | None = None  # `overlay.ffmpeg_has_textfilter` keeps ffmpeg's answer here
    faces: Any = None  # and `framing` its face detector
    _keychain_failed = False

    def __init__(self, env: Mapping[str, str]) -> None:
        self.env = env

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
        if self.which(str(argv[0])) is None:
            raise FileNotFoundError(2, "No such program", str(argv[0]))
        try:
            return subprocess.run(
                [str(a) for a in argv],
                check=False,
                timeout=timeout,
                input="" if input is None else input,  # an empty file, never this process's terminal
                env=dict(self.env if env is None else env),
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
        return shutil.which(program, path=self.env.get("PATH", ""))

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def jitter(self, low: float, high: float) -> float:
        """A random pause between two bounds, so that two callers do not come back in step."""
        return random.uniform(low, high)

    def listens(self, address: str, port: int) -> bool:
        """Whether a program takes connections at this address of this Mac."""
        try:
            with socket.create_connection((address, port), timeout=1.0):
                return True
        except OSError:
            return False

    def package(self, name: str) -> Any:
        """An optional library, loaded when it is first asked for, or None when it is not installed or does not load."""
        try:
            return importlib.import_module(name)
        except ImportError:
            return None
        except (
            AttributeError,
            OSError,
            RuntimeError,
            SystemError,
        ) as exc:  # there, but broken: another CPU, another ABI
            _log.warning("%s is installed but does not load: %s", name, exc)
            return None

    def secret(self, name: str) -> str | None:
        """An entry of the keychain, or None when there is none. A keychain that does not answer is None too, and is
        reported once, because every use of a key asks here."""
        keyring = self.package("keyring")
        if keyring is None:
            return None  # the `keyring` extra is not installed: the keys are in `.env`
        try:
            return (keyring.get_password(_KEYCHAIN, name) or "").strip() or None
        except (keyring.errors.KeyringError, OSError, RuntimeError) as exc:
            if not self._keychain_failed:
                self._keychain_failed = True
                _log.warning("the keychain does not answer, so the keys come from `.env` alone: %s", exc)
            return None

    def set_secret(self, name: str, value: str) -> None:
        """Write an entry of the keychain and read it back. `OSError` when it is not there afterwards: the caller deletes
        the other copy of the key next."""
        if "\n" in value or "\r" in value:
            raise ValueError(f"the value for {name} contains a line break")
        keyring = self.package("keyring")
        if keyring is None:
            raise OSError(f"could not write {name} to the keychain: the keyring package is not installed")
        try:
            keyring.set_password(_KEYCHAIN, name, value)
            kept = keyring.get_password(_KEYCHAIN, name)
        except (keyring.errors.KeyringError, OSError, RuntimeError) as exc:
            raise OSError(f"could not write {name} to the keychain: {exc}") from exc
        if (kept or "").strip() != value.strip():
            raise OSError(f"wrote {name} to the keychain, but it is not there")

    @cached_property
    def http(self) -> requests.Session:
        return _Session()
