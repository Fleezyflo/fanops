"""What the Go Live page does: replace the Zernio key, find and adopt the channels connected in Zernio, let an account rest
or work again, pause everything, and turn publishing on.

Two rules. A setting is written to its file and to `cfg.env`, because this Studio reads the file only when it starts
(`_dual_write`). And `go_live` is the only one that sets FANOPS_LIVE=1, never without the operator's yes."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import NamedTuple

from fanops.accounts import (
    YOUTUBE_CONNECT,
    Accounts,
    ensure_channel,
    load_accounts_safe,
    set_backend,
    set_status,
    write_integration,
)
from fanops.caption_compose import send_hold
from fanops.config import Config
from fanops.envfile import set_env_var, unset_env_var
from fanops.errors import CONTROL_FILE_ERRORS, CONTROL_WRITE_ERRORS, ControlFileError, ZernioAuthError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Platform, Post, PostState, validate_account_handle
from fanops.pipeline_run import paused, set_paused
from fanops.post import zernio
from fanops.post.providers import PROVIDERS
from fanops.post.zernio import ZERNIO_ERRORS
from fanops.secret_provider import SECRET_KEYS
from fanops.settings import OPERATOR_FLAGS
from fanops.studio.actions_common import ActionResult
from fanops.tag_line import load_reads
from fanops.timeutil import is_due_or_past


def _dual_write(cfg: Config, key: str, value: str) -> str | None:
    """Persist KEY=value durably AND set it in `cfg.env`, for this process. Non-secret keys land in .env
    (atomic set_env_var); the operator secrets land in the OS keyring ONLY (MOL-360) — never
    plaintext .env. Returns None on success, or an error string if the durable write failed — the
    caller surfaces it as a clean ActionResult so the Go-Live tab never 500s. On failure `cfg.env`
    is left UNTOUCHED (never reflect a change that won't persist)."""
    if key in SECRET_KEYS:
        try:
            cfg.host.set_secret(key, value)
        except (OSError, ValueError) as exc:
            return str(exc)[:160]
        try:
            unset_env_var(cfg, key)  # scrub any legacy plaintext secret
        except OSError as exc:
            return f"could not scrub legacy {key} from .env: {str(exc)[:140]}"
    else:
        try:
            set_env_var(cfg, key, value)
        except (OSError, ValueError) as exc:
            return f"could not write {key} to .env: {str(exc)[:140]}"
    cfg.env[key] = value
    return None


def set_zernio_config(cfg: Config, key: str) -> ActionResult:
    """Store a new Zernio key, after Zernio took it. One it refuses, or cannot be asked about, changes nothing. The key
    itself is never returned or logged."""
    key = (key or "").strip()
    if not key:
        return ActionResult(ok=False, error="enter your Zernio API key (Settings > API Keys).")
    try:
        reachable = zernio.zernio_check_auth(cfg, key)
    except ZernioAuthError as exc:  # its message never holds the key
        return ActionResult(ok=False, error=f"This key was not stored: {exc}")
    if not reachable:
        return ActionResult(ok=False, error="This key was not stored: Zernio could not be reached. Try again.")
    if err := _dual_write(cfg, "ZERNIO_API_KEY", key):
        return ActionResult(ok=False, error=err)
    return ActionResult(ok=True, detail={"key_stored": True}, ids=("ZERNIO_API_KEY",))


def set_flag(cfg: Config, key: str, on: bool) -> ActionResult:
    """Dual-write ONE registered operator flag. Which keys are toggleable is `settings.OPERATOR_FLAGS`; an unregistered
    key is refused and NOTHING is written. FANOPS_LIVE is not among them, because go_live is its only setter."""
    if key not in OPERATOR_FLAGS:
        return ActionResult(ok=False, error=f"{key} is not an operator-settable flag")
    if err := _dual_write(cfg, key, "1" if on else "0"):
        return ActionResult(ok=False, error=err)
    return ActionResult(ok=True, detail={key.removeprefix("FANOPS_").lower(): bool(on)}, ids=(key,))


def set_learn_amplify(cfg: Config, on: bool) -> ActionResult:
    """Toggle learn-pass AMPLIFY (FANOPS_LEARN_AMPLIFY) — a metric WINNER re-opens a moment request on its
    source, minting NEW moments/clips/posts unattended. This flag is the whole gate. Default OFF."""
    return set_flag(cfg, "FANOPS_LEARN_AMPLIFY", on)


def set_pipeline_paused(cfg: Config, on: bool) -> ActionResult:
    """The operator's brake: while the file 00_control/paused exists, the pump does nothing and nothing is sent."""
    try:
        set_paused(cfg, on)
    except OSError as exc:
        return ActionResult(ok=False, error=f"could not write the pause marker: {str(exc)[:140]}")
    return ActionResult(ok=True, detail={"paused": paused(cfg)})


class DiscoveredChannel(NamedTuple):
    """One channel that Zernio holds, proposed for adoption. `match` is the account it belongs to, by its id or by exactly
    this handle, else None: a new account. `already_mapped`: that account publishes through this very channel."""

    provider: str
    id: str
    name: str
    platform: str
    suggested_handle: str
    match: str | None
    already_mapped: bool


def _norm_handle(name: str) -> str:
    """The handle proposed for a channel: its name in lower case, letters and digits only. A name without any becomes
    'channel', and the operator writes a better one before adopting."""
    handle = re.sub(r"[^a-z0-9]", "", (name or "").lower()) or "channel"
    try:
        return validate_account_handle(handle)
    except ValueError:
        return handle


def _match_channel(accts: Accounts, cid: str, platform: str, suggested: str) -> tuple[str | None, bool]:
    """(the account of a channel, whether it is adopted). The channel's id on this platform decides, then exactly the same
    handle, else (None, False): a new account. Two accounts are never merged on a guess. A channel with an id and no
    provider is not adopted: adopting it again repairs it."""
    for a in accts.accounts:
        if a.integrations.get(platform) == cid:
            return a.handle, bool(a.backends.get(platform))
    for a in accts.accounts:
        if _norm_handle(a.handle) == suggested:
            return a.handle, False
    return None, False


def discover_channels(cfg: Config) -> ActionResult:
    """List what is connected in Zernio, each channel with the account it belongs to. It writes nothing. A list that could
    not be read is a note on the page."""
    if not cfg.zernio_api_key:
        return ActionResult(ok=False, error="connect Zernio first to discover channels.")
    accts, _ = load_accounts_safe(cfg)  # a file that cannot be read gives no matches; the readiness rows name it
    try:
        remote = zernio.zernio_list_accounts(cfg)
    except ZERNIO_ERRORS as exc:
        get_logger(cfg)("golive", "zernio", "discover_list_failed", err=str(exc)[:120])
        return ActionResult(ok=False, error=f"zernio: could not list channels ({str(exc)[:120]})")
    channels: list[DiscoveredChannel] = []
    notes: list[str] = []
    for r in remote:
        if r.platform not in PROVIDERS["zernio"].platforms:
            why = (
                f"YouTube connects with `{YOUTUBE_CONNECT} <handle>`"
                if r.platform == Platform.youtube.value
                else f"unsupported platform {r.platform!r}"
            )
            notes.append(f"zernio: skipped {r.name} — {why}")
            continue
        suggested = _norm_handle(r.name)
        match, mapped = _match_channel(accts, r.id, r.platform, suggested)
        channels.append(DiscoveredChannel("zernio", r.id, r.name, r.platform, suggested, match, mapped))
    return ActionResult(ok=True, detail={"channels": channels, "notes": notes})


def adopt_channel(cfg: Config, channel: Mapping[str, str], confirmed: bool = False) -> ActionResult:
    """Make a channel that `discover_channels` found one that FanOps publishes: its account (a new one is active at once),
    its id and its provider. Without the operator's yes nothing is written. `channel` is {provider, id, platform, handle}."""
    if not confirmed:
        return ActionResult(
            ok=False, error="FanOps publishes to the REAL account of an adopted channel — confirm it first."
        )
    handle, platform, provider, cid = ((channel.get(k) or "").strip() for k in ("handle", "platform", "provider", "id"))
    if not (handle and cid and provider in PROVIDERS and platform in PROVIDERS[provider].platforms):
        return ActionResult(ok=False, error="nothing to adopt: a channel needs a handle, an id and a platform.")
    log = get_logger(cfg)
    name = f"{handle}/{platform}"
    try:
        ensure_channel(cfg, handle, platform)
        write_integration(cfg, handle, platform, cid)
        set_backend(cfg, handle, platform, provider)
    except (*CONTROL_WRITE_ERRORS, KeyError, ValueError) as exc:
        log("golive", name, "adopt_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not adopt {name}: {str(exc)[:160]}")
    log("golive", name, "adopted", provider=provider)
    return ActionResult(ok=True, detail={"adopted": name}, ids=(name,))


def _set_account_status(cfg: Config, handle: str, status: str, done: str) -> ActionResult:
    handle = (handle or "").strip()
    if not handle:
        return ActionResult(ok=False, error="no account selected")
    try:
        set_status(cfg, handle, status)
    except KeyError:
        return ActionResult(ok=False, error=f"no such account: {handle}")
    except (*CONTROL_WRITE_ERRORS, ValueError) as exc:
        get_logger(cfg)("golive", handle, "status_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not change {handle}: {str(exc)[:160]}")
    return ActionResult(ok=True, detail={done: handle}, ids=(handle,))


def demote_account(cfg: Config, handle: str) -> ActionResult:
    """Let an account rest: nothing is made for it or sent, and the next pass returns its approved posts to Review."""
    return _set_account_status(cfg, handle, "planned", "demoted")


def promote_account(cfg: Config, handle: str) -> ActionResult:
    """Let an account that rests work again."""
    return _set_account_status(cfg, handle, "active", "promoted")


def go_live(cfg: Config, confirmed: bool = False, *, now: datetime | None = None) -> ActionResult:
    """Turn publishing on for every channel (FANOPS_LIVE=1); the only setter of that switch. Refused, in this order: an
    accounts.json with a problem, no channel that can publish, approved posts whose time has passed (the first pass would
    send them all at once), and no explicit yes. A refusal leaves everything as it was."""
    log = get_logger(cfg)
    try:
        accounts = Accounts.load(cfg)
        problems = accounts.validate()
    except CONTROL_FILE_ERRORS as exc:
        log("go_live", "-", "accounts_load_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"accounts.json: {str(exc)[:160]}")
    if problems:
        return ActionResult(ok=False, error="not ready — accounts.json: " + "; ".join(problems))
    ready = accounts.live_ready_channels()
    if not ready:
        return ActionResult(ok=False, error="not ready — no active channel can publish. Discover and adopt one first.")
    now = now or cfg.host.now()
    try:
        led = Ledger.load(cfg)
    except ControlFileError as exc:
        log("go_live", "-", "past_due_gate_load_failed", err=str(exc)[:160])
        return ActionResult(
            ok=False, error=f"not ready — ledger unreadable: {str(exc)[:160]}. Run `fanops doctor` first."
        )

    def overdue(post: Post) -> bool:
        return (
            is_due_or_past(post.scheduled_time, now)
            and led.can_promote(post)
            and accounts.non_active_row(post.account) is None
        )

    # A post that is held does not go out. A tag file that cannot be read raises, so the switch stays off.
    due = [post for post in led.posts_in_state(PostState.queued) if overdue(post)]
    reads = load_reads(cfg) if due else None
    if n := sum(1 for post in due if send_hold(cfg, led, post, reads=reads, now=now) is None):
        return ActionResult(
            ok=False,
            error=(
                f"not ready — {n} queued post(s) are past-due, and the first pass would send them all at once. "
                f"Press Re-spread on the Schedule page, then try again."
            ),
        )
    if not confirmed:
        return ActionResult(ok=False, error="GO LIVE publishes to REAL accounts — confirm it, then it is done.")
    if err := _dual_write(cfg, "FANOPS_LIVE", "1"):
        return ActionResult(ok=False, error=err)
    log("golive", "-", "live", channels=len(ready))
    return ActionResult(ok=True, detail={"live": True, "ready": len(ready)}, ids=("FANOPS_LIVE",))
