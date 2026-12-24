# src/fanops/source_tags_sidecar.py
"""`00_control/tag_catalogue.json`: the names the model gave each video, and when. Every posted hashtag is one of them."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fanops.controlio import control_file_txn, write_json_atomic
from fanops.errors import ControlFileError, reason
from fanops.log import get_logger
from fanops.timeutil import iso_z, parse_iso

CATALOGUE_NAME = "tag_catalogue.json"
_OLD_NAME = "source_tag_locks.json"  # the file before December 2026, which `convert_locks` reads once
RETRY_AFTER = timedelta(hours=12)  # a source whose naming or judging call failed waits this long (`retry_due`)


def catalogue_path(cfg) -> Path:
    return cfg.control / CATALOGUE_NAME


def load_catalog(cfg) -> dict:
    """{video: {catalog, catalog_at}}, or {catalog_failed_at} for a video whose naming failed. No file yet: {}.

    A torn file raises: read as empty it would have every video named again, and hold every post meanwhile."""
    p = catalogue_path(cfg)
    if not p.exists():
        if (cfg.control / _OLD_NAME).exists():
            raise ControlFileError(f"{_OLD_NAME} is not converted yet: run `python -m fanops.ledger migrate`")
        return {}
    return _read(p)


def _read(p: Path) -> dict:
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError) as exc:
        raise ControlFileError(f"{p.name} invalid: {reason(exc)}") from exc
    if not isinstance(raw, dict):
        raise ControlFileError(f"{p.name} invalid: top-level must be an object, got {type(raw).__name__}")
    return raw


def _edit(cfg):
    """The catalogue's lock. A change reads the file again under it, so two writers cannot lose each other's row."""
    return control_file_txn(cfg.control / (CATALOGUE_NAME + ".lock"), mkdir_parent=True)


def store_names(cfg, sid: str, names: list[str], now: datetime) -> None:
    """The names of one video. An empty list is an answer too: the video is not asked about again."""
    with _edit(cfg):
        write_json_atomic(catalogue_path(cfg), {**load_catalog(cfg), sid: {"catalog": names, "catalog_at": iso_z(now)}})


def clear_catalog_at(cfg, sid: str) -> bool:
    """Re-open one source's naming: drop its `catalog_at`. The next tick names the source again, and its clips are judged
    again against the new names. False when the row has no `catalog_at` (unknown source, or not named yet): nothing to
    re-open."""
    with _edit(cfg):
        latest = load_catalog(cfg)
        row = latest.get(sid)
        if not isinstance(row, dict) or "catalog_at" not in row:
            return False
        latest[sid] = {k: v for k, v in row.items() if k != "catalog_at"}
        write_json_atomic(catalogue_path(cfg), latest)
    return True


def note_catalog_failed(cfg, sid: str, now: datetime) -> None:
    """Stamp one source's failed naming (`catalog_failed_at`), keeping the row's other fields. The source is named again
    once `retry_due`; a naming that lands writes the row anew, without the stamp."""
    with _edit(cfg):
        latest = load_catalog(cfg)
        latest[sid] = {**(latest.get(sid) or {}), "catalog_failed_at": iso_z(now)}
        write_json_atomic(catalogue_path(cfg), latest)


def retry_due(failed_at, now: datetime) -> bool:
    """THE backoff rule naming and judging share: a source whose LLM call failed for a reason of its own (not
    a rate limit) is tried again once RETRY_AFTER has passed since that stamp. No stamp: due."""
    try:
        at = parse_iso(failed_at) if isinstance(failed_at, str) else None
    except ValueError:
        at = None
    return at is None or now - (at if at.tzinfo else at.replace(tzinfo=UTC)) >= RETRY_AFTER


def _has_catalog(rec) -> bool:
    if not isinstance(rec, dict):
        return False
    at = rec.get("catalog_at")
    if not isinstance(at, str) or not at.strip():
        return False
    return isinstance(rec.get("catalog"), list)


def convert_locks(cfg) -> None:
    """Once, beside the ledger's own migration: the names and their dates move out of `source_tag_locks.json`. That file
    stays where it is."""
    old = cfg.control / _OLD_NAME
    if catalogue_path(cfg).exists() or not old.exists():
        return
    keep = ("catalog", "catalog_at", "catalog_failed_at")
    rows = {sid: {k: row[k] for k in keep if k in row} for sid, row in _read(old).items() if isinstance(row, dict)}
    write_json_atomic(catalogue_path(cfg), rows)
    get_logger(cfg)("tags", "-", "catalogue_converted", videos=len(rows))
