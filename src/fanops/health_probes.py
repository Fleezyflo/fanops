# src/fanops/health_probes.py — live probes, snapshot readers, dep/daemon health checks.
from __future__ import annotations

import logging
from datetime import UTC, datetime

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.health_projectors import project_deps_from_rows
from fanops.health_types import (
    STRIP_METRICS_CHECK_LABEL,
    DepHealth,
    Severity,
)
from fanops.post.zernio import ZERNIO_ERRORS

_log = logging.getLogger("fanops.health")

_STAGE_HANG_CEILING_S = 3600


def zernio_dep_health(cfg: Config) -> DepHealth:
    """Zernio is up when an authenticated read answers 2xx. v2 has nothing at its bare base (a GET answers 404
    `endpoint_not_found`), so the probe is the cheapest read: one account (GET /accounts?limit=1)."""
    import requests

    if not cfg.backend_has_creds("zernio"):
        return DepHealth("zernio", True, "skipped (not configured)")
    base = (cfg.zernio_url or "").rstrip("/")
    try:
        resp = requests.get(
            f"{base}/accounts",
            params={"limit": 1},
            timeout=3,
            headers={"Authorization": f"Bearer {cfg.zernio_api_key}"},
        )
    except requests.exceptions.RequestException:
        return DepHealth("zernio", False, "unreachable")
    if resp.status_code == 401:
        return DepHealth("zernio", False, "HTTP 401 — check ZERNIO_API_KEY")
    if not 200 <= resp.status_code < 300:
        return DepHealth("zernio", False, f"HTTP {resp.status_code}")
    return DepHealth("zernio", True, "reachable")


def llm_cli_dep_health(cfg: Config) -> DepHealth:
    """The claude binary. Missing is a failure row: LLM stages stop, publish and reconcile do not."""
    import shutil

    name = cfg.llm_cli_binary
    if shutil.which(name) is None:
        return DepHealth(name, False, f"{name} CLI not on PATH")
    return DepHealth(name, True, "on PATH")


def dep_health_list(cfg: Config) -> list[DepHealth]:
    """Runtime dependency rows: the Zernio API and the claude CLI. claude is always a row. A missing
    binary fails that row only — it does not refuse the process."""
    return [zernio_dep_health(cfg), llm_cli_dep_health(cfg)]


def daemon_liveness_check(cfg: Config) -> dict:
    """Publish-pump liveness — doctor owns the implementation."""
    from fanops.doctor import _daemon_liveness_check

    return _daemon_liveness_check(cfg)


def daemon_progress(cfg: Config) -> tuple[bool, str | None, dict | None]:
    """Activity-aware mid-pass liveness — the ONE owner both daemon.status and doctor call so the
    verdict is identical on every surface (no split-brain). Two signals combine:
      • snap = run_stage_snapshot(cfg) — the flock-held {stage, unit, stage_age} or None.
      • act  = daemon._newest_activity_ts(cfg) — the NEWEST run.log line of any kind.
    ALIVE when the log is FRESH (silent < ceiling): a stage that keeps emitting is working, however
    long it runs (a big transcribe/LLM stage legitimately runs >1h and logs every ~60s — that is NOT
    wedged). WEDGED only when a stage IS held AND the log has gone SILENT past the ceiling. A dead
    process (no launchd PID) is caught IMMEDIATELY by daemon.status — this override governs only the
    narrow "PID alive but stage silently hung" case, at the cost of up to _STAGE_HANG_CEILING_S (1h)
    detection lag (the ceiling MUST exceed the longest legitimate silent gap, or it false-flags a
    working pass). Returns the (alive_mid, line, snap) triple both callers destructure."""
    from fanops import daemon
    from fanops.errors import fail_open

    snap = None
    act = None
    with fail_open("daemon_progress"):
        from fanops.pipeline_run import run_stage_snapshot

        snap = run_stage_snapshot(cfg)
        act = daemon._newest_activity_ts(cfg)
    silent_s = (datetime.now(UTC) - act).total_seconds() if act else None
    # ALIVE: the log is fresh (still emitting) — working, however long the current stage runs.
    if silent_s is not None and silent_s < _STAGE_HANG_CEILING_S:
        line = (
            f"mid-pass: {snap['stage']} ({snap['unit']}) {int(snap['stage_age'])}s"
            if snap
            else f"active: last log {int(silent_s)}s ago"
        )
        return True, line, snap
    # WEDGED: a stage is held AND the log has gone SILENT past the ceiling.
    if snap and silent_s is not None and silent_s >= _STAGE_HANG_CEILING_S:
        return False, f"mid-pass: {snap['stage']} ({snap['unit']}) SILENT {int(silent_s)}s", snap
    return False, None, None


def heartbeat_stale(cfg: Config, *, interval: int | None = None) -> tuple[float | None, bool, int]:
    """Shared daemon heartbeat staleness (doctor + daemon.status — one threshold). Returns (age_s, stale, interval_s)."""
    from fanops import daemon
    from fanops.doctor import _DAEMON_DEFAULT_INTERVAL_S, _DAEMON_STALE_TICKS

    iv = interval if interval is not None else (daemon.installed_interval(cfg) or _DAEMON_DEFAULT_INTERVAL_S)
    try:
        age = daemon._heartbeat_age_s(cfg)
    except (OSError, ValueError) as exc:
        _log.warning("heartbeat_stale: heartbeat read failed (%s)", exc)
        age = None
    stale = age is None or age > _DAEMON_STALE_TICKS * iv
    return age, stale, iv


def build_field_shape(cfg: Config, *, led=None, list_posts=None) -> dict | None:
    """Learning field-shape verdict — None when not applicable (no zernio key). Fail-open on fetch errors."""
    if not cfg.backend_has_creds("zernio"):
        return None
    from fanops.field_shape import field_shape_report
    from fanops.ledger import Ledger

    led = led or Ledger.load(cfg)
    try:
        return field_shape_report(led, cfg, list_posts=list_posts)
    except (*ZERNIO_ERRORS, ControlFileError, OSError, ValueError) as exc:
        _log.warning("build_field_shape: field-shape report failed (%s)", exc)
        return None


def snapshot_daemon_status(cfg: Config, interval: int) -> dict:
    """Observe-mode launchd status: daemon strip snapshot only — never daemon.status()."""
    from fanops.health import SnapshotFreshness, read_daemon_strip_snapshot

    sr = read_daemon_strip_snapshot(cfg)
    if sr.freshness is not SnapshotFreshness.FRESH or not isinstance(sr.data, dict):
        # snapshot_freshness marker → doctor emits Severity.UNKNOWN (not "no heartbeat" FAIL).
        return {
            "installed": False,
            "loaded": False,
            "verdict": f"snapshot {sr.freshness.value}",
            "snapshot_freshness": sr.freshness.value,
            "heartbeat_age_s": None,
            "interval": interval,
        }
    out = dict(sr.data)
    out.setdefault("interval", interval)
    out["snapshot_freshness"] = SnapshotFreshness.FRESH.value
    return out


def deps_from_snapshot(cfg: Config) -> list[DepHealth]:
    """Observe-mode deps: project deps_health.json — no live zernio/claude probes."""
    from fanops.health import SnapshotFreshness, read_dep_snapshot

    sr = read_dep_snapshot(cfg)
    if sr.freshness is not SnapshotFreshness.FRESH or not isinstance(sr.data, dict):
        return [DepHealth("deps", False, f"deps unknown (snapshot {sr.freshness.value})", severity=Severity.UNKNOWN)]
    return project_deps_from_rows(sr.data.get("deps") or [])


def strip_metrics_freshness_check(cfg: Config) -> dict:
    """Required strip-metrics signal: non-FRESH → UNKNOWN (never calm zeros via healthy report)."""
    from fanops.doctor import _check
    from fanops.health import SnapshotFreshness, read_strip_metrics

    sr = read_strip_metrics(cfg)
    if sr.freshness is SnapshotFreshness.FRESH and isinstance(sr.data, dict):
        return _check(STRIP_METRICS_CHECK_LABEL, True)
    return _check(
        STRIP_METRICS_CHECK_LABEL,
        severity="unknown",
        hint=f"strip metrics snapshot {sr.freshness.value}",
    )
