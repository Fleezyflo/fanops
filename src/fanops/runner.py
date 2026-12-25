"""Runs a pass as a list of steps and a loop as a list of units, so that one failing costs the others nothing.

`run_each` holds the catch-all both share: what goes wrong inside it is noted by its caller, once, and the next has its
turn."""

from __future__ import annotations

import traceback
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple

from fanops.config import Config
from fanops.errors import RunBusyError
from fanops.log import get_logger, scrubber


class Step(NamedTuple):
    """One step of a pass. It has no turn when a step it `needs` was not done."""

    name: str
    run: Callable[[Config], Any]
    needs: tuple[str, ...] = ()


def run_each[T](units: Iterable[T], do: Callable[[T], object], on_failure: Callable[[T, Exception], object]) -> None:
    """Do every unit in turn. One that raises is handed to `on_failure` with its error."""
    for unit in units:
        try:
            do(unit)
        except Exception as exc:  # noqa: BLE001  the process boundary: a pass's step, or one unit of a loop
            on_failure(unit, exc)


def run_steps(cfg: Config, steps: Iterable[Step]) -> tuple[dict[str, Any], dict[str, str]]:
    """Run the steps in their order. Returns what each one returned, and why each of the others was not done: its error,
    the step it waited for, or the driver that holds the run."""
    log = get_logger(cfg)
    done: dict[str, Any] = {}
    undone: dict[str, str] = {}

    def do(step: Step) -> None:
        missing = [name for name in step.needs if name in undone]
        if missing:
            undone[step.name] = f"needs {missing[0]}"
            log("step", step.name, "skipped", level="warning", needs=missing[0])
            return
        began = cfg.host.monotonic()
        done[step.name] = step.run(cfg)
        log("step", step.name, "ok", level="debug", seconds=round(cfg.host.monotonic() - began, 1))

    def failed(step: Step, exc: Exception) -> None:
        if isinstance(exc, RunBusyError):
            undone[step.name] = str(exc)
            log("step", step.name, "skipped", level="warning", needs="the run lease", err=str(exc))
            return
        import sentry_sdk  # sends nothing until init_sentry has a DSN

        err = scrubber(cfg)(f"{type(exc).__name__}: {exc}")[:160]
        # Names and lines only: a source line or a value could carry a key, and the log is one line per event.
        at = " > ".join(f"{Path(f.filename).stem}:{f.lineno} {f.name}" for f in traceback.extract_tb(exc.__traceback__))
        undone[step.name] = err
        log("step", step.name, "failed", level="error", err=err, at=at)
        sentry_sdk.capture_exception(exc)

    run_each(steps, do, failed)
    return done, undone
