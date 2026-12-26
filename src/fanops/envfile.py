"""The one writer of `.env`: it sets or removes one name and leaves every other line as it is, because the file holds secrets.
Each change is atomic and has the file's own lock."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from fanops.config import Config
from fanops.controlio import file_lock, write_text_atomic
from fanops.errors import LockBusyError


@contextmanager
def _locked(cfg: Config, env_path: Path) -> Generator[None]:
    """From the read to the write, so that a second caller cannot put back what it read before. A wait that runs out is an
    OSError, like every other reason why the file cannot be written."""
    try:
        with file_lock(cfg, env_path.with_name(env_path.name + ".lock")):
            yield
    except LockBusyError as exc:
        raise OSError(str(exc)) from exc


def _name(line: str) -> str:
    """The name a line sets: `KEY=value`, `KEY = value` or `export KEY=value`. A comment starts with `#`, as no name does."""
    return line.split("=", 1)[0].strip().removeprefix("export ").strip()


def set_env_var(cfg: Config, key: str, value: str) -> None:
    """Set `KEY=value`, in place if the name is there, else at the end. A value with a line break is refused: it would write
    a second name, and could replace a secret."""
    if "\n" in value or "\r" in value:
        raise ValueError(f"set_env_var: value for {key!r} contains a newline — rejected (would corrupt .env)")
    env_path = cfg.root / ".env"
    with _locked(cfg, env_path):
        lines = env_path.read_text().splitlines() if env_path.exists() else []
        if key not in map(_name, lines):
            lines.append(f"{key}=")
        out = [
            f"{'export ' if line.lstrip().startswith('export ') else ''}{key}={value}" if _name(line) == key else line
            for line in lines
        ]
        write_text_atomic(env_path, "\n".join(out) + "\n")


def unset_env_var(cfg: Config, key: str) -> None:
    """Remove the line of one name. Nothing happens when the file or the name is not there."""
    env_path = cfg.root / ".env"
    with _locked(cfg, env_path):
        if env_path.exists():
            out = [line for line in env_path.read_text().splitlines() if _name(line) != key]
            write_text_atomic(env_path, "\n".join(out) + ("\n" if out else ""))
