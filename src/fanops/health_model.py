# src/fanops/health_model.py — MOL-298/MOL-965: single constructor (build_health_report);
# primary operator channel = fanops doctor; the Studio's pages are projectors.
# Severity is the public check contract (not ok+warn soft-lies).
from __future__ import annotations

import logging
from typing import Literal

from fanops.config import Config
from fanops.errors import LEDGER_ERRORS, ToolchainMissingError
from fanops.health_probes import dep_health_list
from fanops.health_types import DepHealth, HealthReport

_log = logging.getLogger("fanops.health")

# What `build_health_report` raises: an unreadable ledger or control file, a missing tool, or an unreadable value.
HEALTH_ERRORS = (*LEDGER_ERRORS, ToolchainMissingError, ValueError)


def snapshot_daemon_status(cfg: Config, interval: int) -> dict:
    from fanops.health_probes import snapshot_daemon_status as _impl

    return _impl(cfg, interval)


def deps_from_snapshot(cfg: Config) -> list[DepHealth]:
    from fanops.health_probes import deps_from_snapshot as _impl

    return _impl(cfg)


def strip_metrics_freshness_check(cfg: Config) -> dict:
    from fanops.health_probes import strip_metrics_freshness_check as _impl

    return _impl(cfg)


__all__ = ["build_health_report"]


def build_health_report(
    cfg: Config,
    *,
    get=None,
    zernio_auth=None,
    live_get=None,
    probe_policy: Literal["live", "observe"] = "live",
    daemon_status=None,
) -> HealthReport:
    """Sole machine-health constructor — doctor checks, deps, bounded live confirm.

    Operator surfaces project from this report (or thin doctor_report.as_dict); they must not
    assemble a parallel verdict. `fanops up` is no consumer of this constructor.

    probe_policy:
      - 'live' (default): real network/launchd probes — doctor / CLI / Go-Live readiness.
      - 'observe': snapshot + local cfg only — CP observe (MOL-965 WP2-fix2).
        Defaults daemon_status→snapshot_daemon_status, deps→deps_from_snapshot; strip metrics freshness check (WP3); skips Meta token
        network + bounded live confirm.
    Explicit injectables always win over policy defaults.
    """
    from fanops.doctor import _assemble_doctor_checks, _doctor_notes

    if probe_policy == "observe" and daemon_status is None:
        daemon_status = snapshot_daemon_status
    checks = _assemble_doctor_checks(
        cfg, get=get, zernio_auth=zernio_auth, daemon_status=daemon_status, probe_policy=probe_policy
    )
    if probe_policy == "observe":
        deps = deps_from_snapshot(cfg)
        # WP3: strip metrics TTL is a required observe signal — UNKNOWN → unhealthy.
        checks.append(strip_metrics_freshness_check(cfg))
    else:
        deps = dep_health_list(cfg)
    notes = _doctor_notes(cfg, deps)
    return HealthReport(checks=checks, notes=notes, deps=deps)
