"""Is FanOps working? Whether the pump is alive (`pump_state`), whether Zernio and claude answer (`system_health`), whether a
channel can publish (`half_live_state`), and the rows of a health report, which `doctor.build_health_report` makes.

Zernio and claude are not cheap to ask, so the pump writes down what they said, and the Studio's pages read that."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import NamedTuple, TypedDict

import requests

from fanops import daemon, launchd
from fanops.accounts import effective_publish_mode, live_route_exists
from fanops.config import Config
from fanops.controlio import read_json, write_json_atomic
from fanops.errors import ControlFileError, ToolchainMissingError
from fanops.llm import claude_login_problem, claude_login_status
from fanops.log import get_logger
from fanops.pipeline_run import paused, run_stage_snapshot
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


class Check(TypedDict):
    """One row about FanOps itself. One that is fine carries no hint."""

    label: str
    ok: bool
    severity: Severity
    hint: str


class Dep(TypedDict):
    """A `DepHealth` on disk and in `fanops doctor --json`."""

    name: str
    ok: bool
    detail: str
    severity: Severity


@dataclass(frozen=True)
class DepHealth:
    """Whether a program or service FanOps needs answers (zernio / claude)."""

    name: str
    severity: Severity
    detail: str

    @property
    def ok(self) -> bool:
        return self.severity not in (Severity.FAIL, Severity.UNKNOWN)

    def as_dict(self) -> Dep:
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "severity": self.severity}


class ReportSaid(TypedDict):
    """`fanops doctor --json`."""

    healthy: bool
    severity: Severity
    checks: list[Check]
    notes: list[str]
    deps: list[Dep]


@dataclass
class HealthReport:
    """Every row, and what is worth knowing beside them."""

    checks: list[Check]
    notes: list[str]
    deps: list[DepHealth] = field(default_factory=list[DepHealth])

    def to_json_dict(self) -> ReportSaid:
        return {
            "healthy": report_is_healthy(self),
            "severity": overall_severity(self),
            "checks": self.checks,
            "notes": self.notes,
            "deps": [d.as_dict() for d in self.deps],
        }


def worst_first(report: HealthReport) -> list[tuple[Severity, str, str]]:
    """Every row of the report as (severity, what it is about, what to do), the worst first."""
    rows = [(c["severity"], c["label"], c["hint"]) for c in report.checks]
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
    elif quiet > (_TURN_QUIET if lines.in_turn else _IDLE_TICKS * timedelta(seconds=launchd.tick_s(cfg))):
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
        return DepHealth("zernio", Severity.OK, "skipped (not configured)")
    try:
        zernio_list_accounts(cfg)
    except requests.exceptions.RequestException:
        return DepHealth("zernio", Severity.FAIL, "unreachable")
    except ZERNIO_ERRORS as e:
        return DepHealth("zernio", Severity.FAIL, str(e)[:160])
    return DepHealth("zernio", Severity.OK, "reachable")


def _claude_health(cfg: Config) -> DepHealth:
    """claude is installed and signed in on the operator's Claude plan. WARN in the week before a stored login ends, since an
    unattended pump asks nothing after that. Never tells the email, the organisation or an id."""
    if cfg.host.which("claude") is None:
        hint = "claude CLI not on PATH: install Claude Code and run `claude auth login` with your Claude account"
        return DepHealth("claude", Severity.FAIL, hint)
    env_file = cfg.root / ".env"
    status = claude_login_status(cfg)
    problem = claude_login_problem(status, env_file)
    if problem or not status:
        return DepHealth("claude", Severity.FAIL, str(problem))
    said, ends = f"signed in with {status['authMethod']}", status["loginExpiresAt"]
    if ends is None:
        return DepHealth("claude", Severity.OK, said)
    said += f"; this login ends by {ends.date().isoformat()}"
    if ends - cfg.host.now() > _LOGIN_ENDING_SOON:
        return DepHealth("claude", Severity.OK, said)
    fix = f"`claude setup-token` and CLAUDE_CODE_OAUTH_TOKEN in {env_file} keep unattended runs signed in"
    return DepHealth("claude", Severity.WARN, f"{said}. {fix}")


def system_health(cfg: Config) -> list[DepHealth]:
    """Whether Zernio and claude answer, asked now."""
    return [_zernio_health(cfg), _claude_health(cfg)]


class HalfLiveState(NamedTuple):
    """Publishing is on, and no channel can publish."""

    is_half_live: bool
    hint: str


def half_live_state(cfg: Config) -> HalfLiveState:
    if not cfg.settings.FANOPS_LIVE or live_route_exists(cfg):
        return HalfLiveState(False, "")
    return HalfLiveState(
        True,
        "Publishing is on, but no channel can publish, so every post stays queued. Go Live page: connect a channel.",
    )


def sending_backend_label(cfg: Config, deps: list[DepHealth]) -> str:
    """The backend that will actually send — `effective_publish_mode` — with each sending provider's DepHealth detail
    when that row is not ok. A snapshot-unknown `deps` row annotates every sending provider."""
    mode = effective_publish_mode(cfg)
    if not cfg.settings.FANOPS_LIVE:
        return mode
    bad = {d.name: d.detail for d in deps if not d.ok}
    unknown = bad.get("deps")
    return ", ".join(f"{p} ({bad[p]})" if p in bad else f"{p} ({unknown})" if unknown else p for p in mode.split(", "))


# ---- what the pump writes down for the Studio's pages ----

_SNAPSHOT_TTL_S = 1800  # 3× default daemon tick; constant beside reader (no new FANOPS_* knob)


class _Snapshot(TypedDict):
    checked_at: str
    deps: list[Dep]


def refresh_dep_snapshot(cfg: Config) -> list[DepHealth]:
    """Probe every runtime dependency once and write the deps_health.json snapshot the Studio reads."""
    deps = system_health(cfg)
    write_json_atomic(cfg.deps_health_path, {"checked_at": iso_z(cfg.host.now()), "deps": [d.as_dict() for d in deps]})
    return deps


def deps_from_snapshot(cfg: Config) -> list[DepHealth]:
    """What the pump last heard from Zernio and claude, or one row that says why nobody knows."""
    p, why = cfg.deps_health_path, "missing"
    if p.exists():
        try:
            said = read_json(p, _Snapshot)
            age = (cfg.host.now() - parse_iso(said["checked_at"])).total_seconds()
            if 0 <= age <= _SNAPSHOT_TTL_S:
                return [DepHealth(d["name"], d["severity"], d["detail"]) for d in said["deps"]]
            why = "stale"
        except (ControlFileError, ValueError):
            why = "unreadable"
    return [DepHealth("deps", Severity.UNKNOWN, f"deps unknown (snapshot {why})")]
