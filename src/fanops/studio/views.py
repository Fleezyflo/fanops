"""What the Studio's pages share: the one ledger of a request, the strip above every page, the pump's banner, and the
Personas page. Reads only; what changes something is in the `actions_*` modules."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict

from flask import g, has_request_context

from fanops.accounts import Account, Accounts
from fanops.config import Config
from fanops.daemon_siblings import keeper_status
from fanops.doctor import deploy_code_check
from fanops.errors import ControlFileError
from fanops.health import PUMP_REMEDY, PumpState, deps_from_snapshot, half_live_state, pump_state, sending_backend_label
from fanops.launchd import JobStatus
from fanops.ledger import Ledger
from fanops.log import get_logger, state
from fanops.models import AccountVoice, PostState, canonical_handle
from fanops.moments import pick_account
from fanops.persona_directives import caption_directive
from fanops.personas import Persona, Personas
from fanops.pipeline import pending_gate_count
from fanops.post.publish_errors import refused_logins
from fanops.prompts import account_voice, pick_lens
from fanops.prompts_caption import surface_voice
from fanops.tag_activity import counting_stopped_signal


def led_for_request(cfg: Config) -> Ledger:
    """The ledger as this request sees it: whatever part of the page asks first loads it, and the others get the same one.
    A page that only needs numbers asks `Ledger.counts`."""
    if not has_request_context():
        return Ledger.load(cfg)
    if "ledger" not in g:
        g.ledger = Ledger.load(cfg)
    return g.ledger


@dataclass
class PersonaCard:
    """One persona on the page: its fields, the accounts it is linked to, and what the questions say about them."""

    persona: Persona
    linked_handles: list[str]
    quotes: list[tuple[str, str]]  # (question, its words)


def _quotes(cfg: Config, account: Account) -> list[tuple[str, str]]:
    """What each question tells the model about this account, word for word."""
    voice = caption_directive(account)
    quotes = [("Which moments to pick", pick_lens(pick_account(account)))]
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
    personas: list[PersonaCard]
    accounts: list[PersonaAccountLink]


def personas_page(cfg: Config) -> PersonasPage:
    """Every persona with its linked accounts and what the model is told about them, and every account's link. A broken
    control file raises ControlFileError (the page shows it)."""
    accts = Accounts.load(cfg).accounts
    by_pid: dict[str, list[Account]] = {}
    for a in accts:
        if a.persona_id:
            by_pid.setdefault(a.persona_id, []).append(a)
    cards: list[PersonaCard] = []
    for p in Personas.load(cfg).all():
        linked = by_pid.get(p.id, [])
        cards.append(PersonaCard(p, [a.handle for a in linked], _quotes(cfg, linked[0]) if linked else []))
    return PersonasPage(cards, [PersonaAccountLink(a.handle, a.persona_id) for a in accts])


class SystemStrip(TypedDict):
    is_live: bool
    mode: str
    half_live: bool
    half_live_hint: str
    questions: int
    counting_stopped: list[dict[str, str]]  # as `counting_stopped_signal` names them
    failed: int
    stopped: list[str]
    refused_logins: dict[str, int]
    ledger_unreadable: bool  # what comes from it is empty then


def build_system_strip(cfg: Config) -> SystemStrip:
    """What stands above every page: whether publishing is on, and what needs somebody."""
    half = half_live_state(cfg)
    # Tag counting stopped and not clearing on its own (a failed retry, a changed answer shape): tag_activity.json only.
    try:
        counting_stopped = counting_stopped_signal(cfg)
    except (OSError, ValueError) as exc:
        get_logger(cfg)("system_strip", "-", "counting_stopped_error", err=str(exc)[:160])
        counting_stopped = []
    try:
        counts = Ledger.counts(cfg)
    except ControlFileError as exc:  # the setup pages do without a ledger, so they still open
        state(cfg, "studio", "strip", "ledger_unreadable", level="error", err=str(exc)[:160])
        counts = None
    return {
        "is_live": cfg.settings.FANOPS_LIVE,
        "mode": sending_backend_label(cfg, deps_from_snapshot(cfg)),
        "half_live": half.is_half_live,
        "half_live_hint": half.hint,
        "questions": pending_gate_count(cfg),
        "counting_stopped": counting_stopped,
        "ledger_unreadable": counts is None,
        "failed": counts.posts[PostState.failed] if counts else 0,
        "stopped": counts.stopped if counts else [],
        "refused_logins": refused_logins(cfg, counts.refused) if counts else {},
    }


def resolve_account_handle(raw: str, cfg: Config) -> str:
    """Map ?account= to the canonical ledger/accounts handle (@-agnostic). An unknown one stays as it was typed, for the text
    that says so."""
    raw = (raw or "").strip()
    handle = canonical_handle(raw)
    return handle if any(a.handle == handle for a in Accounts.load(cfg).active()) else raw


def schedule_auto_ship(cfg: Config) -> bool:
    """Publishing is on and the pump is alive, so a post goes out at its time."""
    return cfg.settings.FANOPS_LIVE and pump_state(cfg).alive


class PumpBanner(TypedDict):
    deploy: str
    state: PumpState
    remedy: str | None
    questions: int
    keeper: JobStatus


def pump_banner(cfg: Config) -> PumpBanner:
    """What the pump is doing, how many questions wait for claude, what keeps the merged code from running, and whether
    launchd has the keeper."""
    pump = pump_state(cfg)
    deploy = deploy_code_check(cfg, pump)
    return {
        "deploy": deploy["hint"] if deploy else "",
        "state": pump,
        "remedy": PUMP_REMEDY.get(pump.word),
        "questions": pending_gate_count(cfg),
        "keeper": keeper_status(cfg),
    }
