"""One process at a time for the slow work on one video: hearing it, framing it, taking its pictures. The second waits
until the first is done, and then finds its file on disk.

The lock is `04_agent_io/.locks/<stage>/<key>.lock`, so work on other videos goes on. macOS lets it go when its
process ends, as with `controlio.file_lock`."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from fanops.config import Config
from fanops.errors import StageBusyError


def _lock_path_for(cfg: Config, *, stage: str, key: str) -> Path:
    """Where the lock of this stage and video is."""
    return cfg.agent_io / ".locks" / stage / f"{key}.lock"


@contextmanager
def stage_lock(cfg: Config, *, stage: str, key: str, timeout: float | None = None) -> Generator[None]:
    """Hold the lock. Waits up to `timeout`, or `cfg.stage_wait_s`, for a process that is alive, and then raises
    StageBusyError. The wait is long because it ends as soon as the other one is done."""
    if timeout is None:
        timeout = cfg.stage_wait_s
    lock_path = _lock_path_for(cfg, stage=stage, key=key)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    start = cfg.host.monotonic()
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as err:  # another process has it
                if cfg.host.monotonic() - start > timeout:
                    raise StageBusyError(
                        f"stage lock busy > {timeout}s ({stage}/{key}): another fanops producer is "
                        f"running this stage on this source — {lock_path}"
                    ) from err
                cfg.host.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
