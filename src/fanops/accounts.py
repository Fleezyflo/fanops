"""The accounts that FanOps posts for, as `00_control/accounts.json` has them: handle, status, platforms, persona, and
for each platform the provider that publishes it with the account's id there. No keys: those are settings.

A channel is one platform of an account. It is connected when it has a provider (`effective_provider`) and an id
there (`resolve_account_id`). Everything that writes the file goes through `_accounts_txn`."""

from __future__ import annotations

import logging
from contextlib import AbstractContextManager
from enum import StrEnum
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import BaseModel, Field

from fanops.config import Config
from fanops.controlio import (
    file_lock,
    load_raw_list,
    write_json_atomic,
)
from fanops.errors import CONTROL_FILE_ERRORS
from fanops.errors import reason as _reason
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Platform, PostState, canonical_handle, validate_account_handle
from fanops.personas import Persona, Personas
from fanops.secret_provider import youtube_token_key
from fanops.shapes import Object, as_object, is_object, objects

_log = logging.getLogger("fanops.accounts")


class AccountStatus(StrEnum):
    planned = "planned"  # at rest: it gets no posts and sends none. Go-Live can activate it.
    active = "active"
    retired = "retired"  # at rest for good: Go-Live has no button for it, and nothing asks to repair its channels.


# The platforms that each provider publishes. `post.providers.PROVIDERS` has the functions that talk to it.
SERVES = {
    "zernio": frozenset({Platform.instagram, Platform.tiktok}),
    "youtube": frozenset({Platform.youtube}),
}


def _serves(backend: str, platform: str) -> bool:
    """True for a provider that publishes this platform."""
    return platform in SERVES.get(backend, ())


def _canonicalize_accounts_raw(raw: Object) -> None:
    """Write the handles of the raw rows as `canonical_handle` does."""
    for a in objects(raw["accounts"]):
        if isinstance(a.get("handle"), str):
            a["handle"] = canonical_handle(a["handle"])


def _normalize_row_backends(row: Object, i: int, skipped: list[str]) -> None:
    """Bring the provider names of a row into their written form, since the file is edited by hand too. A name that is
    no provider's is dropped and `validate` tells it: the channel is then not connected, and nothing goes to a wrong
    place."""
    bk = row.get("backends")
    if not is_object(bk):
        return  # anything else is no shape of a row: `Account` refuses it
    cleaned: dict[str, str] = {}
    for plat, val in bk.items():
        norm = str(val).strip().lower()
        if norm in SERVES:
            cleaned[plat] = norm
        else:
            skipped.append(
                f"row {i}: backend {plat}={val!r} unknown (valid: {', '.join(sorted(SERVES))}) — channel skipped"
            )
    row["backends"] = cleaned


class Account(BaseModel):
    handle: str
    account_id: str = ""  # for every platform without an id of its own in `integrations`
    platforms: list[Platform] = Field(default_factory=list)
    status: AccountStatus = AccountStatus.planned
    persona: str | None = None  # how it sounds: the voice of its persona once loaded, else a text of its own
    persona_id: str | None = None  # the persona it is linked to (personas.json)
    daily_window: tuple[int, int] | None = None  # the hours it posts in, on the operator's clock; None: all day
    # From the linked persona, put here when the file is loaded (`_hydrate_from_personas`); never stored on the row.
    content_focus: str | None = None
    cut_policy: list[str] = Field(default_factory=list)
    selection_scope: str | None = None
    intensity: str | None = None
    # The account's id at the provider, for each platform: {"instagram": "ig_1", "tiktok": "tk_9"}.
    integrations: dict[str, str] = Field(default_factory=dict)
    # The provider that publishes each platform, keyed by Platform.value (e.g. {"tiktok": "zernio"}), a name of
    # `SERVES`. A platform without one is not connected. integrations[platform] holds the id it has there.
    backends: dict[str, str] = Field(default_factory=dict)


class Surface(NamedTuple):
    account: str
    account_id: str
    platform: Platform


class Accounts:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.accounts: list[Account] = []
        # Rows that cannot be read are left out, since the file is edited by hand too and one of them must not stop the
        # other accounts. `validate` names them.
        self.skipped_rows: list[str] = []

    @classmethod
    def load(cls, cfg: Config) -> Accounts:
        a = cls(cfg)
        p = cfg.accounts_path
        if p.exists():
            raw, rows = load_raw_list(p, "accounts")  # a file that is not this shape is refused as a whole
            _canonicalize_accounts_raw(raw)  # in memory: the file keeps them until somebody writes it
            for i, x in enumerate(rows):
                if is_object(x):
                    _normalize_row_backends(x, i, a.skipped_rows)
                try:
                    a.accounts.append(Account.model_validate(x))
                except ValueError as e:
                    a.skipped_rows.append(f"row {i}: {_reason(e)}")
                    _log.warning("Accounts.load: skipped account row %s (%s)", i, _reason(e))
        _hydrate_from_personas(a, cfg)
        return a

    def active(self) -> list[Account]:
        return [a for a in self.accounts if a.status is AccountStatus.active]

    def resolve_account_id(self, handle: str, platform: Platform | None = None) -> str:
        """The account's id at the provider of this platform, or without `platform` the shared one. Raises KeyError for
        an unknown handle, and for an account without an id: a send would go to no account."""
        try:
            handle = validate_account_handle(handle)
        except ValueError as e:
            raise KeyError(handle) from e
        for a in self.accounts:
            if a.handle == handle:
                chosen = (a.integrations.get(platform.value) if platform else None) or a.account_id
                if not chosen:
                    where = platform.value if platform else "any platform"
                    raise KeyError(f"{handle} has no account_id for {where} (status={a.status.value})")
                return chosen
        raise KeyError(handle)

    def _stored_backend(self, handle: str, platform: Platform | None) -> str | None:
        """The provider that accounts.json names for this channel, or None."""
        try:
            handle = validate_account_handle(handle)
        except ValueError:
            return None
        for a in self.accounts:
            if a.handle == handle:
                return a.backends.get(platform.value) if platform else None
        return None

    def effective_provider(self, handle: str, platform: Platform | None = None) -> str | None:
        """The provider that publishes THIS (handle, platform) channel: the one accounts.json names for it (`backends`),
        and nothing else. None, and the publish layer SKIPS the post, when it names none or one that does not publish the
        platform: the channel is not connected (`not_connected_note`)."""
        stored = self._stored_backend(handle, platform)
        return stored if stored and platform and _serves(stored, platform) else None

    def non_active_row(self, handle: str) -> Account | None:
        """The row of an account that is not active. None for an active one, and for a handle without a row."""
        try:
            want = validate_account_handle(handle)
        except ValueError:
            return None
        for a in self.accounts:
            if a.handle == want:
                return None if a.status is AccountStatus.active else a
        return None

    def channel_provider_if_ready(self, handle: str, platform: Platform | None = None) -> str | None:
        """The provider that publishes this channel, when its key is there, and for YouTube the channel's own login too.
        Else None.

        A post is only claimed on such a channel (`post.run._claim`), and `reconcile`, which alone brings a post out
        of `submitting`, runs only while there is one (`is_live_backend`). Both ask here, so that no post is sent
        which nobody follows up."""
        prov = self.effective_provider(handle, platform)
        if not prov or not self.cfg.backend_has_creds(prov):
            return None
        return None if prov == "youtube" and not self._has_youtube_token(handle) else prov

    def _has_youtube_token(self, handle: str) -> bool:
        """Whether the keychain has the login of the YouTube channel that belongs to this handle."""
        try:
            channel_id = self.resolve_account_id(handle, Platform.youtube)
        except KeyError:
            return False
        return self.cfg.host.secret(youtube_token_key(channel_id)) is not None

    def live_ready_channels(self) -> list[tuple[str, str, str]]:
        """The channels of active accounts that can publish now, as (handle, platform, provider). Without one, Go live
        does not start."""
        return [
            (a.handle, p.value, prov)
            for a in self.active()
            for p in a.platforms
            if (prov := self.channel_provider_if_ready(a.handle, p))
        ]

    def validate(self) -> list[str]:
        """What is wrong with accounts.json, for the doctor and before Go live. A channel with neither a provider nor an
        id is no problem: it is not connected (`not_connected_note`). One with only one of the two is: it looks
        connected and publishes nothing."""
        problems: list[str] = []
        problems.extend(
            f"accounts.json {s} — malformed, skipped (fix the row in the Studio Go-Live tab or accounts.json)"
            for s in self.skipped_rows
        )
        for a in self.active():
            try:
                validate_account_handle(a.handle)
            except ValueError as e:
                problems.append(f"active account {a.handle!r}: {e}")
            if not a.platforms:
                problems.append(f"active account {a.handle} has no platforms")
            for p in a.platforms:
                has_integ = bool(a.integrations.get(p.value))
                has_backend = bool(a.backends.get(p.value))
                if has_integ and not has_backend:
                    problems.append(
                        f"{a.handle}/{p.value}: integration id set without a backend — "
                        f"set backends.{p.value} or clear integrations.{p.value}: nothing publishes this channel"
                    )
                elif has_backend and not has_integ:
                    problems.append(
                        f"{a.handle}/{p.value}: backend set without an integration id — "
                        f"set integrations.{p.value} or clear backends.{p.value}: the backend has no id to publish to"
                    )
        seen: set[str] = set()
        for a in self.accounts:
            if a.handle in seen:
                problems.append(f"duplicate handle {a.handle} (handles must be unique)")
            seen.add(a.handle)
        if self.cfg.settings.FANOPS_ACCOUNT_CASTING and any((a.persona_id or a.persona) for a in self.active()):
            problems.extend(
                f"{a.handle}: no persona linked — per-account hooks/cuts need a persona"
                for a in self.active()
                if not ((a.persona_id or "").strip() or (a.persona or "").strip())
            )
        return problems

    def surfaces(self) -> list[Surface]:
        return [
            Surface(a.handle, a.integrations.get(p.value) or a.account_id, p)
            for a in self.active()
            for p in a.platforms
        ]


def _persona_for_account(acc: Account, reg: Personas) -> Persona | None:
    """The persona that the account is linked to, else the one whose voice is exactly the account's own text."""
    pid = (acc.persona_id or "").strip()
    if pid:
        per = reg.get(pid)
        if per is not None:
            return per
    voice = (acc.persona or "").strip()
    if voice:
        return next((p for p in reg.all() if p.voice.strip() == voice), None)
    return None


def _hydrate_from_personas(accts: Accounts, cfg: Config) -> None:
    """Give each account the fields of its persona, so an edit there counts from the next load. An account with neither a
    link nor a persona of the same voice keeps its own text. A broken personas.json raises (`Personas.load`)."""
    reg = Personas.load(cfg)
    for acc in accts.accounts:
        per = _persona_for_account(acc, reg)
        if per is None:
            continue
        if per.voice:
            acc.persona = per.voice
        acc.content_focus = per.content_focus
        acc.cut_policy = list(per.cut_policy)
        acc.selection_scope = per.selection_scope
        acc.intensity = per.intensity


def link_persona(cfg: Config, handle: str, persona_id: str) -> str:
    """Link an account to a persona, or take the link away with an empty `persona_id`: then its own text counts again.
    Raises KeyError for an unknown handle. That the persona exists is for the caller to check."""
    handle = validate_account_handle(handle)
    pid = (persona_id or "").strip()
    p = cfg.accounts_path
    with _accounts_txn(cfg):
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in objects(accounts):
            if a.get("handle") == handle:
                a["persona_id"] = pid or None
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


def load_accounts_safe(cfg: Config) -> tuple[Accounts, str | None]:
    """The accounts, or none of them and the reason when accounts.json cannot be read. For whoever only reads: the pass
    stops at such a file and says so."""
    try:
        return Accounts.load(cfg), None
    except CONTROL_FILE_ERRORS as e:
        _log.warning("load_accounts_safe: accounts.json unreadable (%s); using empty registry", str(e)[:160])
        return Accounts(cfg), str(e)[:160]


def _load_raw_accounts(p: Path) -> tuple[Object, list[Any]]:
    """The raw rows, for a writer. A linked account's own persona text is read by nothing, so it is left out."""
    raw, accounts = load_raw_list(p, "accounts")
    for a in objects(accounts):
        if a.get("persona_id"):
            a.pop("persona", None)
    return raw, accounts


def _accounts_txn(cfg: Config) -> AbstractContextManager[None]:
    """Hold the file's lock from before the reading (`_load_raw_accounts`) until after the writing."""
    return file_lock(cfg, cfg.accounts_lock_path)


def write_integration(cfg: Config, handle: str, platform: str, integration_id: str | int) -> str:
    """Give a channel its id at the provider. Every row of the handle gets it, and nothing else in the file changes.
    Raises KeyError for an unknown handle and ValueError for an unknown platform."""
    handle = validate_account_handle(handle)
    platform = str(platform)  # `Platform.tiktok` too is stored as the word
    if platform not in {pf.value for pf in Platform}:
        raise ValueError(f"unknown platform: {platform!r}")
    p = cfg.accounts_path
    with _accounts_txn(cfg):
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in objects(accounts):  # every row: a handle may stand twice in the file
            if a.get("handle") == handle:
                a["integrations"] = {**as_object(a.get("integrations")), platform: str(integration_id)}
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


YOUTUBE_CONNECT = "fanops youtube connect"


def not_connected_note(handle: str, platform: str) -> str:
    """What to do about a channel that nothing publishes, in the same words wherever it is said."""
    if platform == Platform.youtube:
        return f"not connected: YouTube publishes through the YouTube API — run `{YOUTUBE_CONNECT} {handle}`"
    return "not connected: connect the account in Zernio, then Go-Live → Discover → Adopt"


def set_backend(cfg: Config, handle: str, platform: str, backend: str) -> str:
    """Give a channel its provider, or take it away with an empty one: then nothing publishes the channel. Its id stays.
    Raises KeyError for an unknown handle, and ValueError for an unknown platform or provider, and for a platform
    that the account does not have."""
    handle = validate_account_handle(handle)
    platform = str(platform)  # `Platform.tiktok` too is stored as the word
    if platform not in {pf.value for pf in Platform}:
        raise ValueError(f"unknown platform: {platform!r}")
    backend = (backend or "").strip().lower()
    clearing = not backend
    if not clearing and backend not in SERVES:
        raise ValueError(f"unknown backend: {backend!r} (valid: {', '.join(sorted(SERVES))})")
    if not clearing and not _serves(backend, platform):
        raise ValueError(f"{backend} does not publish {platform}")
    p = cfg.accounts_path
    with _accounts_txn(cfg):
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in objects(accounts):
            if a.get("handle") == handle:
                if not clearing and platform not in (a.get("platforms") or []):
                    raise ValueError(f"{handle} does not carry {platform!r} — add the platform first")
                others = {on: name for on, name in as_object(a.get("backends")).items() if on != platform}
                a["backends"] = others if clearing else {**others, platform: backend}
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


def ensure_channel(cfg: Config, handle: str, platform: str) -> bool:
    """Make sure that the account has this platform, for Adopt: a new handle gets an active row, and a known one gets
    the platform. Its provider and its id come afterwards. Returns whether the file changed. Raises ValueError for an
    empty handle or an unknown platform."""
    handle = validate_account_handle(handle)
    platform = str(platform)  # `Platform.tiktok` too is stored as the word
    if platform not in {pf.value for pf in Platform}:
        raise ValueError(f"unknown platform: {platform!r}")
    p = cfg.accounts_path
    with _accounts_txn(cfg):
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = changed = False
        for a in objects(accounts):
            if a.get("handle") == handle:
                found = True
                plats: list[str] = a.get("platforms") or []
                if platform not in plats:
                    a["platforms"] = [*plats, platform]
                    changed = True
        if not found:
            accounts.append(
                {
                    "handle": handle,
                    "account_id": "",
                    "platforms": [platform],
                    "status": "active",
                    "persona": "",
                    "integrations": {},
                }
            )
            changed = True
        if changed:
            write_json_atomic(p, raw)
        return changed


def set_status(cfg: Config, handle: str, status: str) -> str:
    """Change an account's status. It writes the file alone: the next pass returns the approved posts of an account at
    rest (`settle_accounts`). Raises KeyError for an unknown handle and ValueError for an unknown status."""
    handle = validate_account_handle(handle)
    status = str(status)  # `AccountStatus.active` too is stored as the word
    if status not in {s.value for s in AccountStatus}:
        raise ValueError(f"unknown status: {status!r}")
    p = cfg.accounts_path
    with _accounts_txn(cfg):
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in objects(accounts):  # every row: of a handle that stands twice in the file no copy may stay active
            if a.get("handle") == handle:
                a["status"] = status
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


def settle_accounts(cfg: Config) -> None:
    """An account at rest holds no approved posts: they go back to Review, without their slots. Its status is read here,
    before anything is sent, because accounts.json is also changed in an editor. An account without a row does not rest."""
    accounts = Accounts.load(cfg)
    queued = {p.account for p in Ledger.load(cfg).posts_in_state(PostState.queued)}
    resting = {handle: row.status.value for handle in sorted(queued) if (row := accounts.non_active_row(handle))}
    if not resting:
        return
    with Ledger.transaction(cfg) as led:
        returned = {handle: led.unapprove_queued_for_account(handle) for handle in resting}
    for handle, n in returned.items():
        get_logger(cfg)("accounts", handle, "posts_returned", status=resting[handle], posts=n)


def effective_publish_mode(cfg: Config) -> str:
    """What is publishing, for every status display and message: 'off' while publishing is off, else the providers of the
    active channels that can publish (`live_ready_channels`), 'live' when none can yet, 'unknown' when accounts.json cannot
    be read."""
    if not cfg.settings.FANOPS_LIVE:
        return "off"
    accounts, err = load_accounts_safe(cfg)
    if err:
        return "unknown"
    return ", ".join(sorted({provider for _, _, provider in accounts.live_ready_channels()})) or "live"


def live_route_exists(cfg: Config) -> bool:
    """Can at least one active channel publish: a provider that serves it, with its key? While publishing is on and this is
    False, nothing goes out (`health.half_live_state`). An accounts.json that cannot be read proves no route."""
    return bool(load_accounts_safe(cfg)[0].live_ready_channels())


def is_live_backend(cfg: Config) -> bool:
    """Publishing is on and a channel can publish: the condition for the reconcile and learning passes."""
    return cfg.settings.FANOPS_LIVE and live_route_exists(cfg)


def account_window(cfg: Config, handle: str) -> tuple[int, int] | None:
    """The hours in which this account posts, (open, close) on the operator's clock. None: all day, also for an account that
    accounts.json does not have."""
    rows = {a.handle: a.daily_window for a in Accounts.load(cfg).accounts}
    return rows.get(canonical_handle(handle))
