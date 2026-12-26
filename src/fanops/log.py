"""The run log: one JSON line per event in 07_reports/run.log, copied to stderr.

`get_logger(cfg)` writes a stage's events, `state(cfg, …)` what lasts. `configure(cfg)` sends stdlib `logging` to the same
file in the same shape.
`init_sentry(cfg)` reports unhandled errors once SENTRY_DSN is set."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import sentry_sdk
import structlog
from sentry_sdk.integrations import Integration
from sentry_sdk.integrations.flask import FlaskIntegration
from structlog.typing import EventDict, Processor, WrappedLogger

from fanops.config import Config
from fanops.errors import ControlFileError, redact, scrub_signed
from fanops.settings import SECRETS
from fanops.shapes import is_list, is_object


def _san(v: object) -> str:
    """One line of text. A value is often a remote response or an exception, which could otherwise forge a log line."""
    return str(v).replace("\r", " ").replace("\n", " ").replace("\t", " ")


class _RunLog:
    """run.log as a stream. One O_APPEND write per line: overlapping processes interleave lines and never tear one."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, line: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
        sys.stderr.write(line)


def _line(cfg: Config) -> tuple[Processor, ...]:
    """One line per event: `ts`, then the event's own keys in order, then the process that writes it, all text."""

    def stamp(_logger: WrappedLogger, _method: str, event: EventDict) -> EventDict:
        said = {**event, "pid": event.get("pid", os.getpid())}
        return {"ts": cfg.host.now().isoformat(), **{_san(k): _san(v) for k, v in said.items()}}

    return stamp, structlog.processors.JSONRenderer(separators=(",", ":"), ensure_ascii=False)


class Logger(Protocol):
    """What `get_logger` gives: one call writes one line."""

    def __call__(self, stage: str, unit_id: str, outcome: str, level: str = "info", **fields: object) -> None: ...


class _StageLogger(structlog.BoundLoggerBase):
    def __call__(self, stage: str, unit_id: str, outcome: str, level: str = "info", **fields: object) -> None:
        event = {"level": level, "stage": stage, "unit_id": unit_id, "outcome": outcome, **fields}
        (line,), _ = self._process_event("write", None, event)
        self._logger.write(line + "\n")


def get_logger(cfg: Config) -> Logger:
    run_log = _RunLog(cfg.log_path)
    run_log.write("")  # creates the file, so a reader finds it before the first line
    return _StageLogger(run_log, _line(cfg), {})


_STATES: dict[tuple[Path, str, str], tuple[tuple[object, ...], datetime]] = {}


def state(cfg: Config, stage: str, unit_id: str, outcome: str, level: str = "info", **fields: object) -> None:
    """Log something that lasts: when it begins, when a word of it changes, and once a day while it goes on. A field that is
    a number says how much, and is no change. This process remembers what it said last, so the same state again within a
    day is not news."""
    now = cfg.host.now()
    said = (outcome, level, *(v for v in fields.values() if not isinstance(v, (int, float))))
    key = (cfg.log_path, stage, unit_id)
    before, at = _STATES.get(key, ((), now))
    if said == before and now - at < timedelta(days=1):
        return
    _STATES[key] = (said, now)
    get_logger(cfg)(stage, unit_id, outcome, level, **fields)


def scrubber(cfg: Config) -> Callable[[str], str]:
    """Removes this installation's credentials, and any signed-URL credential, from a text. It works while a setting is
    refused, whose error it may be cleaning."""
    given = cfg.given()
    secrets = [given.get(name, "").strip() for name in SECRETS]
    return lambda text: redact(scrub_signed(text), *secrets, limit=None)


def configure(cfg: Config) -> None:
    """Send stdlib logging, warnings and above, to this run.log, and make it structlog's default. Once per process."""
    root = logging.getLogger()
    if any(isinstance(getattr(h, "stream", None), _RunLog) for h in root.handlers):
        return

    def from_record(_logger: WrappedLogger, _method: str, event: EventDict) -> EventDict:
        record, scrub = event["_record"], scrubber(cfg)
        said = {"level": record.levelname.lower(), "stage": record.name, "unit_id": "-", "outcome": "log"}
        said |= {k: v for k in said if (v := getattr(record, k, None))}  # what the caller gave as `extra`
        said["msg"] = scrub(event["event"])
        if "exception" in event:
            said["exc"] = scrub(event["exception"])
        return said

    run_log, line = _RunLog(cfg.log_path), _line(cfg)
    handler = logging.StreamHandler(run_log)
    handler.setLevel(logging.WARNING)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(processors=[structlog.processors.format_exc_info, from_record, *line])
    )
    root.addHandler(handler)
    structlog.configure(
        processors=line, wrapper_class=_StageLogger, context_class=dict, logger_factory=lambda *_: run_log
    )


def init_sentry(cfg: Config, *, flask: bool = False) -> None:
    """Report unhandled errors to Sentry, once SENTRY_DSN is set. While a setting is refused this process does without: the
    log says so here, and whoever reads the settings next stops on it."""
    try:
        settings = cfg.settings
    except ControlFileError as e:
        state(cfg, "config", "-", "refused", level="error", err=str(e))
        return
    if not settings.SENTRY_DSN:
        return
    integrations: list[Integration] = [FlaskIntegration()] if flask else []

    def before_send(event: Any, _hint: Any) -> Any:
        scrub = scrubber(cfg)

        def walk(v: Any) -> Any:
            if isinstance(v, str):
                return scrub(v)
            if is_object(v):
                return {k: walk(x) for k, x in v.items()}
            return [walk(x) for x in v] if is_list(v) else v

        return walk(event)

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment="live" if settings.FANOPS_LIVE else "off",
        release=cfg.host.running_code,
        traces_sample_rate=0,
        trace_propagation_targets=[],  # no Sentry headers on requests to Zernio, Instagram or a signed upload URL
        # sentry-sdk 3's form of send_default_pii=False.
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [],
            "url_query_params": {"mode": "off"},
            "stack_frame_variables": False,
        },
        auto_enabling_integrations=False,
        integrations=integrations,
        before_send=before_send,
    )
