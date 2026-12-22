"""Flat active-account registry — non-secret metadata only (the hosted-backend account_id is a
non-secret identifier; the API key lives in .env). No lanes: every active account
participates. surfaces() yields each (handle, account_id, platform). resolve_account_id()
maps a handle to its hosted-backend id (FIX F06: v1 passed the handle straight to the backend)."""

from __future__ import annotations

import json
import logging
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

from pydantic import BaseModel, Field, field_validator

from fanops.bands import PROFILE_NAMES  # the valid per-account clip_profile names (M2 length tier)
from fanops.config import _BACKEND_PLATFORMS, _LIVE_BACKENDS, _RETIRED_BACKENDS, _VALID_BACKENDS, FRAMING_NAMES, Config
from fanops.controlio import control_file_txn, load_raw_list, write_json_atomic  # shared atomic control-file IO
from fanops.errors import CONTROL_FILE_ERRORS, ControlFileError
from fanops.errors import reason as _reason
from fanops.models import Platform, validate_account_handle
from fanops.secret_provider import get_secret, youtube_token_key

_log = logging.getLogger("fanops.accounts")


class AccountStatus(StrEnum):
    planned = "planned"
    warming = "warming"
    active = "active"
    retired = "retired"


def _serves(backend: str | None, platform: str | None) -> bool:
    """False only for a known live backend asked about a platform it does not publish."""
    return platform is None or backend not in _BACKEND_PLATFORMS or platform in _BACKEND_PLATFORMS[backend]


def _canonicalize_accounts_raw(raw: dict) -> bool:
    """Rewrite legacy non-canonical account handles in the raw accounts.json dict. Returns True iff changed."""
    changed = False
    for a in raw.get("accounts", []):
        if not isinstance(a, dict):
            continue
        old = a.get("handle") or ""
        try:
            canon = validate_account_handle(old)
        except ValueError:
            continue
        if canon != old:
            a["handle"] = canon
            changed = True
    return changed


def _normalize_row_backends(row: dict, i: int, skipped: list[str]) -> None:
    """RC-3: accounts.json is operator-hand-editable, so a per-channel backend VALUE arrives at load
    UNVALIDATED — set_backend (the sole normalizer) guards only the Studio/CLI write path. Apply the
    same normalization here (strip+lower) so a case/whitespace variant is REPAIRED, and DROP+FLAG any
    value still outside _VALID_BACKENDS, so a typo ('zernoi') can never reach the downstream resolvers
    that each mishandle an unknown differently (get_poster silently builds a DryRunPoster on a LIVE
    system; get_media_uploader silently returns the file:// uploader). A dropped channel then has no
    backend -> effective_provider returns None -> the publish layer SKIPS it (the existing fail-safe),
    never a silent mis-route; the flag surfaces through validate() -> doctor, like a skipped row.
    A RETIRED backend (_RETIRED_BACKENDS) is KEPT verbatim: it is not malformed, it is a channel the
    operator has not adopted to Zernio yet. resolve_backend routes it nowhere; retired_routes surfaces it."""
    bk = row.get("backends")
    if not isinstance(bk, dict):
        return  # a non-dict backends is a row-shape error -> Account(**row) surfaces it
    cleaned: dict = {}
    for plat, val in bk.items():
        norm = val.strip().lower() if isinstance(val, str) else val
        if norm in _VALID_BACKENDS or norm in _RETIRED_BACKENDS:
            cleaned[plat] = norm
        else:
            skipped.append(
                f"row {i}: backend {plat}={val!r} unknown "
                f"(valid: {', '.join(sorted(_VALID_BACKENDS))}) — channel skipped"
            )
    row["backends"] = cleaned


class Account(BaseModel):
    handle: str
    account_id: str = ""  # shared/legacy id (a scheduler integration id, or legacy numeric);
    # the FALLBACK when a platform has no per-platform id below
    platforms: list[Platform] = Field(default_factory=list)
    status: AccountStatus = AccountStatus.planned
    persona: str | None = None
    persona_id: str | None = None  # A1: link to a first-class Persona (personas.json). When set AND it
    # resolves, the linked persona's voice/corpus/levers HYDRATE this
    # account in memory at load (_hydrate_from_personas), so the persona
    # is the source of truth and an edit takes effect on next load.
    # Additive: None / a dangling id -> the inline persona below stands
    # (byte-identical to today) — fail-open, never crashes a load.
    clip_profile: str | None = None  # M2 per-account LENGTH tier: short|medium|long (or legacy talk|song).
    # None -> Config.resolve_clip_profile falls back to the GLOBAL
    # FANOPS_CLIP_PROFILE (byte-identical to today). Additive (empty on
    # legacy rows). Unknown values are unconstructible (field validator);
    # load skips the row via MOL-79 and validate() names it. set_clip_profile
    # is the strict WRITE boundary (same PROFILE_NAMES set).
    framing: str | None = None  # M2 per-account vertical CROP bias: top|center. None -> Config.
    # resolve_top_bias falls back to the GLOBAL aware_reframe (byte-
    # identical to today). Additive (empty on legacy rows); an unknown
    # value reloads fine and resolve_top_bias ignores it (-> global) —
    # fail-open. add_account is the strict WRITE boundary (refuses
    # anything not in config.FRAMING_NAMES).
    hashtag_corpus: list[str] = Field(default_factory=list)  # leftover, HYDRATED from the linked Persona at load
    # (never stored on the account row). Not the caption menu.
    # Lever engine (M-levers): explicit per-characteristic direction HYDRATED from the linked Persona at load,
    # which personas.compose_persona_instruction renders into the surface `persona` the casting/hook/caption
    # payloads carry. ADDITIVE — empty on every legacy/unlinked account, so compose returns the bare persona
    # voice (byte-identical). content_focus/selection_scope -> casting; hook_angle -> the on-screen hook.
    # MOL-523: content_focus/selection_scope/hook_angle are FREE TEXT (a token->prose map is the only kind of
    # lever that rots); cut_policy carries the moment-kind TOKENS that deterministically derive the cut.
    content_focus: str | None = None
    cut_policy: list[str] = Field(default_factory=list)
    selection_scope: str | None = None
    hook_angle: str | None = None
    intensity: str | None = None
    # Per-platform poster ids keyed by Platform.value (e.g. {"instagram": "ig_1", "tiktok": "tk_9"}).
    # A handle's Instagram and TikTok are DIFFERENT scheduler integrations, so each (handle, platform) must
    # resolve to its OWN id. ADDITIVE: empty on a legacy account, which then resolves via account_id —
    # no migration. A platform absent here falls back to account_id (so a partly-mapped account works).
    integrations: dict[str, str] = Field(default_factory=dict)
    # Per-platform poster BACKEND override keyed by Platform.value (e.g. {"tiktok": "zernio"}). ADDITIVE,
    # empty on every legacy account -> resolve_backend returns None -> the publish loop falls back to the
    # GLOBAL FANOPS_POSTER (byte-identical to today). integrations[platform] still holds the id; this names
    # WHICH backend that id belongs to. A retired backend loads verbatim and routes nowhere (resolve_backend).
    backends: dict[str, str] = Field(default_factory=dict)
    # Per-account Meta Graph IG Business user id (the audit's per-handle-creds gap): META_IG_USER_ID was a
    # SINGLE GLOBAL credential, so every Graph read (list_user_media / insights / hashtag reads) saw ONE
    # handle regardless of which account a post belonged to. This is a NON-SECRET identifier (exactly like
    # account_id / integrations ids — the IG business id, not a token), so it lives here in accounts.json.
    # ADDITIVE: None on a legacy account -> meta_graph.resolve_meta_creds falls back to the GLOBAL
    # META_IG_USER_ID (byte-identical to a single-account setup). The per-account ACCESS TOKEN is a SECRET
    # and does NOT live here — it rides a per-handle .env key (dual-written like ZERNIO_API_KEY). set_ig_user_id
    # is the strict WRITE boundary.
    ig_user_id: str | None = None

    @field_validator("clip_profile", mode="before")
    @classmethod
    def _known_clip_profile(cls, v):
        if v is None:
            return None
        if not isinstance(v, str):
            return v
        s = v.strip().lower()
        if not s:
            return None
        if s not in PROFILE_NAMES:
            raise ValueError(f"unknown clip_profile: {v!r}")
        return s


class Surface(NamedTuple):
    account: str
    account_id: str
    platform: Platform


class Accounts:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.accounts: list[Account] = []
        # MOL-79: per-row parse failures collected at load (index + reason). accounts.json is
        # hand-edited by the operator, so ONE stray null / trailing-comma / missing-field row must
        # degrade to "that row skipped" (mirrors the sibling Personas.load leniency) rather than
        # crash the whole registry across the daemon + every Studio page. NOT silent: validate()
        # promotes these to problems so the doctor/health surface names the bad row.
        self.skipped_rows: list[str] = []

    @classmethod
    def load(cls, cfg: Config) -> Accounts:
        a = cls(cfg)
        p = cfg.accounts_path
        if p.exists():
            text = p.read_bytes()  # an I/O error here is a real problem, not "invalid"
            try:
                raw = json.loads(text)  # a corrupt file (bad JSON, bad encoding) still fails loud
            except ValueError as e:
                # Hand-edit typo (the documented "paste account_id, set status:active" step).
                # Clear one-liner instead of a raw traceback.
                raise ControlFileError(f"{p.name} invalid: {_reason(e)}") from e
            # MOL-79: a WRONG TOP-LEVEL SHAPE (a bare list, a string, a null — not the documented
            # {"accounts": [...]} envelope) is NOT a per-row typo; there are no rows to be lenient
            # about. Fail loud like a corrupt file so the operator fixes the envelope, not so raw.get
            # leaks an AttributeError. Per-row leniency (below) only applies inside a valid envelope.
            if not isinstance(raw, dict) or not isinstance(raw.get("accounts", []), list):
                raise ControlFileError(f"{p.name} invalid: top-level must be an object with an 'accounts' list")
            _canonicalize_accounts_raw(raw)  # M20: in-memory only; mutators write disk canonical handles
            # MOL-79: per-ROW leniency. Build each Account under its own guard so ONE bad row (a
            # null, a trailing-comma artifact, a dict missing a required field) is skipped + recorded
            # while every other account still loads — the whole pipeline/Studio no longer goes down
            # over a single hand-edit typo. Skips surface via validate() -> doctor (never silent).
            for i, x in enumerate(raw.get("accounts", [])):
                try:
                    if isinstance(x, dict):
                        _normalize_row_backends(
                            x, i, a.skipped_rows
                        )  # RC-3: repair / drop+flag bad backend VALUES pre-build
                    a.accounts.append(Account(**x))
                except (TypeError, ValueError) as e:
                    a.skipped_rows.append(f"row {i}: {_reason(e)}")
                    _log.warning("Accounts.load: skipped account row %s (%s)", i, _reason(e))
        _hydrate_from_personas(a, cfg)  # A1: linked accounts read their persona's voice/corpus/levers
        return a

    def active(self) -> list[Account]:
        return [a for a in self.accounts if a.status is AccountStatus.active]

    def resolve_account_id(self, handle: str, platform: Platform | None = None) -> str:
        """The poster id for a handle, per-platform when `platform` is given. Prefers the platform's own
        integrations[platform] id, else the shared account_id fallback (back-compat). A known handle whose
        chosen id is empty fails loud rather than returning "" — an empty id must never reach the poster
        (FIX F06). `platform=None` keeps the legacy handle-only behavior (returns account_id)."""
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
        """The `backends[platform]` value exactly as accounts.json stores it (a retired backend included).
        Unknown handle / no override / platform None -> None."""
        try:
            handle = validate_account_handle(handle)
        except ValueError:
            return None
        for a in self.accounts:
            if a.handle == handle:
                return a.backends.get(platform.value) if platform else None
        return None

    def resolve_backend(self, handle: str, platform: Platform | None = None) -> str | None:
        """The per-(handle, platform) poster BACKEND override, or None when unset (the publish loop then
        uses the global FANOPS_POSTER — byte-identical to today). Unknown handle / no override -> None,
        never raises: a missing override is the NORMAL case, not an error. Mirrors resolve_account_id's
        per-platform lookup but with no fallback (the fallback is the GLOBAL backend, applied by the caller).
        A retired backend (_RETIRED_BACKENDS) resolves to None too: nothing publishes or reads through it."""
        stored = self._stored_backend(handle, platform)
        return None if stored in _RETIRED_BACKENDS else stored

    def effective_provider(self, handle: str, platform: Platform | None = None) -> str | None:
        """The provider that publishes THIS (handle, platform) channel — the publish source of truth (M3):
        the explicit per-channel provider in accounts.json (`backends`), else a BACK-COMPAT bridge to the
        legacy global FANOPS_POSTER (read-only) so the running deployment never goes dark. None when there
        is no explicit provider AND no LIVE legacy global to bridge from -> the publish layer SKIPS the post
        (never silently global-defaults, never fails). The bridge fires ONLY while FANOPS_POSTER names a live
        backend; a NEW deployment (go_live writes FANOPS_LIVE, not FANOPS_POSTER) has none, so an explicit
        provider is REQUIRED there. Retires with the legacy var. A channel routed to a RETIRED backend is
        None too and never bridges: its stored integration id belongs to that backend, so sending it to the
        global would mis-target the post (retired_routes surfaces it; Go-Live Adopt re-routes it). A channel whose
        stored backend does not publish its platform is None for the same reason (unserved_routes)."""
        stored = self._stored_backend(handle, platform)
        if stored in _RETIRED_BACKENDS or not _serves(stored, platform.value if platform else None):
            return None
        explicit = self.resolve_backend(handle, platform)
        if explicit:
            return explicit
        g = self.cfg.poster_backend
        # H2: the legacy bridge is platform-AWARE — only fall back to the global when it actually SERVES
        # this platform. A platform-less (legacy handle-only) lookup keeps the old behavior — can't check,
        # so bridge if live.
        if g in _LIVE_BACKENDS and (platform is None or platform.value in _BACKEND_PLATFORMS.get(g, frozenset())):
            return self.cfg.poster_backend  # legacy bridge: keep the running channels live
        return None

    def non_active_row(self, handle: str) -> Account | None:
        """Row iff a registry entry exists and is not AccountStatus.active. None when the handle is
        invalid, the handle has no row, or the row is active — a missing row must not apply this guard
        (empty-registry / unknown-handle parity with channel_provider_if_ready)."""
        try:
            want = validate_account_handle(handle)
        except ValueError:
            return None
        for a in self.accounts:
            if a.handle == want:
                return None if a.status is AccountStatus.active else a
        return None

    def channel_provider_if_ready(self, handle: str, platform: Platform | None = None) -> str | None:
        """*** THE ONE per-channel capability the publish PRODUCER and the reconcile CONSUMER share (RC-3b). ***

        The provider that will BOTH publish AND be reconciled for this (handle, platform): its
        effective_provider (M3) resolves to a LIVE backend AND that backend's creds are present, for YouTube the
        channel's own refresh token included. None otherwise — no provider, a non-live `dryrun` route, or a live
        provider with no key.

        This is a CONTRACT, not a convenience: a post may enter `submitting` ONLY on a channel this admits,
        because reconcile — the SOLE resolver of `submitting`, gated on `cfg.is_live_backend` — runs ONLY
        for channels this admits. `_publish_one`'s claim (the producer) and `live_ready_channels()`→
        `is_live_backend` (the consumer) BOTH gate on this method, so the two can never drift into the
        state where publishing mints a `submitting` post that reconciliation will never touch. The creds
        decision (`backend_has_creds`) lives HERE, once — duplicating it at the producer is exactly the
        divergence RC-3b was."""
        prov = self.effective_provider(handle, platform)
        if not prov or not self.cfg.backend_has_creds(prov):
            return None
        return None if prov == "youtube" and not self._has_youtube_token(handle) else prov

    def _has_youtube_token(self, handle: str) -> bool:
        """True when the keyring holds the refresh token of the YouTube channel this handle is mapped to."""
        try:
            channel_id = self.resolve_account_id(handle, Platform.youtube)
        except KeyError:
            return False  # not mapped to a channel yet
        return get_secret(youtube_token_key(channel_id)) is not None

    def unserved_routes(self) -> list[tuple[str, str]]:
        """(handle, platform) of every channel whose accounts.json backend does not publish that platform, on any
        account not itself retired. Same rules as retired_routes: it loads, keeps its id, routes nowhere, and is NOT a
        validate() problem. unserved_route_note words it for the doctor and the Go-Live tab."""
        return [
            (a.handle, plat)
            for a in self.accounts
            if a.status is not AccountStatus.retired
            for plat, b in a.backends.items()
            if not _serves(b, plat)
        ]

    def retired_routes(self) -> list[tuple[str, str]]:
        """(handle, platform) of every channel whose accounts.json backend names a RETIRED backend, on any
        account not itself retired (a retired account publishes nothing, so its route strands no post). Such
        a channel loads, keeps its integration id, and routes nowhere until the operator adopts it to Zernio.
        NOT a validate() problem: validate() blocks runs, and this must never stop the other channels.
        Surfaced as a doctor WARN and on the Go-Live tab, each line from retired_route_note."""
        return [
            (a.handle, plat)
            for a in self.accounts
            if a.status is not AccountStatus.retired
            for plat, b in a.backends.items()
            if b in _RETIRED_BACKENDS
        ]

    def live_ready_channels(self) -> list[tuple[str, str, str]]:
        """Active (handle, platform, provider) channels that would ACTUALLY publish once the system is live —
        exactly those `channel_provider_if_ready` admits. This is the readiness primitive go_live gates on
        (flipping live with zero publishable channels would post nothing), the aggregate `is_live_backend`
        reads, and the source the status banner derives its mode label from. Excludes: inactive accounts,
        channels with no provider (no explicit + no live legacy bridge), and providers whose API key is
        absent. Pure reads (no I/O); never raises — a torn registry surfaces via load_accounts_safe."""
        return [
            (a.handle, p.value, prov)
            for a in self.active()
            for p in a.platforms
            if (prov := self.channel_provider_if_ready(a.handle, p))
        ]

    def validate(self) -> list[str]:
        """Config problems to surface before a run. Per-platform: each active account's every platform
        must resolve to an id (its integrations[platform] OR the shared account_id) — so a multi-platform
        handle with one channel unmapped is flagged by name, while a legacy single-account_id account
        still passes via the fallback. R2/D5/D15: also rejects the drift state where ONE side of the
        per-platform routing pair is set without the other — integrations[p] set + backends[p] unset
        (or vice versa) silently fell back to the legacy FANOPS_POSTER=dryrun bridge on a 'live' config
        (the cisumwolfhom incident). The structural rule closes the bad path at go_live time."""
        problems = []
        # MOL-79: a per-row parse skip at load is a config-integrity problem, surfaced HERE so the
        # doctor/health screen names the malformed row (validate() is what doctor renders). Without
        # this the skipped account would vanish silently — worse than the loud crash it replaced.
        problems.extend(
            f"accounts.json {s} — malformed, skipped (fix the row in the Studio Go-Live tab or accounts.json)"
            for s in self.skipped_rows
        )
        for a in self.active():
            if not a.platforms:
                problems.append(f"active account {a.handle} has no platforms")
            for p in a.platforms:
                if not (a.integrations.get(p.value) or a.account_id):
                    problems.append(f"active account {a.handle} has no account_id for {p.value}")
                # R2/D5/D15: per-platform routing pair must be atomically set or atomically unset.
                # Either side present without the other is the drift state — the legacy bridge
                # would silently route the channel to dryrun. Refuse it.
                has_integ = bool(a.integrations.get(p.value))
                has_backend = bool(a.backends.get(p.value))
                if has_integ and not has_backend:
                    problems.append(
                        f"{a.handle}/{p.value}: integration id set without a backend — "
                        f"set backends.{p.value} or clear integrations.{p.value} "
                        f"(R2/D5: would silently route to the legacy FANOPS_POSTER bridge)"
                    )
                elif has_backend and not has_integ:
                    problems.append(
                        f"{a.handle}/{p.value}: backend set without an integration id — "
                        f"set integrations.{p.value} or clear backends.{p.value} "
                        f"(R2/D4: backend would have no id to publish through)"
                    )
        seen = set()
        for a in self.accounts:
            if a.handle in seen:
                problems.append(f"duplicate handle {a.handle} (handles must be unique)")
            seen.add(a.handle)
        if self.cfg.account_casting and any((a.persona_id or a.persona) for a in self.active()):
            problems.extend(
                f"{a.handle}: no persona linked — per-account hooks/cuts need a persona"
                for a in self.active()
                if not ((a.persona_id or "").strip() or (a.persona or "").strip())
            )
        return problems

    def surfaces(self) -> list[Surface]:
        # Each (handle, platform) carries its OWN poster id: the platform's integrations id, else the
        # shared account_id fallback — so a multi-platform handle posts each platform to its own channel.
        return [
            Surface(a.handle, a.integrations.get(p.value) or a.account_id, p)
            for a in self.active()
            for p in a.platforms
        ]


def _persona_for_account(acc: Account, reg) -> object | None:
    """Resolve the Persona record for `acc`: explicit persona_id first, else an exact inline-voice match to a
    first-class Persona (so brief-seeded inline strings hydrate cut/levers WITHOUT a persisted link). Pure read."""
    pid = (acc.persona_id or "").strip()
    if pid:
        per = reg.get(pid)
        if per is not None:
            return per
    voice = (acc.persona or "").strip()
    if voice:
        return next((p for p in reg.all() if (getattr(p, "voice", None) or "").strip() == voice), None)
    return None


def _hydrate_from_personas(accts: Accounts, cfg: Config) -> None:
    """A1: override each LINKED account's persona voice, corpus, levers (content_focus/selection_scope/hook_angle), cut spec (clip_profile/framing), and per-dimension directives IN MEMORY from its Persona (the source of truth
    once linked), so every consumer reading a.persona sees the persona's value and an operator edit takes
    effect on the next load — with ZERO consumer rewiring. Absent personas.json still yields an empty
    registry so inline values stand; a dangling persona_id skips that row. Personas.load ControlFileError
    (corrupt/mis-shaped personas.json) propagates — Accounts.load must not stay green on a torn registry.
    The personas import is lazy (personas imports accounts in migrate -> avoid a cycle). Voice-match: an
    unlinked account whose inline persona equals a Persona.voice still hydrates (derived cut spec + levers)
    in memory."""
    from fanops.persona_directives import resolved_cut_spec
    from fanops.personas import Personas

    reg = Personas.load(cfg)
    for acc in accts.accounts:
        per = _persona_for_account(acc, reg)
        if per is None:
            continue  # no link + no voice match -> inline values stand
        if per.voice:
            acc.persona = per.voice  # the persona owns the voice (empty voice -> keep inline)
        acc.hashtag_corpus = list(per.hashtag_corpus)  # leftover field copy; caption tags are the source lock
        # Lever engine: the persona owns each lever (empty -> compose ignores it -> byte-identical). clip_profile/
        # framing override the account's own ONLY when the persona pins them (else the account/global default stands).
        acc.content_focus = per.content_focus  # MOL-523: free text, not a token list
        acc.cut_policy = list(per.cut_policy or [])  # ...the tokens moved here; they derive the cut
        acc.selection_scope = per.selection_scope
        acc.hook_angle = per.hook_angle
        acc.intensity = per.intensity
        if resolved_cut_spec is not None:
            _, _fr = resolved_cut_spec(per)
            if _fr:
                acc.framing = _fr
        # M3e: the per-dimension directive OVERRIDES were retired — nothing to hydrate; the structured levers
        # (content_focus/selection_scope/hook_angle) above always compile the directives, the voice carries the register.


def link_persona(cfg: Config, handle: str, persona_id: str) -> str:
    """Link ONE account to a first-class Persona (set persona_id) atomically — the A2 connect control. A
    BLANK persona_id CLEARS the link (-> the account's inline persona stands again). Scans ALL
    rows (dup-handle safety, mirrors set_status); preserves every sibling + unknown field. Unknown
    handle -> KeyError (caller -> clean ActionResult). Does NOT validate the id exists (a dangling link
    fails open at load) — the Studio resolves the id from the live registry before calling."""
    handle = validate_account_handle(handle)
    pid = (persona_id or "").strip()
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in accounts:
            if isinstance(a, dict) and a.get("handle") == handle:
                a["persona_id"] = pid or None
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


def load_accounts_safe(cfg: Config) -> tuple[Accounts, str | None]:
    """Accounts.load that NEVER raises — for the READ paths (metrics/reconcile per-post backend routing)
    that must degrade to the global backend on a corrupt accounts.json rather than crash. Publish already
    surfaces the corruption loudly (run.py Accounts.load raises ControlFileError), so a read path failing
    hard would be a redundant new crash. Returns (accounts, error_or_None); on failure an EMPTY registry
    (every handle then resolves to no override -> the global backend) plus the truncated error to log."""
    try:
        return Accounts.load(cfg), None
    except CONTROL_FILE_ERRORS as e:
        _log.warning("load_accounts_safe: accounts.json unreadable (%s); using empty registry", str(e)[:160])
        return Accounts(cfg), str(e)[:160]


def _load_raw_accounts(p: Path) -> tuple[dict, list]:
    """Read accounts.json as the RAW parsed dict (absent file -> empty registry) and return (raw, the
    accounts list). Mutating the raw dict — not Account.model_dump() — is how every writer preserves
    unknown/future fields and sibling accounts exactly. A non-list 'accounts' is a corrupt file."""
    return load_raw_list(p, "accounts")


def _accounts_txn(cfg: Config):
    """Serialize a mutator's READ-modify-write under cfg.accounts_lock_path (_load_raw_accounts INSIDE lock)."""
    return control_file_txn(cfg.accounts_lock_path)


def write_integration(cfg: Config, handle: str, platform: str, integration_id: str | int) -> str:
    """Map ONE (handle, platform) channel to its own poster id: set integrations[platform] = id in
    accounts.json atomically — the per-platform Go-Live mapping that replaces hand-editing JSON, so a
    handle's Instagram and TikTok point at their DIFFERENT scheduler integrations. Creates the integrations
    sub-dict if absent; preserves every sibling account, unknown field, and other platform's id. The id
    is coerced to str. Unknown handle -> KeyError (caller -> clean ActionResult); unknown platform ->
    ValueError (defense-in-depth at the boundary: never write a key that can't match a Platform.value)."""
    handle = validate_account_handle(handle)
    platform = getattr(platform, "value", platform)  # accept a Platform enum or its value string
    if platform not in {pf.value for pf in Platform}:
        raise ValueError(f"unknown platform: {platform!r}")
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in accounts:  # scan ALL rows (no break): mirror set_status/
            if isinstance(a, dict) and a.get("handle") == handle:  # remove_account so a hand-edited duplicate handle
                integ = a.get("integrations")  # maps consistently across EVERY copy, not just the
                if not isinstance(integ, dict):
                    integ = {}  # first (handles SHOULD be unique — add_account
                integ[str(platform)] = str(integration_id)  # rejects dupes — but a hand-edit must not diverge)
                a["integrations"] = integ
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


RETIRED_ROUTE_FIX = "connect the account in Zernio, then Go-Live → Discover → Adopt"
YOUTUBE_CONNECT = "fanops youtube connect"


def youtube_connect_note(handle: str) -> str:
    """The ONE operator line for a YouTube channel that cannot publish yet, whatever its stored route says."""
    return (
        f"{handle}/youtube not connected: YouTube publishes through the YouTube API — run `{YOUTUBE_CONNECT} {handle}`"
    )


def retired_route_note(handle: str, platform: str) -> str:
    """The ONE operator line for a channel accounts.json routes to a retired backend (Accounts.retired_routes):
    the doctor WARN and the Go-Live tab both print it, so the two surfaces cannot word it differently."""
    if platform == Platform.youtube.value:
        return youtube_connect_note(handle)
    return f"{handle}/{platform} routes to Postiz, which is retired: {RETIRED_ROUTE_FIX}"


def unserved_route_note(handle: str, platform: str) -> str:
    """The ONE operator line for a channel in Accounts.unserved_routes, for the doctor WARN and the Go-Live tab."""
    if platform == Platform.youtube.value:
        return youtube_connect_note(handle)
    return f"{handle}/{platform} routes to a backend that does not publish {platform}: {RETIRED_ROUTE_FIX}"


def set_backend(cfg: Config, handle: str, platform: str, backend: str) -> str:
    """Set or CLEAR ONE (handle, platform) channel's poster BACKEND override in accounts.json atomically —
    the per-account routing knob (e.g. route @tk's tiktok to "zernio" while the global stays "dryrun").
    A blank or "default" backend CLEARS the override (-> falls back to the global FANOPS_POSTER). Validates
    at the control-file boundary: platform a known Platform.value (ValueError), backend a known poster
    backend (ValueError) — never write a key/value that won't reload. Scans ALL rows (dup-handle safety,
    mirrors write_integration); preserves every sibling, unknown field, and the account's other fields.
    Unknown handle -> KeyError (caller -> clean ActionResult). The id itself stays in integrations[platform]."""
    handle = validate_account_handle(handle)
    platform = getattr(platform, "value", platform)  # accept a Platform enum or its value string
    if platform not in {pf.value for pf in Platform}:
        raise ValueError(f"unknown platform: {platform!r}")
    backend = (backend or "").strip().lower()
    clearing = backend in ("", "default")
    if not clearing and backend not in _VALID_BACKENDS:
        raise ValueError(f"unknown backend: {backend!r} (valid: {', '.join(sorted(_VALID_BACKENDS))})")
    if not _serves(backend, platform):
        raise ValueError(f"{backend} does not publish {platform}")
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in accounts:  # scan ALL rows (dup-handle safety)
            if isinstance(a, dict) and a.get("handle") == handle:
                # M4: refuse routing a platform the account doesn't carry (a config error -> never silently
                # written). Clearing an override is always allowed (it may be removing a stale one).
                if not clearing and platform not in (a.get("platforms") or []):
                    raise ValueError(f"{handle} does not carry {platform!r} — add the platform first")
                bk = a.get("backends")
                if not isinstance(bk, dict):
                    bk = {}
                if clearing:
                    bk.pop(str(platform), None)
                else:
                    bk[str(platform)] = backend
                a["backends"] = bk
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


def add_account(
    cfg: Config,
    handle: str,
    platforms: list,
    persona: str = "",
    status: str = "active",
    clip_profile: str = "",
    framing: str = "",
) -> str:
    """Onboard a BRAND-NEW account into accounts.json atomically — so the Go-Live tab adds an account
    WITHOUT the operator hand-editing JSON. Validates at this control-file boundary: a non-blank handle and
    every platform a known Platform value (never write an account that won't reload). Rejects a duplicate
    handle. New accounts default to status=active (so they appear in the mapping list at once);
    account_id stays empty — the per-platform ids are set afterward via write_integration /
    the mapping UI. Returns the handle; raises ValueError on bad input. (M3: tag_lean retired — a linked
    Posted hashtags are the source lock, not persona hashtag_corpus.)"""
    handle = validate_account_handle(handle)
    plats = [getattr(x, "value", x) for x in platforms]  # accept Platform enums or value strings
    valid = {pf.value for pf in Platform}
    bad = [x for x in plats if x not in valid]
    if bad:
        raise ValueError(f"unknown platform(s): {', '.join(map(str, bad))}")
    prof = (clip_profile or "").strip().lower()
    if prof and prof not in PROFILE_NAMES:
        raise ValueError(f"unknown clip_profile: {clip_profile!r}")
    fr = (framing or "").strip().lower()
    if fr and fr not in FRAMING_NAMES:
        raise ValueError(f"unknown framing: {framing!r}")
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        if any(isinstance(a, dict) and a.get("handle") == handle for a in accounts):
            raise ValueError(f"duplicate handle {handle} (already exists)")
        accounts.append(
            {
                "handle": handle,
                "account_id": "",
                "platforms": plats,
                "status": str(status),
                "persona": persona or "",
                "clip_profile": prof or None,
                "framing": fr or None,
                "integrations": {},
            }
        )
        write_json_atomic(p, raw)
    return handle


def ensure_channel(cfg: Config, handle: str, platform: str, persona: str = "") -> bool:
    """Idempotently ensure a (handle, platform) channel EXISTS in accounts.json atomically — the adopt-side
    primitive (M4 discover→adopt): a discovered remote channel becomes an onboardable account+platform in
    ONE write. If the handle is absent → append a NEW account (status active, [platform], empty account_id —
    born inert; the id is mapped next via write_integration). If the handle EXISTS but lacks this platform →
    append the platform (preserving every other field, sibling, and integration). If it already has the
    platform → no-op. persona SEEDS a NEW account only — IGNORED when the handle already exists (an existing
    account keeps its own persona; change it via set_persona), so adopting a second platform never clobbers an
    account's persona. Scans ALL rows (no break) so a hand-edited duplicate handle gains the platform on EVERY
    copy — consistent with write_integration/set_backend, which adopt calls next. Validates handle non-blank +
    platform a known Platform.value at the control-file boundary. Returns True iff it changed accounts.json.
    Unlike add_account it NEVER raises on a duplicate handle (idempotent by design); raises ValueError only on
    bad input. (M3: tag_lean retired.)"""
    handle = validate_account_handle(handle)
    platform = getattr(platform, "value", platform)  # accept a Platform enum or its value string
    if platform not in {pf.value for pf in Platform}:
        raise ValueError(f"unknown platform: {platform!r}")
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = changed = False
        for a in accounts:  # scan ALL rows (dup-handle safety; mirrors write_integration)
            if isinstance(a, dict) and a.get("handle") == handle:
                found = True
                plats = a.get("platforms")
                if not isinstance(plats, list):
                    plats = []
                if platform not in plats:
                    plats.append(platform)
                    a["platforms"] = plats
                    changed = True
        if not found:
            accounts.append(
                {
                    "handle": handle,
                    "account_id": "",
                    "platforms": [platform],
                    "status": "active",
                    "persona": (persona or "").strip(),
                    "integrations": {},
                }
            )
            changed = True
        if changed:
            write_json_atomic(p, raw)
        return changed


def set_status(cfg: Config, handle: str, status: str) -> str:
    """Change ONE account's status atomically (the Go-Live DEMOTE control — e.g. an active placeholder ->
    planned, so it leaves active() and the publishing fan-out without losing its row). Validates status at
    the control-file boundary (must be an AccountStatus value — never write a status that won't reload);
    preserves every sibling, unknown field, and the account's own other fields. Unknown handle -> KeyError."""
    handle = validate_account_handle(handle)
    status = getattr(status, "value", status)  # accept an AccountStatus enum or its value
    if status not in {s.value for s in AccountStatus}:
        raise ValueError(f"unknown status: {status!r}")
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in accounts:  # scan ALL rows (no break): a hand-edited file with
            if (
                isinstance(a, dict) and a.get("handle") == handle
            ):  # duplicate handles must not leave a 2nd copy active —
                a["status"] = str(status)
                found = True  # mirrors remove_account dropping every match
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    if status != AccountStatus.active.value:
        from fanops.ledger import Ledger

        with Ledger.transaction(cfg) as led:
            led.unapprove_queued_for_account(handle)
    return handle


def set_clip_profile(cfg: Config, handle: str, profile: str) -> str:
    """Set or clear ONE account's clip_profile atomically (the M2 per-account LENGTH control). A blank
    profile CLEARS it (-> None -> resolve_clip_profile falls back to the global FANOPS_CLIP_PROFILE).
    Validates a non-blank profile at the control-file boundary (must be a known bands.PROFILE_NAMES value
    — never write a profile that only band_for's default would catch); preserves every sibling, unknown
    field, and the account's own other fields; scans ALL rows (dup-handle safety, mirrors set_status).
    Unknown handle -> KeyError."""
    handle = validate_account_handle(handle)
    profile = (profile or "").strip().lower()
    if profile and profile not in PROFILE_NAMES:
        raise ValueError(f"unknown clip_profile: {profile!r} (valid: {', '.join(sorted(PROFILE_NAMES))})")
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in accounts:
            if isinstance(a, dict) and a.get("handle") == handle:
                a["clip_profile"] = profile or None
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


def set_ig_user_id(cfg: Config, handle: str, ig_user_id: str) -> str:
    """Set or clear ONE account's per-account Meta IG Business user id atomically (the Go-Live per-account
    Meta credential control). A blank id CLEARS it (-> None -> meta_graph.resolve_meta_creds falls back to
    the GLOBAL META_IG_USER_ID). The id is a NON-SECRET identifier (like account_id / integrations ids) so
    it belongs in accounts.json; the per-account ACCESS TOKEN is a SECRET written separately to a per-handle
    .env key (never here). Preserves every sibling, unknown field, and the account's own other fields; scans
    ALL rows (dup-handle safety, mirrors set_persona). Unknown handle -> KeyError (caller -> clean
    ActionResult)."""
    handle = validate_account_handle(handle)
    ig_user_id = (ig_user_id or "").strip()
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in accounts:
            if isinstance(a, dict) and a.get("handle") == handle:
                a["ig_user_id"] = ig_user_id or None
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


def set_persona(cfg: Config, handle: str, persona: str) -> str:
    """Set or clear ONE account's persona atomically (the Go-Live persona editor). A blank persona CLEARS it
    (-> ""). Preserves every sibling, unknown field, and the account's other fields; scans ALL rows (dup-handle
    safety, mirrors set_status). Unknown handle -> KeyError."""
    handle = validate_account_handle(handle)
    persona = (persona or "").strip()
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        found = False
        for a in accounts:
            if isinstance(a, dict) and a.get("handle") == handle:
                a["persona"] = persona
                found = True
        if not found:
            raise KeyError(handle)
        write_json_atomic(p, raw)
    return handle


def remove_account(cfg: Config, handle: str) -> str:
    """Remove ONE account from accounts.json atomically (the Go-Live REMOVE control — clears a placeholder
    like @TBD-1 that the UI couldn't delete before, only hand-editing JSON could). Drops only the matching
    dict; preserves every sibling + unknown field; an empty registry stays valid. Unknown handle -> KeyError
    (caller -> clean ActionResult)."""
    handle = validate_account_handle(handle)
    p = cfg.accounts_path
    with _accounts_txn(cfg):  # serialize: load INSIDE the lock (no lost update)
        raw, accounts = _load_raw_accounts(p)
        _canonicalize_accounts_raw(raw)
        kept = [a for a in accounts if not (isinstance(a, dict) and a.get("handle") == handle)]
        if len(kept) == len(accounts):
            raise KeyError(handle)
        raw["accounts"] = kept
        write_json_atomic(p, raw)
    # Same demotion as set_status: a deleted handle is not active, so its queued posts must
    # leave the publish queue. Missing-row non_active_row stays None — do not teach that predicate
    # to treat absence as inactive.
    from fanops.ledger import Ledger

    with Ledger.transaction(cfg) as led:
        led.unapprove_queued_for_account(handle)
    return handle
