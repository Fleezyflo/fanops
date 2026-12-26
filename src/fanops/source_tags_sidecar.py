# src/fanops/source_tags_sidecar.py
"""`00_control/tag_catalogue.json`: the names the model gave each video, and when. Every posted hashtag is one of them."""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypedDict, TypeGuard

from fanops.config import Config
from fanops.controlio import file_lock, read_json, write_json_atomic
from fanops.timeutil import aware_utc, iso_z

CATALOGUE_NAME = "tag_catalogue.json"
RETRY_AFTER = timedelta(hours=12)  # a source whose naming or judging call failed waits this long (`retry_due`)


class Catalog(TypedDict):
    catalog: list[str]
    catalog_at: str


class NamedVideo(TypedDict, total=False):
    """A row of the file: the names of a video, and when it got them or when naming it failed last."""

    catalog: list[str]
    catalog_at: str
    catalog_failed_at: str


def catalogue_path(cfg: Config) -> Path:
    return cfg.control / CATALOGUE_NAME


def load_catalog(cfg: Config) -> dict[str, NamedVideo]:
    """What is known of the names of each video. No file yet: {}.

    A torn file raises: read as empty it would have every video named again, and hold every post meanwhile."""
    p = catalogue_path(cfg)
    return read_json(p, dict[str, NamedVideo]) if p.exists() else {}


def _edit(cfg: Config) -> AbstractContextManager[None]:
    """The catalogue's lock. A change reads the file again under it, so two writers cannot lose each other's row."""
    return file_lock(cfg, cfg.control / (CATALOGUE_NAME + ".lock"))


def store_names(cfg: Config, sid: str, names: list[str], now: datetime) -> None:
    """The names of one video. An empty list is an answer too: the video is not asked about again."""
    with _edit(cfg):
        write_json_atomic(catalogue_path(cfg), {**load_catalog(cfg), sid: {"catalog": names, "catalog_at": iso_z(now)}})


def clear_catalog_at(cfg: Config, sid: str) -> bool:
    """Re-open one source's naming: drop its `catalog_at`. The next tick names the source again, and its clips are judged
    again against the new names. False when the row has no `catalog_at` (unknown source, or not named yet): nothing to
    re-open."""
    with _edit(cfg):
        latest = load_catalog(cfg)
        if latest.get(sid, {}).pop("catalog_at", None) is None:
            return False
        write_json_atomic(catalogue_path(cfg), latest)
    return True


def note_catalog_failed(cfg: Config, sid: str, now: datetime) -> None:
    """Stamp one source's failed naming (`catalog_failed_at`), keeping the row's other fields. The source is named again
    once `retry_due`; a naming that lands writes the row anew, without the stamp."""
    with _edit(cfg):
        latest = load_catalog(cfg)
        latest[sid] = {**latest.get(sid, {}), "catalog_failed_at": iso_z(now)}
        write_json_atomic(catalogue_path(cfg), latest)


def retry_due(failed_at: str | None, now: datetime) -> bool:
    """THE backoff rule naming and judging share: a source whose LLM call failed for a reason of its own (not
    a rate limit) is tried again once RETRY_AFTER has passed since that stamp. No stamp: due."""
    at = aware_utc(failed_at)
    return at is None or now - at >= RETRY_AFTER


def has_catalog(row: NamedVideo | None) -> TypeGuard[Catalog]:
    return row is not None and "catalog" in row and bool(row.get("catalog_at"))
