"""Is FanOps working? Whether the pump is alive (`pump_state`), whether Zernio and claude answer (`system_health`), whether a
channel can publish (`half_live_state`), and the rows of a health report, which `doctor.build_health_report` makes.

The pump writes what is not cheap to ask into two files of 00_control, and the Studio's pages read those."""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

import requests

from fanops import daemon
from fanops.config import Config
from fanops.controlio import write_json_atomic
from fanops.errors import CONTROL_FILE_ERRORS, ToolchainMissingError
from fanops.ledger import Ledger
from fanops.llm import claude_login_problem, claude_login_status
from fanops.log import get_logger
from fanops.models import PostState, SourceState
from fanops.pipeline_run import paused, run_stage_snapshot
from fanops.pipeline_status import PendingIndex, source_backlog
from fanops.post.publish_errors import refused_logins
from fanops.post.zernio import ZERNIO_ERRORS, zernio_list_accounts
from fanops.timeutil import iso_z, parse_iso

# ---- the rows of a report ----


class Severity(StrEnum):
    """How bad a row is. FAIL and UNKNOWN stop something, WARN does not."""

    OK = "ok"
    INFO = "info"
    WARN = "warn"
    FAIL = "fail"
    UNKNOWN = "unknown"


# What cannot be judged ranks with what fails.
_SEV_RANK = {
    Severity.OK: 0,
    Severity.INFO: 1,
    Severity.WARN: 2,
    Severity.FAIL: 3,
    Severity.UNKNOWN: 3,
}


@dataclass(frozen=True)
class DepHealth:
    """Whether a program or service FanOps needs answers (zernio / claude)."""

    name: str
    ok: bool
    detail: str
    severity: Severity = field(default=None)  # type: ignore[assignment]

    def __post_init__(self) -> None:
        said = self.severity or (Severity.OK if self.ok else Severity.FAIL)
        object.__setattr__(self, "severity", Severity(said))

    def as_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "severity": self.severity.value}


@dataclass
class HealthReport:
    """Every row, and what is worth knowing beside them."""

    checks: list[dict]
    notes: list[str]
    deps: list[DepHealth] = field(default_factory=list)

    def to_json_dict(self) -> dict:
        return {
            "healthy": report_is_healthy(self),
            "severity": overall_severity(self).value,
            "checks": self.checks,
            "notes": self.notes,
            "deps": [d.as_dict() for d in self.deps],
        }


def worst_first(report: HealthReport) -> list[tuple[Severity, str, str]]:
    """Every row of the report as (severity, what it is about, what to do), the worst first."""
    rows = [(Severity(c["severity"]), c["label"], c["hint"]) for c in report.checks]
    rows += [(d.severity, d.name, d.detail) for d in report.deps]
    return sorted(rows, key=lambda row: -_SEV_RANK[row[0]])


def overall_severity(report: HealthReport) -> Severity:
    rows = worst_first(report)
    return rows[0][0] if rows else Severity.OK


def report_is_healthy(report: HealthReport) -> bool:
    """Whether nothing is stopped: no row fails, and none is unknown."""
    return _SEV_RANK[overall_severity(report)] < _SEV_RANK[Severity.FAIL]


# ---- the pump ----


class PumpWord(StrEnum):
    running = "running"  # it waits for its next turn
    working = "working"  # it is in one
    silent = "silent"  # its process is there and has written nothing for too long
    crashed = "crashed"  # launchd has it, and no process runs
    unloaded = "unloaded"  # launchd does not have it
    paused = "paused"  # by the operator


# What the operator does about it.
PUMP_REMEDY = {
    PumpWord.silent: "start it anew with `fanops daemon install`",
    PumpWord.crashed: "launchd starts it again every minute; 07_reports/daemon.err says why it ends",
    PumpWord.unloaded: "load it with `fanops daemon install`",
    PumpWord.paused: "nothing is made or sent until you resume it (Go-Live, or `fanops resume`)",
}

_IDLE_TICKS = 3  # so many turns without a line of its own, and a pump between two turns is silent
_TURN_QUIET = timedelta(hours=3)  # in a turn: recognising the speech of a two-hour video takes that long without a line


@dataclass(frozen=True)
class PumpState:
    word: PumpWord
    detail: str  # in words: at what, since when, or why not
    pid: int | None = None
    commit: str | None = None  # the code this process runs
    step: str | None = None  # what its turn is at
    last_tick: datetime | None = None  # when its newest turn began

    @property
    def alive(self) -> bool:
        return self.word in (PumpWord.running, PumpWord.working)

    def __str__(self) -> str:
        return f"{self.word}: {self.detail}"


def _for(span: timedelta) -> str:
    minutes = int(span.total_seconds()) // 60
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


def pump_state(cfg: Config) -> PumpState:
    """Whether the pump is alive, asked now of launchd and of the lines its own process wrote into run.log. The Studio, the
    keeper and every command write there too, which says nothing about the pump."""
    try:
        job = daemon.pump_job(cfg)
    except ToolchainMissingError:  # no launchd on this machine
        job = daemon.PumpJob(loaded=False)
    if not job.loaded:
        return PumpState(PumpWord.unloaded, "launchd does not have it")
    if job.pid is None:
        program = daemon.installed_program(cfg)
        cannot = program and not os.access(program, os.X_OK)
        return PumpState(
            PumpWord.crashed, f"{program} cannot be started" if cannot else f"it ended with exit code {job.last_exit}"
        )
    now = cfg.host.now()
    lines = daemon.pump_lines(cfg, job)
    stage = run_stage_snapshot(cfg) if lines.in_turn else None
    step = f"{stage['stage']} {stage['unit']}".removesuffix(" -") if stage and stage["pid"] == job.pid else None
    quiet = now - (lines.last or now - timedelta(seconds=job.age_s or 0))
    if paused(cfg):
        word, detail = PumpWord.paused, "by you"
    elif quiet > (_TURN_QUIET if lines.in_turn else _IDLE_TICKS * timedelta(seconds=daemon.tick_s(cfg))):
        word, detail = PumpWord.silent, f"no line of it for {_for(quiet)}" + (f", at {step}" if step else "")
    elif lines.in_turn and lines.tick:
        word, detail = PumpWord.working, (f"at {step}, " if step else "") + f"in its turn for {_for(now - lines.tick)}"
    elif lines.tick:
        word, detail = PumpWord.running, f"its last turn began {_for(now - lines.tick)} ago"
    else:
        word, detail = PumpWord.running, "it has just started"
    return PumpState(word, detail, job.pid, lines.code, step, lines.tick)


def note_pump(cfg: Config) -> PumpState:
    """What the pump is doing, noted in run.log when that is another word than last time. The keeper asks every two
    minutes."""
    state = pump_state(cfg)
    was = next((r.get("now") for r in daemon.log_records(cfg) if r.get("outcome") == "pump"), None)
    if was != state.word:
        get_logger(cfg)("health", "-", "pump", was=was, now=state.word, detail=state.detail)
    return state


# ---- the services and programs it needs ----

_LOGIN_ENDING_SOON = timedelta(days=7)


def _zernio_health(cfg: Config) -> DepHealth:
    """Zernio gives this key the account list that Go-Live reads. Never tells the key."""
    if not cfg.backend_has_creds("zernio"):
        return DepHealth("zernio", True, "skipped (not configured)")
    try:
        zernio_list_accounts(cfg)
    except requests.exceptions.RequestException:
        return DepHealth("zernio", False, "unreachable")
    except ZERNIO_ERRORS as e:
        return DepHealth("zernio", False, str(e)[:160])
    return DepHealth("zernio", True, "reachable")


def _claude_health(cfg: Config) -> DepHealth:
    """claude is installed and signed in on the operator's Claude plan. WARN in the week before a stored login ends, since an
    unattended pump asks nothing after that. Never tells the email, the organisation or an id."""
    if cfg.host.which("claude") is None:
        hint = "claude CLI not on PATH: install Claude Code and run `claude auth login` with your Claude account"
        return DepHealth("claude", False, hint)
    env_file = cfg.root / ".env"
    status = claude_login_status(cfg)
    problem = claude_login_problem(status, env_file)
    if problem or not status:
        return DepHealth("claude", False, str(problem))
    said, ends = f"signed in with {status['authMethod']}", status["loginExpiresAt"]
    if ends is None:
        return DepHealth("claude", True, said)
    said += f"; this login ends by {ends.date().isoformat()}"
    if ends - cfg.host.now() > _LOGIN_ENDING_SOON:
        return DepHealth("claude", True, said)
    fix = f"`claude setup-token` and CLAUDE_CODE_OAUTH_TOKEN in {env_file} keep unattended runs signed in"
    return DepHealth("claude", True, f"{said}. {fix}", Severity.WARN)


def system_health(cfg: Config) -> list[DepHealth]:
    """Whether Zernio and claude answer, asked now."""
    return [_zernio_health(cfg), _claude_health(cfg)]


class HalfLiveState(NamedTuple):
    """Publishing is on, and no channel can publish."""

    is_half_live: bool
    hint: str


def half_live_state(cfg: Config) -> HalfLiveState:
    """An accounts file that cannot be read is not a channel that can publish."""
    try:
        if not cfg.is_live or cfg.live_route_exists:
            return HalfLiveState(False, "")
    except CONTROL_FILE_ERRORS as exc:
        return HalfLiveState(True, f"cannot tell whether a channel can publish: {str(exc)[:160]}")
    return HalfLiveState(
        True,
        "Publishing is on, but no channel can publish, so every post stays queued. "
        "Go-Live tab: give a channel a provider with a key, or stop publishing.",
    )


def sending_backend_label(cfg: Config, deps: list[DepHealth]) -> str:
    """The backend that will actually send — cfg.effective_publish_mode — with each sending provider's DepHealth detail
    when that row is not ok. A snapshot-unknown `deps` row annotates every sending provider."""
    mode = cfg.effective_publish_mode()
    if not cfg.is_live:
        return mode
    bad = {d.name: d.detail for d in deps if not d.ok}
    unknown = bad.get("deps")
    return ", ".join(f"{p} ({bad[p]})" if p in bad else f"{p} ({unknown})" if unknown else p for p in mode.split(", "))


# ---- what the pump writes down for the Studio's pages ----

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


def refresh_runtime_snapshots(cfg: Config) -> None:
    refresh_dep_snapshot(cfg)
    refresh_strip_metrics(cfg)


def refresh_dep_snapshot(cfg: Config) -> list[DepHealth]:
    """Probe every runtime dependency once and write the deps_health.json snapshot the Studio reads."""
    deps = system_health(cfg)
    write_json_atomic(cfg.deps_health_path, {"checked_at": iso_z(cfg.host.now()), "deps": [d.as_dict() for d in deps]})
    return deps


def refresh_strip_metrics(cfg: Config) -> dict:
    """PendingIndex runs HERE (writer), never in build_system_strip.
    Uses Ledger + fanops.pipeline_status only — does NOT import studio.views."""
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
        "checked_at": iso_z(cfg.host.now()),
        "blocked_gates": int(blocked),
        "recoverable_sources": int(bl.recoverable),
        "errored_first_id": errored_ids[0] if errored_ids else None,
        "failed": int(failed),
        "refused_logins": refused_logins(cfg, led),
    }
    write_json_atomic(cfg.strip_metrics_path, blob)
    return blob


def _read_snapshot(cfg: Config, p: Path) -> SnapshotRead:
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
        age = (cfg.host.now() - parse_iso(str(checked))).total_seconds()
    except (ValueError, TypeError):
        return SnapshotRead(SnapshotFreshness.UNREADABLE, data)
    if age < 0 or age > _SNAPSHOT_TTL_S:
        return SnapshotRead(SnapshotFreshness.STALE, data)
    return SnapshotRead(SnapshotFreshness.FRESH, data)


def deps_from_snapshot(cfg: Config) -> list[DepHealth]:
    """What the pump last heard from Zernio and claude, or one row that says why nobody knows."""
    sr = _read_snapshot(cfg, cfg.deps_health_path)
    if sr.freshness is not SnapshotFreshness.FRESH or sr.data is None:
        return [DepHealth("deps", False, f"deps unknown (snapshot {sr.freshness.value})", Severity.UNKNOWN)]
    return [DepHealth(**{k: row.get(k) for k in ("name", "ok", "detail", "severity")}) for row in sr.data["deps"]]


def read_strip_metrics(cfg: Config) -> SnapshotRead:
    return _read_snapshot(cfg, cfg.strip_metrics_path)
