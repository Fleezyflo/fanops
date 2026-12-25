"""Live dependency health (Issue 1: "nothing should be silently off").

MOL-298: runtime dependency verdicts are a THIN VIEW over health_model (one probe owner per dependency).
`system_health(cfg)` -> health_model.dep_health_list."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from fanops.config import Config
from fanops.health_probes import dep_health_list
from fanops.health_types import DepHealth

_log = logging.getLogger("fanops.health")

_SNAPSHOT_TTL_S = 1800  # 3× default daemon tick; constant beside reader (no new FANOPS_* knob)


class SnapshotFreshness(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    MISSING = "missing"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class SnapshotRead:
    freshness: SnapshotFreshness
    data: dict | None = None


def system_health(cfg: Config) -> list[DepHealth]:
    """Thin view: runtime dependency rows from the unified health model."""
    return dep_health_list(cfg)


def zernio_health(cfg: Config) -> DepHealth:
    from fanops.health_probes import zernio_dep_health

    return zernio_dep_health(cfg)


def refresh_runtime_snapshots(cfg: Config) -> None:
    refresh_dep_snapshot(cfg)
    refresh_daemon_strip_snapshot(cfg)
    refresh_strip_metrics(cfg)


def refresh_dep_snapshot(cfg: Config) -> list:
    """Probe every runtime dependency once and write the deps_health.json snapshot the Studio reads."""
    from datetime import datetime

    from fanops.controlio import write_json_atomic
    from fanops.health_probes import dep_health_list
    from fanops.timeutil import iso_z

    deps = dep_health_list(cfg)
    write_json_atomic(
        cfg.deps_health_path,
        {
            "checked_at": iso_z(datetime.now(UTC)),
            "deps": [{"name": d.name, "ok": d.ok, "detail": d.detail} for d in deps],
        },
    )
    return deps


def refresh_daemon_strip_snapshot(cfg: Config) -> dict:
    from datetime import datetime

    from fanops import daemon, daemon_siblings
    from fanops.controlio import write_json_atomic
    from fanops.timeutil import iso_z

    interval = daemon.installed_interval(cfg) or 600
    rep = daemon.status(cfg, interval=interval)
    siblings = daemon_siblings.sibling_agents_status()
    blob = {**rep, "siblings": siblings, "interval": interval, "checked_at": iso_z(datetime.now(UTC))}
    write_json_atomic(cfg.daemon_strip_path, blob)
    return blob


def refresh_strip_metrics(cfg: Config) -> dict:
    """PendingIndex runs HERE (writer), never in build_system_strip.
    Uses Ledger + fanops.pipeline_status only — does NOT import studio.views."""
    from collections import Counter
    from datetime import datetime

    from fanops.controlio import write_json_atomic
    from fanops.ledger import Ledger
    from fanops.models import PostState, SourceState
    from fanops.pipeline_status import PendingIndex, source_backlog
    from fanops.post.publish_errors import refused_logins
    from fanops.timeutil import iso_z

    led = Ledger.load(cfg)
    idx = PendingIndex.build(cfg, led)
    bl = source_backlog(led, cfg, idx)
    by_kind = Counter(kind for _, kind, _ in idx.ordered)
    blocked = bl.blocked_on_gates or (
        by_kind.get("moments", 0) + by_kind.get("moment_hooks", 0) + by_kind.get("captions", 0)
    )
    errored_ids = [
        sid for sid, s in sorted(led.sources.items()) if s.state in (SourceState.error, SourceState.moments_empty)
    ]
    failed = sum(1 for p in led.posts.values() if p.state is PostState.failed)
    blob = {
        "checked_at": iso_z(datetime.now(UTC)),
        "blocked_gates": int(blocked),
        "recoverable_sources": int(bl.recoverable),
        "errored_first_id": errored_ids[0] if errored_ids else None,
        "failed": int(failed),
        "refused_logins": refused_logins(cfg, led),
    }
    write_json_atomic(cfg.strip_metrics_path, blob)
    return blob


def _read_snapshot(p: Path) -> SnapshotRead:
    """Typed snapshot read: Fresh | Stale | Missing | Unreadable. Enforces checked_at TTL.
    Never probes network/launchctl/PendingIndex. Missing/stale must NOT be treated as calm zeros."""
    if not p.exists():
        return SnapshotRead(SnapshotFreshness.MISSING)
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return SnapshotRead(SnapshotFreshness.UNREADABLE)
    if not isinstance(data, dict):
        return SnapshotRead(SnapshotFreshness.UNREADABLE)
    checked = data.get("checked_at")
    if not checked:
        return SnapshotRead(SnapshotFreshness.STALE, data)
    try:
        from fanops.timeutil import parse_iso

        age = (datetime.now(UTC) - parse_iso(str(checked))).total_seconds()
    except (ValueError, TypeError):
        return SnapshotRead(SnapshotFreshness.UNREADABLE, data)
    if age < 0 or age > _SNAPSHOT_TTL_S:
        return SnapshotRead(SnapshotFreshness.STALE, data)
    return SnapshotRead(SnapshotFreshness.FRESH, data)


def read_dep_snapshot(cfg: Config) -> SnapshotRead:
    return _read_snapshot(cfg.deps_health_path)


def read_daemon_strip_snapshot(cfg: Config) -> SnapshotRead:
    return _read_snapshot(cfg.daemon_strip_path)


def read_strip_metrics(cfg: Config) -> SnapshotRead:
    return _read_snapshot(cfg.strip_metrics_path)
