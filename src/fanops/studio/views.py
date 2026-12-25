"""Pure read-model builders for the Studio (no HTTP, no Flask). Each request re-loads the ledger
(lock-free) and assembles these dataclasses; templates render them. Mutations live in actions.py."""

from __future__ import annotations

from dataclasses import dataclass

from fanops.accounts import Account, Accounts
from fanops.config import Config
from fanops.daemon_siblings import sibling_agents_status
from fanops.doctor import _deploy_code_check
from fanops.health import (
    PUMP_REMEDY,
    SnapshotFreshness,
    deps_from_snapshot,
    half_live_state,
    pump_state,
    read_strip_metrics,
    sending_backend_label,
)
from fanops.ledger import Ledger
from fanops.models import canonical_handle
from fanops.personas import Persona, Personas
from fanops.pipeline import pending_gate_count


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
    from fanops.models import AccountVoice
    from fanops.moments import _pick_account
    from fanops.persona_directives import caption_directive
    from fanops.prompts import account_voice, pick_lens
    from fanops.prompts_caption import surface_voice

    voice = caption_directive(account)
    quotes = [("Which moments to pick", pick_lens(_pick_account(account)))]
    if voice:
        asked = AccountVoice(handle=account.handle, voice=voice)
        quotes += [("The hook", account_voice(asked)), ("The caption", surface_voice(voice))]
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
    half = half_live_state(cfg)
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
        "half_live": half.is_half_live,
        "half_live_hint": half.hint,
    }


def resolve_account_handle(raw: str, cfg: Config) -> str:
    """Map ?account= to the canonical ledger/accounts handle (@-agnostic). An unknown one stays as it was typed, for the text
    that says so."""
    raw = (raw or "").strip()
    handle = canonical_handle(raw)
    return handle if any(a.handle == handle for a in Accounts.load(cfg).active()) else raw


def schedule_auto_ship(cfg: Config) -> bool:
    """Publishing is on and the pump is alive, so a post goes out at its time."""
    return cfg.is_live and pump_state(cfg).alive


def pump_banner(cfg: Config) -> dict:
    """What the pump is doing, how many questions wait for claude, what keeps the merged code from running, and the helper
    agents that launchd should have loaded."""
    state = pump_state(cfg)
    deploy = _deploy_code_check(cfg, state)
    return {
        "deploy": deploy["hint"] if deploy else "",
        "state": state,
        "remedy": PUMP_REMEDY.get(state.word),
        "questions": pending_gate_count(cfg),
        "siblings": [s for s in sibling_agents_status(cfg) if s["alarm"]],
    }
