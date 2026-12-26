"""Shared atomic read/write primitives for the hand-editable JSON control files (accounts.json,
personas.json). Extracted from accounts.py/personas.py, which carried a byte-identical copy of the
atomic-write body — exactly the correctness-critical code (unique temp + os.replace + cleanup-on-failure)
where a future hardening of one copy would silently skip the other. ONE implementation now; both modules
route through it. NB the LEDGER has its own writer (fixed .json.tmp + 0600, single-writer-under-flock) —
deliberately NOT merged here; this pair is for the multi-writer, operator-hand-editable control files."""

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
    """Persist any JSON-serializable value via temp file + os.replace, so a crash mid-write never leaves a
    torn file. A UNIQUE temp (mkstemp, same dir so os.replace stays atomic) — a fixed <name>.tmp lets two
    concurrent writers clobber each other's temp (one's os.replace then FileNotFoundErrors). On any failure
    the temp is unlinked and the error goes on. Indented for the operator who still hand-edits. A clip
    has a temp of its own (`clip.cutting`), because ffmpeg takes the format from the last ending."""
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(raw, indent=2) + "\n")
        os.replace(tmp, p)  # atomic: never a half-written file
    finally:
        Path(tmp).unlink(missing_ok=True)  # still there only when the write or the replace failed


def write_text_atomic(p: Path, text: str, *, mode: int | None = None) -> None:
    """Persist text via mkstemp + os.replace in the target's directory (same-fs atomic swap). On failure the
    temp is unlinked and the error goes on. Optional `mode` is applied to the temp
    before replace. NB ffmpeg/mpeg atomic writes use their own .part suffix discipline (MOL-78) — not here."""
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
    """A control file as the RAW dict (absent -> {key: []}) + its top-level `key` list. Mutating the raw
    dict (not a model_dump) preserves unknown/future fields and sibling records exactly. Raises
    ControlFileError when the top-level `key` is not a list (a corrupt/mis-shaped file)."""
    try:
        raw: object = json.loads(p.read_bytes()) if p.exists() else {key: []}
    except ValueError as e:
        raise ControlFileError(f"{p.name} invalid: {_reason(e)}") from e
    if not is_object(raw) or not isinstance(raw.get(key), list):
        raise ControlFileError(f"{p.name} invalid: expected a top-level '{key}' list")
    return raw, raw[key]
