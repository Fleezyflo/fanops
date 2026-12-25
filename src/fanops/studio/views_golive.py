"""What the Go Live page shows: per channel one sentence and at most one button, whether anything goes out, and the pump."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from fanops.accounts import Account, Accounts, AccountStatus, load_accounts_safe, not_connected_note
from fanops.config import Config
from fanops.doctor import build_health_report
from fanops.errors import CONTROL_FILE_ERRORS
from fanops.health import HealthReport, PumpState, half_live_state, pump_state
from fanops.log import get_logger
from fanops.models import Platform
from fanops.pipeline_run import paused
from fanops.studio.golive import DiscoveredChannel


@dataclass
class GoLiveChannel:
    platform: str
    integration_id: str  # effective current id: the per-platform integrations[platform], else the
    # shared account_id fallback, else "" (unmapped). NEVER a secret.
    backend: str = (
        ""  # the backend accounts.json names for this channel (e.g. "zernio"). "" == none: nothing publishes it.
    )


@dataclass
class GoLiveAccount:
    handle: str
    persona: str | None
    channels: list[GoLiveChannel]  # one per platform this handle posts to
    persona_id: str | None = None  # the linked Persona record's id, None when there is none


@dataclass(frozen=True)
class ChannelStep:
    """One channel: a sentence that says where it stands or what comes next, and the one button for that."""

    handle: str
    platform: str
    says: str
    button: str = ""  # discover, adopt, persona, live, rest or promote; "" where the next step is not in the Studio
    found: DiscoveredChannel | None = None  # what "adopt" adopts


@dataclass(frozen=True)
class GoLiveStatus:
    channels: list[ChannelStep]
    is_live: bool
    half_live_hint: str  # publishing is on and no channel can publish: what to do about it; else ""
    paused: bool
    zernio_key_set: bool  # never the key itself
    pump: PumpState
    learn_amplify: bool  # FANOPS_LEARN_AMPLIFY — learn-pass winner mints new moments/clips/posts


def golive_accounts(cfg: Config) -> list[GoLiveAccount]:
    """The active accounts with their channels, for Home. An accounts.json that cannot be read gives none, and is logged;
    the readiness rows name it."""
    try:
        return [
            GoLiveAccount(
                handle=a.handle,
                persona=a.persona,
                persona_id=a.persona_id,
                channels=[
                    GoLiveChannel(
                        platform=p.value,
                        integration_id=a.integrations.get(p.value) or a.account_id or "",
                        backend=a.backends.get(p.value) or "",
                    )
                    for p in a.platforms
                ],
            )
            for a in Accounts.load(cfg).active()
        ]
    except CONTROL_FILE_ERRORS as exc:
        get_logger(cfg)("golive", "-", "accounts_error", err=str(exc)[:160])
        return []


def channel_steps(cfg: Config, found: Sequence[DiscoveredChannel] = ()) -> list[ChannelStep]:
    """One row per channel of every account, then one per channel that Zernio holds and no account has."""
    accounts, _ = load_accounts_safe(cfg)  # the readiness rows name a file that cannot be read
    waiting = [c for c in found if not c.already_mapped]
    steps = []
    for account in accounts.accounts:
        for platform in account.platforms:
            adoptable = next((c for c in waiting if (c.match, c.platform) == (account.handle, platform)), None)
            if adoptable and account.status is AccountStatus.active:
                says, button = "Connected in Zernio. Adopt it, and its approved posts go out there.", "adopt"
                waiting.remove(adoptable)
            else:
                says, button = _step(cfg, accounts, account, platform)
            steps.append(
                ChannelStep(account.handle, platform.value, says, button, adoptable if button == "adopt" else None)
            )
    says = "Connected in Zernio, and not in FanOps yet. Adopt it to make posts for it."
    return steps + [ChannelStep(c.match or c.suggested_handle, c.platform, says, "adopt", c) for c in waiting]


def _step(cfg: Config, accounts: Accounts, account: Account, platform: Platform) -> tuple[str, str]:
    """Where a channel stands that Discover did not find, or was not asked for: the sentence and its button."""
    if account.status is AccountStatus.retired:
        return "Retired. Nothing is made for it and nothing goes out.", ""
    if account.status is AccountStatus.planned:
        return "At rest. Nothing is made for it and nothing goes out.", "promote"
    if accounts.channel_provider_if_ready(account.handle, platform) is None:
        if platform is not Platform.youtube and cfg.zernio_api_key is None:
            return "Zernio has no key yet. Enter it below.", ""
        note = not_connected_note(account.handle, platform)
        return f"{note[0].upper()}{note[1:]}.", "" if platform is Platform.youtube else "discover"
    if cfg.account_casting and not (account.persona_id or account.persona):
        return "It has no persona, so no moment is picked for it.", "persona"
    if not cfg.is_live:
        return "Ready. Publishing is off for every channel.", "live"
    if paused(cfg):
        return "Ready. Nothing goes out while everything is paused.", "rest"
    return "On. Its approved posts go out by themselves.", "rest"


def golive_readiness(cfg: Config) -> HealthReport:
    """The Readiness section: the health report. Its probes ask Zernio, Meta and the claude CLI, so the section loads itself
    after the page opens; `golive_status` never waits for them."""
    return build_health_report(cfg)


def golive_status(cfg: Config, found: Sequence[DiscoveredChannel] = ()) -> GoLiveStatus:
    """The page, from local state and from what Discover `found`."""
    cfg.read_env_file()  # a key pasted into .env shows here without a restart
    return GoLiveStatus(
        channels=channel_steps(cfg, found),
        is_live=cfg.is_live,
        half_live_hint=half_live_state(cfg).hint,
        paused=paused(cfg),
        zernio_key_set=cfg.zernio_api_key is not None,
        pump=pump_state(cfg),
        learn_amplify=cfg.learn_amplify,
    )
