"""Pure read-model builders for the Studio (no HTTP, no Flask). Each request re-loads the ledger
(lock-free) and assembles these dataclasses; templates render them. Mutations live in actions.py."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fanops.accounts import Account, Accounts
from fanops.config import Config
from fanops.daemon import LAUNCHCTL_ERRORS
from fanops.errors import CONTROL_FILE_ERRORS
from fanops.health_probes import deps_from_snapshot
from fanops.health_projectors import sending_backend_label
from fanops.ledger import Ledger
from fanops.personas import Persona, Personas


def led_for_request(cfg: Config) -> Ledger:
    """One Ledger.load per Studio HTTP request. Outside a request (CLI/tests): load normally."""
    from flask import g, has_request_context

    if has_request_context():
        led = getattr(g, "fanops_ledger", None)
        if led is None:
            led = Ledger.load(cfg)
            g.fanops_ledger = led
        return led
    return Ledger.load(cfg)


@dataclass
class PersonaCard:
    """One persona on the page: its fields, the accounts it is linked to, and what the questions say about them."""

    persona: Persona
    linked_handles: list[str]
    quotes: list[tuple[str, str]]  # (question, its words)


def _quotes(cfg: Config, account: Account) -> list[tuple[str, str]]:
    """What each question tells the model about this account, word for word."""
    from fanops.moments import _hook_persona_entry, _persona_entry
    from fanops.persona_directives import caption_directive
    from fanops.prompts import account_voice, pick_lens
    from fanops.prompts_caption import surface_voice

    voice = caption_directive(account)
    quotes = [("Which moments to pick", pick_lens(_persona_entry(cfg, account)))]
    if voice:
        quotes += [("The hook", account_voice(_hook_persona_entry(account))), ("The caption", surface_voice(voice))]
    return quotes


@dataclass
class PersonaAccountLink:
    """A2: one account row for the Personas "connect" section — its current persona link (or None), so
    the operator can connect/disconnect each account to a persona from a dropdown."""

    handle: str
    persona_id: str | None


@dataclass
class PersonasPage:
    personas: list  # PersonaCard
    accounts: list  # PersonaAccountLink


def personas_page(cfg: Config) -> PersonasPage:
    """Every persona with its linked accounts and what the model is told about them, and every account's link. A broken
    control file raises ControlFileError (the page shows it)."""
    accts = Accounts.load(cfg).accounts
    by_pid: dict[str, list[Account]] = {}
    for a in accts:
        if a.persona_id:
            by_pid.setdefault(a.persona_id, []).append(a)
    cards = []
    for p in Personas.load(cfg).all():
        linked = by_pid.get(p.id, [])
        cards.append(PersonaCard(p, [a.handle for a in linked], _quotes(cfg, linked[0]) if linked else []))
    return PersonasPage(cards, [PersonaAccountLink(a.handle, a.persona_id) for a in accts])


def _publish_mode_label(cfg: Config) -> str:
    """Thin delegate to cfg.effective_publish_mode (UI-LIE-FIX root: the truth lives on Config so
    every caller — display, hx-confirm, friendly error — reads the SAME source). Kept as the
    historical helper name for the call sites that already use it."""
    return cfg.effective_publish_mode()


def build_system_strip(cfg: Config) -> dict:
    """Global system strip read-model: whether publishing is on + blocked gate count + failed-post alert. Health dots lazy-load via htmx."""
    from fanops.health import SnapshotFreshness, read_strip_metrics
    from fanops.log import get_logger  # a strip sub-read failure is RECORDED, never a silently-zeroed badge

    strip_metrics_unknown = False
    try:
        sr = read_strip_metrics(cfg)
        if sr.freshness is SnapshotFreshness.FRESH and isinstance(sr.data, dict):
            m = sr.data
            blocked = int(m.get("blocked_gates") or 0)
            recoverable = int(m.get("recoverable_sources") or 0)
            errored_first_id = m.get("errored_first_id")
            failed = int(m.get("failed") or 0)
            refused_logins = m.get("refused_logins") or {}
        else:
            # Missing/stale/unreadable → unknown, never calm zero. Do not Ledger.load on the strip path.
            strip_metrics_unknown = True
            blocked = None
            recoverable = 0
            errored_first_id = None
            failed = 0
            refused_logins = {}
    except (OSError, TypeError, ValueError) as exc:
        get_logger(cfg)("system_strip", "-", "pipeline_status_error", err=str(exc)[:160])
        strip_metrics_unknown = True
        blocked = None
        recoverable = 0
        errored_first_id = None
        failed = 0
        refused_logins = {}
    errored = recoverable
    # Tag counting stopped and not clearing on its own (a failed retry, a changed answer shape): tag_activity.json only.
    try:
        from fanops.tag_activity import counting_stopped_signal

        counting_stopped = counting_stopped_signal(cfg)
    except (OSError, ValueError) as exc:
        get_logger(cfg)("system_strip", "-", "counting_stopped_error", err=str(exc)[:160])
        counting_stopped = []
    try:
        from fanops.health_projectors import half_live_state

        hl = half_live_state(cfg)
        half_live, half_live_hint = hl.is_half_live, (hl.hint or "")
    except CONTROL_FILE_ERRORS as exc:
        get_logger(cfg)("system_strip", "-", "half_live_error", err=str(exc)[:160])
        half_live, half_live_hint = True, "readiness unavailable — not confirmed LIVE"
    return {
        "is_live": cfg.is_live,
        "mode": sending_backend_label(cfg, deps_from_snapshot(cfg)),
        "blocked_gates": blocked,
        "strip_metrics_unknown": strip_metrics_unknown,
        "recoverable_sources": recoverable,
        "failed": failed,
        "refused_logins": refused_logins,
        "counting_stopped": counting_stopped,
        "errored_sources": errored,
        "errored_first_id": errored_first_id,
        "half_live": half_live,
        "half_live_hint": half_live_hint,
    }


def resolve_account_handle(raw: str, cfg: Config) -> str:
    """Map ?account= to the canonical ledger/accounts handle (@-agnostic)."""
    raw = (raw or "").strip()
    if not raw:
        return raw
    from fanops.models import validate_account_handle

    try:
        bare = validate_account_handle(raw)
    except ValueError:
        bare = raw.lstrip("@").lower()
    for a in Accounts.load(cfg).active():
        if a.handle == bare:
            return a.handle
    return raw  # unknown handle — preserve operator input for empty-state copy


def schedule_auto_ship(cfg: Config) -> bool:
    """Live + daemon alive — Schedule is read-only; posts ship on the clock."""
    if not cfg.is_live:
        return False
    dh = daemon_health(cfg)
    return bool(dh and dh.get("verdict") == "alive")


def daemon_health(cfg: Config) -> dict | None:
    """Fail-open liveness of the launchd PIPELINE DRIVER for the Home banner. Returns daemon.status()'s
    verdict dict (loaded/pid/last_exit/heartbeat_age_s/verdict), or None when it can't be judged — non-darwin,
    launchctl absent, or any error — so Home never 500s and a non-mac dev box shows no false alarm. The
    detection already exists in daemon.status(); this only SURFACES it where the operator looks. Lazy import
    keeps the launchd/subprocess dependency off the core view path; htmx-loaded on-demand (mirrors
    /golive/health) so it never runs a subprocess on the spine's every-surface home_status read.

    Enriched with `interval`/`pending_gates` so the banner can frame a NOT-INSTALLED driver as OPT-IN
    rather than a fault; gates are always answered by the LLM, so there is no AI on/off to disclose."""
    try:
        from fanops import daemon, daemon_siblings, pipeline

        interval = daemon.installed_interval(cfg) or 600
        rep = daemon.status(cfg, interval=interval)
        pending_gates = None  # never let a torn agent_io dir 500 the banner
        try:
            pending_gates = pipeline.pending_gate_count(cfg)  # need-aware truth: claude runs ONLY to answer these
        except (OSError, ValueError) as exc:
            logging.getLogger("fanops.studio.views").debug(
                "studio.views.daemon_health.pending_gates fail-open: %s: %s",
                type(exc).__name__,
                str(exc)[:200],
                exc_info=True,
            )
        siblings = daemon_siblings.sibling_agents_status(cfg)
        from fanops.pipeline_run import run_status_line

        out = {**rep, "interval": interval, "pending_gates": pending_gates, "siblings": siblings}
        run_line = run_status_line(cfg)
        if run_line != "run=idle":
            out["run_line"] = run_line
        return out
    except LAUNCHCTL_ERRORS as exc:
        logging.getLogger("fanops.studio.views").debug(
            "studio.views.daemon_health fail-open: %s: %s", type(exc).__name__, str(exc)[:200], exc_info=True
        )
        return None


def daemon_health_strip(cfg: Config) -> dict | None:
    """Home daemon partial — snapshot facts + live heartbeat/activity via project_daemon_strip."""
    from fanops import pipeline
    from fanops.health import SnapshotFreshness, read_daemon_strip_snapshot
    from fanops.health_probes import daemon_progress, heartbeat_stale
    from fanops.health_projectors import project_daemon_strip
    from fanops.pipeline_run import RUN_UNKNOWN, run_status_line

    sr = read_daemon_strip_snapshot(cfg)
    run_line = run_status_line(cfg)
    if run_line == RUN_UNKNOWN:
        return {"verdict": "unknown", "installed": False, "loaded": False, "hint": "the run lock cannot be read"}
    alive_mid, _, _ = daemon_progress(cfg)
    live_activity = bool(alive_mid) or bool(run_line and run_line != "run=idle")
    if sr.freshness in (SnapshotFreshness.MISSING, SnapshotFreshness.UNREADABLE) and not live_activity:
        return {
            "verdict": "unknown",
            "installed": False,
            "loaded": False,
            "hint": f"daemon strip snapshot {sr.freshness.value}",
        }
    snap = dict(sr.data) if isinstance(sr.data, dict) else {}
    pending_gates = None
    try:
        pending_gates = pipeline.pending_gate_count(cfg)
    except (OSError, ValueError) as exc:
        logging.getLogger("fanops.studio.views").debug(
            "studio.views.daemon_health_strip.pending_gates fail-open: %s: %s",
            type(exc).__name__,
            str(exc)[:200],
            exc_info=True,
        )
    age, stale, _iv = heartbeat_stale(cfg, interval=snap.get("interval") or 600)
    return project_daemon_strip(
        snap, age=age, stale=stale, pending_gates=pending_gates, run_line=run_line, alive_mid=alive_mid
    )
