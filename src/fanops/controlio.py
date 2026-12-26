"""Read and write the control files, whole or not at all: a new file takes the place of the old one at once, so nobody
ever reads half of one. The ledger has its own writer (`ledger_sqlite`)."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from collections.abc import Generator
from functools import cache
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from fanops.config import Config
from fanops.errors import ControlFileError, LockBusyError
from fanops.errors import reason as _reason
from fanops.shapes import Object, is_object


@contextlib.contextmanager
def file_lock(cfg: Config, lock_path: Path) -> Generator[None]:
    """Hold `lock_path` from the read to the write of a control file or the ledger. macOS lets a `flock` go when its
    process ends, so a killed writer leaves only an empty file behind. Another process that is alive is waited for, up to
    `cfg.lock_wait_s`, and then LockBusyError says so."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    start = cfg.host.monotonic()
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as err:
                if cfg.host.monotonic() - start > cfg.lock_wait_s:
                    raise LockBusyError(
                        f"ledger lock busy > {cfg.lock_wait_s}s (another fanops process is writing): {lock_path}"
                    ) from err
                cfg.host.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def write_json_atomic(p: Path, raw: object) -> None:
    """Write a value as JSON, indented, since the operator edits some of these files by hand. The new file has a name of
    its own until it is complete, so two writers do not share one. A clip is written by `clip.cutting`, because
    ffmpeg takes the format from the file's name."""
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(raw, indent=2) + "\n")
        os.replace(tmp, p)
    finally:
        Path(tmp).unlink(missing_ok=True)  # still there only when something failed


def write_text_atomic(p: Path, text: str, *, mode: int | None = None) -> None:
    """Write a text file, whole or not at all. `mode` says who may read it."""
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    finally:
        Path(tmp).unlink(missing_ok=True)


@cache
def _reader(shape: Any) -> TypeAdapter[Any]:
    return TypeAdapter(shape)


def read_json[T](p: Path, shape: type[T]) -> T:
    """The file as this model or TypedDict. ControlFileError names the file, the field and what is wrong with it."""
    try:
        return _reader(shape).validate_json(p.read_bytes())
    except (OSError, ValidationError) as e:
        raise ControlFileError(f"{p.name} invalid: {_reason(e)}") from e


def load_raw_list(p: Path, key: str) -> tuple[Object, list[Any]]:
    """A control file as it is, and its list `key`. Whoever changes it writes back what they do not know as well. No
    file is an empty list. One without that list raises ControlFileError."""
    try:
        raw: object = json.loads(p.read_bytes()) if p.exists() else {key: []}
    except ValueError as e:
        raise ControlFileError(f"{p.name} invalid: {_reason(e)}") from e
    if not is_object(raw) or not isinstance(raw.get(key), list):
        raise ControlFileError(f"{p.name} invalid: expected a top-level '{key}' list")
    return raw, raw[key]
