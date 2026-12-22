"""Go-Live / onboarding read-models for the Studio: per-channel account rows, readiness matrix,
onboarding cards, and the full GoLiveStatus tab projection. Pure (no HTTP/Flask). Lazy-imports
_publish_mode_label and daemon_health from the views facade to avoid circular imports."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC

from dotenv import load_dotenv

from fanops.accounts import RETIRED_ROUTE_FIX, YOUTUBE_CONNECT, Accounts, retired_route_note, youtube_connect_note
from fanops.config import _RETIRED_BACKENDS, Config
from fanops.errors import CONTROL_FILE_ERRORS
from fanops.health_model import HEALTH_ERRORS
from fanops.models import Platform


@dataclass
class GoLiveChannel:
    platform: str
    integration_id: str  # effective current id: the per-platform integrations[platform], else the
    # shared account_id fallback, else "" (unmapped). NEVER a secret.
    backend: str = ""  # Zernio slice 4: the per-(handle, platform) backend OVERRIDE (e.g. "zernio");
    # "" == no override -> the global FANOPS_POSTER. Surfaced so the operator sees
    # WHICH scheduler each channel publishes through (a retired one included).


@dataclass
class ChannelReadiness:
    handle: str
    platform: str
    backend: str  # effective_provider resolved, "" if none
    mapped: bool
    creds: bool  # channel_provider_if_ready — publish creds NOT Meta; for YouTube, connected
    persona: bool  # persona_id or inline persona (account-level)
    window: bool  # Config.account_window / daily_window: True iff 24h-open or operator-local hour is inside
    ready: bool  # MUST agree with go_live
    first_blocker: str  # earliest failing check as action phrase; "" when ready


@dataclass
class GoLiveAccount:
    handle: str
    persona: str | None
    channels: list[GoLiveChannel]  # one per platform this handle posts to
    persona_id: str | None = None  # S8: the linked first-class Persona record id (Account.persona_id) — None
    # when the account uses only inline text. Drives the linked/no-persona badge.


@dataclass
class GoLiveStatus:
    mode: str
    is_live: bool
    accounts: list[GoLiveAccount]
    zernio_key_set: bool = False  # Zernio slice 4: BOOL only — ZERNIO_API_KEY present (connect-block state)
    learning_validated: bool = False  # cutover.json metrics_confirmed — a real live metric unfroze the loop
    account_casting: bool = (
        False  # per-account moment casting ON (FANOPS_ACCOUNT_CASTING) — distinct moment sets per account
    )
    clip_profile: str = "talk"  # clip-length band (FANOPS_CLIP_PROFILE): talk 12-22s / song 18-35s
    llm_cli_binary: str = "claude"  # claude is the only CLI
    daemon: dict | None = None  # launchd pipeline-driver health (verdict/loaded/interval), None off-darwin
    paused: bool = False  # 00_control/paused — the operator brake on the unattended pump
    demoted: list = field(
        default_factory=list
    )  # Phase 3: planned/demoted accounts (promotable) — golive_accounts lists only active()
    # Phase 6: A/B learning-loop INTENT flags (default OFF). For the variant_* three, ON sets intent only —
    # their apply paths stay learning_validated-frozen (that gate auto-stamps on real metrics). The two
    # learn_* flags below carry NO such freeze: each is the whole gate on its learn-pass actuator.
    variant_learning: bool = False  # FANOPS_VARIANT_LEARNING — the loop master switch
    variant_amplify: bool = False  # FANOPS_VARIANT_AMPLIFY — a sustained winner auto-amplifies its source
    learn_amplify: bool = False  # FANOPS_LEARN_AMPLIFY — learn-pass winner mints new moments/clips/posts
    learn_retire: bool = False  # FANOPS_LEARN_RETIRE — learn-pass loser suppresses its clip/moment/unshipped posts
    variant_ucb: bool = False  # FANOPS_VARIANT_UCB — deterministic UCB1 explore/exploit rank
    variant_transfer: bool = False  # FANOPS_VARIANT_TRANSFER — seed a cold account from proven donors
    setup_state: str = "NOT_CONFIGURED"  # MOL-302: derived setup position (never persisted)
    setup_next: str = ""  # next operator action for the current setup_state
    half_live: bool = False  # D15/MOL-297: LIVE flag set but nothing routes live — warn, never solid-green LIVE
    half_live_hint: str = ""  # operator-facing explanation (names the ignored FANOPS_POSTER value)
    channels: list[ChannelReadiness] = field(default_factory=list)  # S04: per-(handle×platform) readiness matrix
    next_blocker: str = ""  # earliest first_blocker across channels; connect-first when none
    account_cards: list[AccountOnboardingCard] = field(default_factory=list)  # U12: account-centric onboarding
    # cards — a display-only RE-PROJECTION of `channels` grouped by handle
    # (+ demoted). NEVER recomputes readiness; the template renders these.


@dataclass
class AccountOnboardingCard:
    """U12: one card per handle (active or demoted) for account-centric onboarding — a pure DISPLAY projection
    of channel_readiness re-grouped by account, so onboarding one account never means hopping stations. It
    NEVER recomputes readiness: `channels` is the subset of channel_readiness for this handle, `next_blocker`
    is that handle's WORST channel first_blocker (same _blocker_priority order the fleet next_blocker uses),
    `next_anchor` deep-links the CTA to the existing form that clears it."""

    account: GoLiveAccount  # active or demoted (the header + persona chip source)
    channels: list[ChannelReadiness]  # subset of channel_readiness for this handle ([] for a demoted account)
    next_blocker: str  # worst-channel first_blocker (fleet order), "" when the account is ready
    next_anchor: str  # in-page fragment id the single CTA deep-links to ("" when ready)


def golive_accounts(cfg: Config) -> list[GoLiveAccount]:
    """The active accounts as a per-channel read-model, SHARED by golive_status + home_status so the two
    surfaces never drift on what "connected" means. One GoLiveChannel per platform; integration_id is the
    effective per-platform id (integrations[platform] -> account_id fallback -> "" unmapped). Fail-open: a
    malformed accounts.json logs accounts_error and degrades to [] (the surface never 500s). NO secret."""
    try:
        return [
            GoLiveAccount(
                handle=a.handle,
                persona=a.persona,
                persona_id=getattr(a, "persona_id", None),  # S8: the linked first-class Persona (badge), additive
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
        from fanops.log import get_logger  # ECC fix #5: a disk/parse error was invisible

        get_logger(cfg)("golive", "-", "accounts_error", err=str(exc)[:160])
        return []  # malformed accounts.json — doctor's readiness check names it


def golive_demoted_accounts(cfg: Config) -> list:
    """Phase 3: accounts that are not active (planned or warming) so Go-Live can render them with
    a Promote button — golive_accounts lists only active(), so a demote was a silent one-way door. Fail-open -> []
    on a malformed accounts.json (mirrors golive_accounts)."""
    try:
        return [
            GoLiveAccount(
                handle=a.handle,
                persona=a.persona,
                persona_id=getattr(a, "persona_id", None),  # S8: the linked first-class Persona (badge), additive
                channels=[
                    GoLiveChannel(
                        platform=p.value,
                        integration_id=a.integrations.get(p.value) or a.account_id or "",
                        backend=a.backends.get(p.value) or "",
                    )
                    for p in a.platforms
                ],
            )
            for a in Accounts.load(cfg).accounts
            if a.status.value in ("planned", "warming")
        ]
    except CONTROL_FILE_ERRORS as exc:
        from fanops.log import get_logger

        get_logger(cfg)("golive", "-", "accounts_error", err=str(exc)[:160])
        return []


def _window_open_now(cfg: Config, handle: str) -> bool:
    """True when `cfg.account_window(handle)` is 24h-open (None / degenerate) or the operator-local
    hour sits inside the [open, close) band (wrap-around overnight windows included)."""
    window = cfg.account_window(handle)
    if window is None:
        return True
    lo, hi = window
    if lo == hi:
        return True
    from datetime import datetime

    from fanops.timeutil import _operator_zone

    zone = _operator_zone(cfg) or UTC
    hour = datetime.now(zone).hour
    return lo <= hour < hi if lo < hi else hour >= lo or hour < hi


def _blocker_priority(msg: str) -> int:
    if msg == "connect Zernio first":
        return 0
    if msg == "map an integration id":
        return 1
    if msg == "route to a scheduler backend" or msg.endswith(RETIRED_ROUTE_FIX) or YOUTUBE_CONNECT in msg:
        return 2
    if msg == "link a persona":
        return 4
    return 99


def _channel_first_blocker(
    cfg: Config, *, platform: Platform, mapped: bool, has_integ: bool, has_backend: bool, persona_ok: bool
) -> str:
    if platform is not Platform.youtube and not cfg.zernio_api_key:
        return "connect Zernio first"
    if not mapped:
        return "map an integration id"
    if has_integ and not has_backend:
        return "route to a scheduler backend"
    if has_backend and not has_integ:
        return "map an integration id"
    if cfg.account_casting and not persona_ok:
        return "link a persona"
    return ""


def channel_readiness(cfg: Config) -> list[ChannelReadiness]:
    """S04: per-(handle×platform) readiness for the Go-Live matrix — mirrors go_live gates without mutating."""
    try:
        accounts = Accounts.load(cfg)
        live_ready = set(accounts.live_ready_channels())
    except CONTROL_FILE_ERRORS as exc:
        from fanops.log import get_logger

        get_logger(cfg)("golive", "-", "channel_readiness_error", err=str(exc)[:160])
        return []
    out: list[ChannelReadiness] = []
    for a in accounts.active():
        persona_ok = bool((a.persona_id or "").strip() or (a.persona or "").strip())
        for p in a.platforms:
            pv = p.value
            mapped = bool(a.integrations.get(pv) or a.account_id)
            has_integ = bool(a.integrations.get(pv))
            has_backend = bool(a.backends.get(pv))
            backend = accounts.effective_provider(a.handle, Platform(p)) or ""
            creds = accounts.channel_provider_if_ready(a.handle, p) is not None
            r2 = (has_integ and not has_backend) or (has_backend and not has_integ)
            in_live = (a.handle, pv, backend) in live_ready if backend else False
            ready = in_live and not r2 and (not cfg.account_casting or persona_ok)
            # A YouTube channel has one blocker, its connection. One routed to a retired backend resolves to no
            # provider; name it rather than read "ready".
            if p is Platform.youtube and not creds:
                blocker = youtube_connect_note(a.handle)
            elif a.backends.get(pv) in _RETIRED_BACKENDS:
                blocker = retired_route_note(a.handle, pv)
            else:
                blocker = _channel_first_blocker(
                    cfg,
                    platform=p,
                    mapped=mapped,
                    has_integ=has_integ,
                    has_backend=has_backend,
                    persona_ok=persona_ok,
                )
            if blocker:
                ready = False
            out.append(
                ChannelReadiness(
                    handle=a.handle,
                    platform=pv,
                    backend=backend,
                    mapped=mapped,
                    creds=creds,
                    persona=persona_ok,
                    window=_window_open_now(cfg, a.handle),
                    ready=ready,
                    first_blocker=blocker,
                )
            )
    return out


def _next_blocker(channels: list[ChannelReadiness]) -> str:
    if not channels:
        return "connect Zernio first"
    blockers = [c.first_blocker for c in channels if c.first_blocker]
    if not blockers:
        return ""
    return min(blockers, key=_blocker_priority)


def _card_worst_blocker(channels: list[ChannelReadiness]) -> str:
    """The WORST (highest-priority) first_blocker across ONE handle's channels — the card's single CTA. Uses the
    SAME _blocker_priority ordering the fleet _next_blocker uses (never a new order). "" when every channel is
    ready. An empty ladder (a demoted account has no channel_readiness rows) has no publish blocker -> ""."""
    blockers = [c.first_blocker for c in channels if c.first_blocker]
    return min(blockers, key=_blocker_priority) if blockers else ""


def _card_next_anchor(handle: str, blocker: str, channels: list[ChannelReadiness]) -> str:
    """Map a card's worst blocker to the in-page fragment id of the EXISTING form that clears it (NO new route).
    Matched on the exact strings _channel_first_blocker returns; the map/backend anchors point at the FIRST
    channel of this handle whose own first_blocker is that phrase (the deep-linked form id in the card body)."""
    if not blocker:
        return ""
    if blocker == "connect Zernio first":
        return "#golive-connect"
    if blocker.endswith(RETIRED_ROUTE_FIX):
        return "#golive-discover"
    if YOUTUBE_CONNECT in blocker:
        return "#youtube-connect"
    if blocker == "map an integration id":
        ch = next((c for c in channels if c.first_blocker == blocker), None)
        return f"#map-{handle}-{ch.platform}" if ch else "#golive-connect"
    if blocker == "route to a scheduler backend":
        ch = next((c for c in channels if c.first_blocker == blocker), None)
        return f"#backend-{handle}-{ch.platform}" if ch else "#golive-connect"
    if blocker == "link a persona":
        return f"#persona-{handle}"
    return "#golive-connect"


def onboarding_account_cards(cfg: Config) -> list[AccountOnboardingCard]:
    """U12: the account-centric onboarding read-model — one AccountOnboardingCard per handle (active first,
    then demoted). A pure DISPLAY projection: it RE-GROUPS channel_readiness(cfg) by handle (never a second
    readiness computation), picks that handle's worst-channel blocker as the single CTA (fleet order), maps it
    to the existing form's anchor, and attaches the display-only insights rows. Demoted accounts have no
    channel_readiness rows (only active() is projected) -> empty ladder + a promote CTA in the template."""
    chans = channel_readiness(cfg)
    by_handle: dict[str, list[ChannelReadiness]] = {}
    for c in chans:
        by_handle.setdefault(c.handle, []).append(c)
    cards: list[AccountOnboardingCard] = []
    for acct in golive_accounts(cfg):  # active accounts, in accounts.json order
        ladder = by_handle.get(acct.handle, [])
        blocker = _card_worst_blocker(ladder)
        cards.append(
            AccountOnboardingCard(
                account=acct,
                channels=ladder,
                next_blocker=blocker,
                next_anchor=_card_next_anchor(acct.handle, blocker, ladder),
            )
        )
    cards.extend(  # demoted (planned) accounts — promotable, empty ladder
        AccountOnboardingCard(account=acct, channels=[], next_blocker="", next_anchor="")
        for acct in golive_demoted_accounts(cfg)
    )
    return cards


def golive_readiness(cfg: Config) -> dict:
    """The Readiness section's rows: the health report's checks and notes. Its probes ask Zernio, Meta and the claude
    CLI, so the section loads itself after the page opens; `golive_status` never waits for them."""
    from fanops.health_model import build_health_report
    from fanops.health_projectors import project_golive_readiness

    try:
        return project_golive_readiness(build_health_report(cfg))
    except HEALTH_ERRORS as exc:  # invariant: the Go-Live tab must never 500 (ecc:python-review)
        from fanops.log import get_logger  # ECC fix #5: log why readiness is unavailable

        get_logger(cfg)("golive", "-", "doctor_error", err=str(exc)[:160])
        return {"checks": [], "notes": ["readiness check unavailable"]}


def golive_status(cfg: Config) -> GoLiveStatus:
    """Lock-free read-model for the Go-Live tab, from local state only: the publish mode (dryrun/live), whether
    Zernio is configured (zernio_key_set is a BOOL only, the key itself is never exposed), and the ACTIVE accounts
    to map. The health report is `golive_readiness`.

    Accounts are listed PER-CHANNEL: each active handle carries one GoLiveChannel per platform, because a
    handle's Instagram and TikTok are DIFFERENT scheduler integrations (M1). Each channel's integration_id is
    the effective current id — the per-platform integrations[platform], else the shared account_id
    fallback, else "" (unmapped). Tolerates a malformed accounts.json (falls back to an empty list) so the
    tab never 500s. Half-live is `half_live_state`, the one compute the doctor and the system strip share."""
    from fanops.health_projectors import half_live_state
    from fanops.studio import views as _views

    load_dotenv(cfg.root / ".env", override=True)  # a key pasted into .env shows here without a restart
    accts = golive_accounts(cfg)  # shared helper (single source of truth for the accounts read-model)
    half = half_live_state(cfg)
    from fanops.doctor import setup_next_action, setup_state
    from fanops.pipeline_run import paused as _paused
    from fanops.validation_gate import learning_validated

    chans = channel_readiness(cfg)
    return GoLiveStatus(
        mode=_views._publish_mode_label(cfg),  # provider-aware (M3); 'dryrun' when not live
        is_live=cfg.is_live,
        half_live=half.is_half_live,
        half_live_hint=half.hint,
        zernio_key_set=cfg.zernio_api_key is not None,  # Zernio slice 4: BOOL only (connect-block state)
        accounts=accts,
        channels=chans,
        next_blocker=_next_blocker(chans),
        account_cards=onboarding_account_cards(cfg),  # U12: account-centric cards (display re-projection of channels)
        learning_validated=learning_validated(cfg),  # shows whether a real live metric unfroze the loop
        account_casting=cfg.account_casting,  # per-account moment casting toggle state (persona diff)
        clip_profile=cfg.clip_profile,  # clip-length band (talk/song)
        llm_cli_binary=cfg.llm_cli_binary,
        daemon=_views.daemon_health(cfg),  # launchd driver health for the Go-Live daemon control (None off-darwin)
        paused=_paused(cfg),  # 00_control/paused — operator brake on the unattended pump
        demoted=golive_demoted_accounts(cfg),  # Phase 3: promotable planned accounts
        variant_learning=cfg.variant_learning,  # Phase 6: A/B learning-loop intent flags (default OFF)
        variant_amplify=cfg.variant_amplify,
        variant_ucb=cfg.variant_ucb,
        variant_transfer=cfg.variant_transfer,
        learn_amplify=cfg.learn_amplify,  # the learn-pass amplify intent flag (unattended minter)
        learn_retire=cfg.learn_retire,  # the learn-pass retire intent flag (unattended destroyer)
        setup_state=setup_state(cfg),
        setup_next=setup_next_action(cfg),
    )
