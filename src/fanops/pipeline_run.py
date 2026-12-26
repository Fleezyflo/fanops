"""One process at a time makes clips: a pass of the pump, or a click in the Studio. It holds the lock
`00_control/.run.lock`, which macOS lets go when the process ends. What stands in the file says who has it and what
it is doing."""

from __future__ import annotations

import fcntl
import json
import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

from fanops.config import Config
from fanops.controlio import read_json, write_text_atomic
from fanops.errors import ControlFileError, RunBusyError
from fanops.log import state
from fanops.timeutil import aware_utc

_LOCK_NAME = ".run.lock"
_PAUSED_NAME = "paused"
RUN_UNKNOWN = "run=unknown"
_log = logging.getLogger(__name__)


def _lock_path(cfg: Config) -> Path:
    return cfg.control / _LOCK_NAME


def paused_path(cfg: Config) -> Path:
    return cfg.control / _PAUSED_NAME


def paused(cfg: Config) -> bool:
    """Whether the operator has paused the pump. Everybody asks here."""
    return paused_path(cfg).exists()


def set_paused(cfg: Config, on: bool) -> None:
    """Pause the pump, or let it go on. The file says since when."""
    p = paused_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    if on:
        write_text_atomic(p, cfg.host.now().strftime("%Y-%m-%dT%H:%M:%SZ") + "\n")
    else:
        p.unlink(missing_ok=True)


class Body(TypedDict, total=False):
    """What stands in the lock file."""

    pid: int
    started: str
    stage: str
    unit: str
    stage_started: str


class Stage(TypedDict):
    """What the driver that holds the run is doing."""

    pid: int | None
    stage: str
    unit: str
    stage_age: int


def _read_body(lock_path: Path) -> Body:
    try:
        return read_json(lock_path, Body)
    except ControlFileError:
        return {}


def _age(cfg: Config, since: str | None) -> int:
    """Seconds since then, 0 without a time."""
    at = aware_utc(since)
    return int((cfg.host.now() - at).total_seconds()) if at else 0


def note_stage(cfg: Config, stage: str, unit_id: str) -> None:
    """Write down what the pass is doing. While another process holds the run, its own note stays. The pass goes on when
    this fails."""
    lock_path = _lock_path(cfg)
    body = _read_body(lock_path)
    if body.get("pid", os.getpid()) != os.getpid():
        return
    payload: Body = {
        "pid": os.getpid(),
        "stage": stage,
        "unit": unit_id,
        "stage_started": cfg.host.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if "started" in body:
        payload["started"] = body["started"]
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, json.dumps(payload).encode())
        finally:
            os.close(fd)
    except OSError as exc:
        state(cfg, "run", "-", "stage_unwritable", level="warning", err=str(exc))


def run_stage_snapshot(cfg: Config) -> Stage | None:
    """What the driver that holds the run is doing. None when nobody holds it, or when the lock cannot be read."""
    try:
        if not run_held(cfg):
            return None
    except OSError as exc:
        _log.warning("the run lock cannot be read: %s", exc)
        return None
    body = _read_body(_lock_path(cfg))
    stage = body.get("stage")
    if not stage:
        return None
    return {
        "pid": body.get("pid"),
        "stage": stage,
        "unit": body.get("unit", "?"),
        "stage_age": _age(cfg, body.get("stage_started")),
    }


@contextmanager
def run_lease(cfg: Config) -> Generator[None]:
    """Hold the run. Raises RunBusyError at once when another process has it."""
    lock_path = _lock_path(cfg)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as err:
            body = _read_body(lock_path)
            pid = body.get("pid", "?")
            raise RunBusyError(f"run busy (pid {pid}) — stop it or wait") from err
        started = cfg.host.now().strftime("%Y-%m-%dT%H:%M:%SZ")
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, json.dumps({"pid": os.getpid(), "started": started}).encode())
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def run_held(cfg: Config) -> bool:
    """Whether another process holds the run. A file alone does not mean that."""
    lock_path = _lock_path(cfg)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
    finally:
        os.close(fd)


def run_status_line(cfg: Config) -> str:
    """run=idle | run=<pid> age=<s> [stage=<stage>:<unit> stage_age=<s>] | run=unknown when the lock cannot be read."""
    try:
        if not run_held(cfg):
            return "run=idle"
    except OSError as exc:
        _log.warning("the run lock cannot be read: %s", exc)
        return RUN_UNKNOWN
    body = _read_body(_lock_path(cfg))
    pid = body.get("pid", "?")
    line = f"run={pid} age={_age(cfg, body.get('started'))}"
    stage = body.get("stage")
    if stage:
        unit = body.get("unit", "?")
        line += f" stage={stage}:{unit} stage_age={_age(cfg, body.get('stage_started'))}"
    return line
