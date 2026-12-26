"""The one door to the Mac and the network: programs, requests, the clock, the platform.

`Config` carries it as `cfg.host`. A test hands in a `Host` of its own and needs to replace nothing."""

from __future__ import annotations

import ctypes
import importlib
import logging
import os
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

import fanops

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


def _same_file_append(flags: int, ino: int, dev: int, path: Path) -> bool:
    """True when `flags` includes O_APPEND and `path` is still that inode."""
    if (flags & os.O_APPEND) == 0:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    return st.st_ino == ino and st.st_dev == dev


def _darwin_fd_stat(pid: int, fd: int) -> tuple[int, int, int] | None:
    """(open flags, inode, device) for one fd, or None when proc_pidfdinfo won't say."""

    class _ProcFileinfo(ctypes.Structure):
        _fields_ = [
            ("fi_openflags", ctypes.c_uint32),
            ("fi_status", ctypes.c_uint32),
            ("fi_offset", ctypes.c_int64),
            ("fi_type", ctypes.c_int32),
            ("fi_guardflags", ctypes.c_uint32),
        ]

    class _VinfoStat(ctypes.Structure):
        _fields_ = [
            ("vst_dev", ctypes.c_uint32),
            ("vst_mode", ctypes.c_uint16),
            ("vst_nlink", ctypes.c_uint16),
            ("vst_ino", ctypes.c_uint64),
            ("vst_uid", ctypes.c_uint32),
            ("vst_gid", ctypes.c_uint32),
            ("vst_atime", ctypes.c_int64),
            ("vst_atimensec", ctypes.c_int64),
            ("vst_mtime", ctypes.c_int64),
            ("vst_mtimensec", ctypes.c_int64),
            ("vst_ctime", ctypes.c_int64),
            ("vst_ctimensec", ctypes.c_int64),
            ("vst_birthtime", ctypes.c_int64),
            ("vst_birthtimensec", ctypes.c_int64),
            ("vst_size", ctypes.c_int64),
            ("vst_blocks", ctypes.c_int64),
            ("vst_blksize", ctypes.c_int32),
            ("vst_flags", ctypes.c_uint32),
            ("vst_gen", ctypes.c_uint32),
            ("vst_rdev", ctypes.c_uint32),
            ("vst_qspare", ctypes.c_int64 * 2),
        ]

    class _VnodeInfo(ctypes.Structure):
        _fields_ = [
            ("vi_stat", _VinfoStat),
            ("vi_type", ctypes.c_int),
            ("vi_pad", ctypes.c_int),
            ("vi_fsid_0", ctypes.c_int32),
            ("vi_fsid_1", ctypes.c_int32),
        ]

    class _VnodeFdinfo(ctypes.Structure):
        _fields_ = [("pfi", _ProcFileinfo), ("pvi", _VnodeInfo)]

    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        libc.proc_pidfdinfo.restype = ctypes.c_int
        buf = ctypes.create_string_buffer(ctypes.sizeof(_VnodeFdinfo))
        n = libc.proc_pidfdinfo(pid, fd, 1, buf, ctypes.sizeof(_VnodeFdinfo))
    except (AttributeError, OSError) as exc:
        _log.warning("launchd fd flags unreadable pid=%s fd=%s: %s", pid, fd, exc)
        return None
    if n < ctypes.sizeof(_VnodeFdinfo):
        return None
    info = _VnodeFdinfo.from_buffer_copy(buf)
    return info.pfi.fi_openflags, info.pvi.vi_stat.vst_ino, info.pvi.vi_stat.vst_dev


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

    def code_on_disk(self) -> str | None:
        """The commit that this package's checkout is on. The package's version where git does not say."""
        try:
            said = self.run(["git", "-C", Path(fanops.__file__).parent, "rev-parse", "HEAD"], timeout=15)
        except (OSError, subprocess.SubprocessError) as exc:
            _log.warning("git does not say which commit the code is on: %s: %s", type(exc).__name__, exc)
            return fanops.__version__
        return said.stdout.strip() if said.returncode == 0 else fanops.__version__

    @cached_property
    def running_code(self) -> str | None:
        """The same, as this process started: a deploy moves the files, and not the code in memory. The keeper restarts a pump
        whose turn names another commit than the disk has, so it is asked for once, before the first turn."""
        return self.code_on_disk()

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

    def appends(self, pid: int, fd: int, path: Path) -> bool:
        """Whether this process writes to the end of `path` through its descriptor `fd`. False when macOS does not say."""
        opened = _darwin_fd_stat(pid, fd) if self.platform == "darwin" else None
        return opened is not None and _same_file_append(*opened, path)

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
