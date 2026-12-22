"""`fanops doctor` (Phase 3b) — observe-only first-run health screen (`cp.observe`).

Composes existing guards (Accounts.validate, cutover-safety preflight, toolchain presence) into ONE
operator view: PASS/FAIL per item with the exact next action, plus informational notes. Does not
create platform accounts or obtain poster API keys. Scrape check (`_hashtag_scrape_check`) reads each scrape account's
auth hold from the cooldown file (HT3) — no live Instagram probe. It does not call `_persist_cooldown` /
`_freeze_for` (Layer A owns freeze). Sidecar assay writes live in `learn_doctor` (`assay.dangerous`),
not in this module.
"""

from __future__ import annotations

import logging
import shutil
from datetime import UTC, datetime, timedelta

from fanops.accounts import Accounts, retired_route_note, unserved_route_note, youtube_connect_note
from fanops.config import Config
from fanops.daemon import LAUNCHCTL_ERRORS
from fanops.errors import CONTROL_FILE_ERRORS, ControlFileError
from fanops.escalation import EscalationPosture, decide
from fanops.health_projectors import sending_backend_label
from fanops.health_types import DepHealth
from fanops.models import Platform
from fanops.personas import Personas
from fanops.post.zernio import ZERNIO_ERRORS
from fanops.validation_gate import learning_validated


def _check(label: str, ok: bool = True, hint: str = "", *, severity: str | None = None) -> dict:
    """Construct a doctor check. Severity is the public contract; ok is derived for migration.

    Severity is imported call-time so doctor→health_model stays lazy (layer DAG).
    Callers may pass a severity string ("warn"/"fail"/…) or a Severity enum member.
    """
    from fanops.health_types import Severity

    if severity is None:
        sev = Severity.OK if ok else Severity.FAIL
    elif isinstance(severity, Severity):
        sev = severity
    else:
        sev = Severity(severity)
    derived_ok = sev not in (Severity.FAIL, Severity.UNKNOWN)
    # hint carries FAIL/UNKNOWN/WARN/INFO prose; OK keeps empty hint
    out_hint = "" if sev is Severity.OK else hint
    return {"label": label, "ok": derived_ok, "severity": sev.value, "hint": out_hint}


def _env_settings_check(cfg: Config) -> dict:
    """Strict Settings boundary — FAIL LOUD on enum/bool typos the runtime path would fail-open on."""
    from dotenv import load_dotenv
    from pydantic import ValidationError

    from fanops.settings import Settings

    load_dotenv(cfg.root / ".env", override=True)
    lbl = ".env / FANOPS_* vars valid (strict Settings)"
    try:
        Settings.strict_validate()
        return _check(lbl, True, "")
    except ValidationError as exc:
        parts: list[str] = []
        for err in exc.errors():
            loc = ".".join(str(x) for x in err.get("loc", ()))
            msg = err.get("msg", "invalid")
            parts.append(f"{loc}: {msg}" if loc else str(msg))
        hint = "; ".join(parts[:6])
        if len(parts) > 6:
            hint += f" (+{len(parts) - 6} more)"
        hint += " — fix the typo'd value in .env or your shell env"
        return _check(lbl, False, hint)


def _hashtag_scrape_check(cfg: Config) -> dict | None:
    """Hashtag Layer A: every scrape account's Safari seat that Instagram has not refused — judged from the
    cooldown file, without calling Instagram (HT3). The tick records a refusal as an auth hold on that account,
    cleared only by `fanops hashtags scrape-login`: FAIL when every scrape account is held, WARN when some are.

    FANOPS_IG_SCRAPE_USER unset is N/A — omit the check (MOL-965: never ok=True pretend PASS). An unreadable
    cooldown file is FAIL."""
    from fanops.errors import ControlFileError
    from fanops.hashtag_scrape_policy import _account_rec, _is_auth_hold, _load_cooldown_blob
    from fanops.ig_hashtag_scrape import scrape_users

    lbl = "hashtag Layer A scrape session present"
    users = scrape_users(cfg)
    if not users:
        return None  # N/A — setup incomplete, not a green PASS
    try:
        blob = _load_cooldown_blob(cfg)
    except ControlFileError as e:
        return _check(lbl, False, f"cannot tell whether Instagram refused the session: {e}")
    dead = [u for u in users if _is_auth_hold(_account_rec(blob, u))]
    if not dead:
        return _check(lbl, True, "")
    return _check(
        lbl,
        severity="fail" if len(dead) == len(users) else "warn",
        hint=f"Instagram refused {', '.join(dead)} in Safari — log in to Instagram in that account's "
        "Safari profile window, then run fanops hashtags scrape-login",
    )


_GRAPH_TOKEN_EXPIRED = "META_GRAPH_TOKEN expired — paste a new long-lived token into ~/FanOps/.env"


def _instagram_graph_check(cfg: Config, *, get=None, probe_policy: str = "live") -> dict | None:
    """Instagram tag activity's Meta Graph source: Meta's own word on the CURRENT token (one GET /me, no hashtag
    quota), asked now and never read from a stored verdict. FAIL when Meta refuses the token (code 190: expired
    or revoked) or refuses the read; WARN when Meta cannot be reached, or the token or META_IG_USER_ID is unset.
    N/A (omitted) when Instagram tags are measured by nothing (no Graph credential, no scrape account), and on
    probe_policy='observe', which makes no network call. Never echoes the token."""
    from fanops.errors import redact
    from fanops.ig_hashtag_scrape import scrape_users
    from fanops.meta_graph import GraphRefused, GraphThrottled, GraphUnreachable, check_graph_token

    lbl = "Instagram tag activity source (Meta Graph Hashtag Search)"
    token, user_id = cfg.meta_graph_token, cfg.meta_ig_user_id
    if not (token or user_id or scrape_users(cfg)):
        return None
    if not (token and user_id):
        missing = " and ".join(k for k, v in (("META_GRAPH_TOKEN", token), ("META_IG_USER_ID", user_id)) if not v)
        return _check(
            lbl,
            severity="warn",
            hint=f"{missing} unset — Instagram tags are measured only through Safari, whose endpoints "
            "Instagram retired; paste a long-lived token into ~/FanOps/.env",
        )
    if probe_policy == "observe":
        return None
    try:
        check_graph_token(cfg, get=get)
    except GraphRefused as e:
        msg = redact(e.message, token, limit=160)
        if e.code == 190:
            return _check(
                lbl, False, f"{_GRAPH_TOKEN_EXPIRED} (Meta: {msg}; a META_GRAPH_TOKEN in the OS keychain outranks .env)"
            )
        return _check(lbl, False, f"Meta refused the token's read (code {e.code}: {msg})")
    except (GraphUnreachable, GraphThrottled) as e:
        return _check(
            lbl,
            severity="warn",
            hint=f"could not reach Meta to check META_GRAPH_TOKEN ({redact(str(e), token, limit=120)})",
        )
    return _check(lbl, True, "")


def _zernio_reach_check(cfg: Config, *, auth=None):
    """T10: the 'Zernio backend auth ok' check dict, or None when the deployment has no Zernio key (N/A). Does
    the lightest authenticated read (zernio_check_auth -> GET /accounts): True ok; a 401 (ZernioAuthError) or
    any unreachable (False) FAILS CLOSED. Never echoes the key. `auth` is injected for tests; None -> the real
    zernio_check_auth (which lives in post/zernio.py, outside the reconcile-owned metrics.py)."""
    if not cfg.backend_has_creds("zernio"):
        return None  # no Zernio key -> the check is N/A
    from fanops.errors import ZernioAuthError
    from fanops.post.zernio import zernio_check_auth

    auth = auth or zernio_check_auth
    lbl = "Zernio backend auth ok (authenticated /accounts read)"
    try:
        return _check(
            lbl,
            bool(auth(cfg)),
            "Zernio unreachable — check ZERNIO_API_KEY / the Zernio API; see docs/design/zernio-switchover.md.",
        )
    except ZernioAuthError:
        return _check(
            lbl,
            False,
            "Zernio rejected the API key (401) — check ZERNIO_API_KEY (Studio Go-Live); see docs/design/zernio-switchover.md.",
        )
    except ZERNIO_ERRORS as e:
        if decide("operator", 0) is EscalationPosture.nonzero:
            logging.getLogger("fanops.doctor").debug("zernio reach probe failed: %s", e)
            return _check(lbl, False, f"Zernio probe error ({str(e)[:120]}); see docs/design/zernio-switchover.md.")
        raise


def _route_checks(accts: Accounts) -> list[dict]:
    """One row per active YouTube channel, connected or not, and one per other channel whose stored backend routes
    nowhere. WARN, never FAIL: every other channel keeps publishing, and validate() (which blocks runs) does not see it."""
    notes = {(h, p): retired_route_note(h, p) for h, p in accts.retired_routes()}
    notes |= {(h, p): unserved_route_note(h, p) for h, p in accts.unserved_routes()}
    connected = []
    for a in accts.active():
        if Platform.youtube not in a.platforms:
            continue
        if accts.channel_provider_if_ready(a.handle, Platform.youtube):
            connected.append(_check(f"{a.handle}/youtube connected to the YouTube API", True))
        else:
            notes[a.handle, "youtube"] = youtube_connect_note(a.handle)
    docs = {"youtube": "see README.md, Connecting YouTube"}
    return connected + [
        _check(note, severity="warn", hint=docs.get(platform, "see docs/design/zernio-switchover.md"))
        for (_, platform), note in notes.items()
    ]


_DAEMON_STALE_TICKS = 3  # heartbeat older than this many install intervals == dead pump (mirrors daemon.status)
_DAEMON_DEFAULT_INTERVAL_S = 600  # fallback tick interval when the daemon isn't installed / interval unknown
_GATE_STALE_TICKS = 3  # a pending agent-gate older than this many ticks is WARN-worthy (responder may be stuck)


def daemon_tick_s(cfg: Config) -> int:
    """Installed launchd tick, else `_DAEMON_DEFAULT_INTERVAL_S`. One fallback for the backlog window."""
    from fanops import daemon

    return daemon.installed_interval(cfg) or _DAEMON_DEFAULT_INTERVAL_S


def backlog_grace_s(interval_s: int) -> int:
    """Seconds a due post may sit before it is a backlog: two daemon ticks.

    `publish_due` re-slots rows older than this. The liveness check counts the same window."""
    return 2 * int(interval_s)


def _daemon_liveness_check(cfg: Config, *, status_reader=None) -> dict:
    """T12: (dict) 'the publish pump is alive AND the queue is draining'. TWO fail conditions:
      (a) the last `fanops run` heartbeat in run.log is older than _DAEMON_STALE_TICKS install intervals
          (dead/stopped/crashing pump) — OR the signal is ABSENT (never ran) -> FAIL CLOSED (unknown != alive);
      (b) queued posts are PAST-DUE beyond a grace window (the pump missed cycles / can't drain) -> FAIL naming
          the count + the oldest age.
    Signal: daemon._heartbeat_age_s (the run.log heartbeat line, a LIVE-clock write each completed tick) — a
    real liveness signal, not a proxy. The past-due gate reuses timeutil.is_due_or_past, the SAME <=now check
    publish_due fires on, so 'past-due here' == 'should have published already'. A grace window (2 intervals)
    keeps a just-due post from a false backlog flag. Ledger read is fail-open: an unreadable ledger degrades the
    backlog half to 'unknown' (surfaced in the hint) while the heartbeat half still governs -> never a crash.

    `status_reader(cfg, interval) -> dict` injects launchd status (default: daemon.status). Observe-mode
    passes a snapshot reader so CP Home never re-probes launchctl (MOL-965 WP2-fix2)."""
    from datetime import datetime

    from fanops import daemon

    interval = daemon_tick_s(cfg)
    lbl = "publish daemon alive + queue draining (heartbeat + past-due backlog)"
    st = {"installed": False, "loaded": False, "verdict": "unknown", "heartbeat_age_s": None}
    reader = status_reader or (lambda c, iv: daemon.status(c, interval=iv))
    try:
        st = reader(cfg, interval)
    except LAUNCHCTL_ERRORS as e:
        logging.getLogger("fanops.doctor").debug("daemon status read failed: %s", e)
    # Observe snapshot miss/stale → UNKNOWN (required), not "no heartbeat" FAIL lie (MOL-965 WP3).
    snap_fr = st.get("snapshot_freshness")
    if snap_fr and snap_fr != "fresh":
        return _check(lbl, severity="unknown", hint=f"daemon status unknown (snapshot {snap_fr})")
    verd = st.get("verdict") or ""
    if isinstance(verd, str) and verd.startswith("snapshot "):
        return _check(lbl, severity="unknown", hint=f"daemon status unknown ({verd})")
    if st.get("installed") and not st.get("loaded"):
        return _check(lbl, False, f"{st['verdict']} — reload with `fanops daemon install` then `fanops daemon status`")
    if st.get("exec_fail"):
        target = st["exec_fail"].get("target", "fanops")
        return _check(
            lbl, False, f"daemon cannot exec fanops ({target}) — fix the venv/symlink, then `fanops daemon install`"
        )
    age = None  # a read hiccup -> treat as no signal (fail-closed)
    try:
        age = st.get("heartbeat_age_s")
        if age is None:
            age = daemon._heartbeat_age_s(cfg)
    except (OSError, ValueError) as e:
        logging.getLogger("fanops.doctor").debug("daemon heartbeat age read failed: %s", e)
    # (b) past-due backlog — fail-open ledger read; parity filters match publish_due (can_promote + active
    # account + `send_hold`: a held post waits on purpose, it is not a stuck drain + a channel with no
    # provider: publish_due skips it with `no_provider`, so the pump can never drain it)
    now = datetime.now(UTC)
    backlog_n = 0
    oldest_h = 0.0
    backlog_unknown = False
    parked = 0
    lineage = 0
    held = 0
    unprovided = 0
    total_queued = 0
    try:
        from fanops.caption_compose import send_hold
        from fanops.ledger import Ledger
        from fanops.models import PostState
        from fanops.post.run import _post_provider
        from fanops.tag_line import load_reads
        from fanops.timeutil import is_due_or_past, parse_iso

        led = Ledger.load(cfg)
        accounts = Accounts.load(cfg)
        grace = backlog_grace_s(interval)
        reads = None
        for p in led.posts_in_state(PostState.queued):
            total_queued += 1
            if not is_due_or_past(p.scheduled_time, now):
                continue
            try:
                due_age = (now - parse_iso(p.scheduled_time)).total_seconds()
            except (ValueError, TypeError):
                due_age = grace + 1  # unparseable due time counts as stale-past (mirrors is_due_or_past)
            if due_age <= grace:
                continue
            if not led.can_promote(p):
                lineage += 1
                continue
            if accounts.non_active_row(p.account) is not None:
                parked += 1
                continue
            if reads is None:
                reads = load_reads(cfg)
            if send_hold(cfg, led, p, reads=reads, now=now) is not None:
                held += 1
                continue
            if _post_provider(cfg, accounts, p) is None:
                unprovided += 1
                continue
            backlog_n += 1
            oldest_h = max(oldest_h, due_age / 3600.0)
    except (*CONTROL_FILE_ERRORS, ValueError) as e:
        if decide("observability", 0) is EscalationPosture.degrade:
            logging.getLogger("fanops.doctor").debug("daemon backlog read failed: %s", e)
            backlog_unknown = True
        else:
            raise
    # (a) heartbeat staleness / absence — mid-pass stage overrides stale heartbeat (shared with daemon.status)
    from fanops.health_probes import _STAGE_HANG_CEILING_S, daemon_progress

    alive_mid, progress_line, snap = daemon_progress(cfg)
    stale = age is None or age > _DAEMON_STALE_TICKS * interval
    if alive_mid:
        stale = False
    ok = (not stale) and backlog_n == 0 and not backlog_unknown
    if ok:
        return _check(lbl, True, "")
    parts = []
    if age is None:
        parts.append(
            "no daemon heartbeat in run.log — the pump has never completed a tick (or run.log is "
            "missing). Install/start it: `fanops daemon install` then check `fanops daemon status`"
        )
    elif stale:
        if progress_line is not None and not alive_mid:
            if snap:
                act = daemon._newest_activity_ts(cfg)  # log-SILENCE, not stage_age — the wedged signal
                silent = int((now - act).total_seconds()) if act else 0
                parts.append(
                    f"daemon mid-pass stage stuck — {snap['stage']} log SILENT {silent}s "
                    f"(>{_STAGE_HANG_CEILING_S}s ceiling); the pump may be wedged"
                )
            else:
                parts.append(
                    f"daemon heartbeat is {int(age)}s old (> {_DAEMON_STALE_TICKS}x the {interval}s tick) — the "
                    f"pump looks dead/stopped; approved posts won't send. Restart it (`fanops daemon status`)"
                )
        else:
            parts.append(
                f"daemon heartbeat is {int(age)}s old (> {_DAEMON_STALE_TICKS}x the {interval}s tick) — the "
                f"pump looks dead/stopped; approved posts won't send. Restart it (`fanops daemon status`)"
            )
    if backlog_n:
        parts.append(
            f"{backlog_n} drainable past-due (up to {oldest_h:.1f}h); {parked} parked on non-active "
            f"accounts; {lineage} retired lineage; {held} held; {unprovided} on channels with no "
            f"provider; {total_queued} total queued"
        )
    if backlog_unknown:
        parts.append("could not read the ledger to assess past-due backlog (fail-closed)")
    return _check(lbl, False, "; ".join(parts))


def _queued_live_destination_check(cfg: Config) -> dict:
    """Queued posts on a registry row that is not active.

    Every PostState.queued row counts, not only past-due. OK when none. WARN when any,
    with per-handle count and oldest scheduled_time. Does not write the ledger, set
    error_reason, or change post state. Ledger read uses the daemon backlog decide posture."""
    label = "every queued post has a live destination"
    try:
        from fanops.ledger import Ledger
        from fanops.models import PostState
        from fanops.timeutil import parse_iso

        led = Ledger.load(cfg)
        accounts = Accounts.load(cfg)
        by_handle: dict[str, list[str]] = {}
        for post in led.posts_in_state(PostState.queued):
            row = accounts.non_active_row(post.account)
            if row is None:
                continue
            by_handle.setdefault(row.handle, []).append(post.scheduled_time or "")
    except CONTROL_FILE_ERRORS as e:
        if decide("observability", 0) is EscalationPosture.degrade:
            logging.getLogger("fanops.doctor").debug("queued destination liveness read failed: %s", e)
            return _check(label, False, "could not read the ledger to assess queued destinations (fail-closed)")
        raise
    if not by_handle:
        return _check(label, True, "")
    parts: list[str] = []
    for handle in sorted(by_handle):
        times = by_handle[handle]
        oldest = ""
        oldest_dt = None
        for raw in times:
            try:
                dt = parse_iso(raw)
                if oldest_dt is None or dt < oldest_dt:
                    oldest_dt = dt
                    oldest = raw
            except (ValueError, TypeError):
                continue
        parts.append(f"{handle}: {len(times)} queued, oldest {oldest or 'unscheduled'}")
    return _check(label, severity="warn", hint="; ".join(parts))


def _source_files_check(cfg: Config) -> dict:
    """Every source the ledger keeps has its working copy (`Source.source_path`) on disk.

    A source whose file is gone renders nothing: its decided moments wait (`render_skipped source_missing`)
    and its clips that lack their hook are never re-rendered, so the posts `hook_unburned` holds stay held.
    WARN, one part per missing source, by its length and size (ingest keeps no file name), and what waits on it.
    Dropping the same file into the inbox again puts it back (`ingest.stage_inbox_candidates`). Retired
    sources are not counted. Does not write the ledger. Ledger read uses the observability decide posture."""
    label = "every source file is on disk"
    try:
        from fanops.clip import _source_on_disk
        from fanops.ledger import Ledger
        from fanops.models import ClipState, MomentState, SourceState

        led = Ledger.load(cfg)
        gone = {s.id: s for s in led.sources.values() if s.state is not SourceState.retired and not _source_on_disk(s)}
        waiting = dict.fromkeys(gone, 0)
        hookless = dict.fromkeys(gone, 0)
        for m in led.moments.values():
            if m.parent_id in gone and m.state is MomentState.decided:
                waiting[m.parent_id] += 1
        for c in led.clips.values():
            m = led.moments.get(c.parent_id)
            if (
                m is not None
                and m.parent_id in gone
                and m.state is MomentState.clipped
                and c.hook_burn_failed
                and c.state not in (ClipState.retired, ClipState.error)
            ):
                hookless[m.parent_id] += 1
    except (ControlFileError, OSError) as e:
        if decide("observability", 0) is EscalationPosture.degrade:
            logging.getLogger("fanops.doctor").debug("source file read failed: %s", e)
            return _check(label, False, "could not read the ledger to check source files (fail-closed)")
        raise
    if not gone:
        return _check(label, True, "")
    parts: list[str] = []
    for sid, s in sorted(gone.items()):
        name = f"{round((s.duration or 0) / 60)} min, {int(s.meta.get('bytes') or 0) / 1e9:.2f} GB"
        blocked = [
            f"{n} {noun}{'s' if n != 1 else ''} {why}"
            for n, noun, why in (
                (waiting[sid], "moment", "to render"),
                (hookless[sid], "clip", "to re-render with its hook"),
            )
            if n
        ]
        parts.append(f"{sid} ({name}): {', '.join(blocked) or 'nothing waits on it now'}")
    return _check(
        label, severity="warn", hint="; ".join(parts) + " — drop each original file into the inbox again to put it back"
    )


def _deploy_code_check(cfg: Config, *, daemon_status=None) -> dict | None:
    """Deploy gate — the code SHA the live pump process attested must match the code SHA on disk.

    FAIL when the daemon is loaded and either SHA is missing, or the running SHA
    (daemon._pump_code for the status `pid`) differs from the deployed SHA (_version_signal). N/A
    when the daemon is not loaded. Mirrors daemon.ensure's adopt branch (keeper kickstart) as an
    operator-visible doctor check (STD-VER-02)."""
    from fanops import daemon

    lbl = "publish daemon running current code (pump SHA matches disk)"
    interval = daemon.installed_interval(cfg) or _DAEMON_DEFAULT_INTERVAL_S
    reader = daemon_status or (lambda c, iv: daemon.status(c, interval=iv))
    st = None
    try:
        st = reader(cfg, interval)
    except LAUNCHCTL_ERRORS as e:
        logging.getLogger("fanops.doctor").debug("deploy status read failed: %s", e)
    if not st or not st.get("loaded"):
        return None  # N/A — pump not loaded
    reason = daemon.stale_code_reason(daemon._pump_code(cfg, st.get("pid")), daemon._version_signal(cfg)[0])
    if reason:
        return _check(
            lbl, False, f"{reason} — release = merge → `git pull --ff-only` → `fanops up`; verify this check is green"
        )
    return _check(lbl, True, "")


def _doctor_notes(cfg: Config, deps: list[DepHealth]) -> list[str]:
    lv = learning_validated(cfg)
    notes: list[str] = []
    notes.append(
        f"poster backend: {sending_backend_label(cfg, deps)}"
        + (" (dryrun — writes payloads, posts nothing)" if not cfg.is_live else " (LIVE)")
    )
    if lv:
        notes.append(
            "learning loop: validation-confirmed (a real live metric proved the lift fields) — amplify/bandit may be enabled"
        )
    else:
        notes.append(
            "learning loop: NOT validation-confirmed — variant-amplify stays inert even if enabled; "
            "it confirms itself on the first real, complete live metric"
        )
    try:
        n = len(list(cfg.review.glob("*.jpg"))) if cfg.review.exists() else 0
    except OSError as e:
        logging.getLogger("fanops.doctor").debug("review glob failed: %s", e)
        n = 0
    if n:
        notes.append(
            f"review queue: {n} candidate(s) in 00_review/ awaiting Finder approval — "
            "move keepers to 00_review/approved/ then `fanops intake`"
        )
    # Approval backlog is INFO only — nothing auto-publishes, so a queue awaiting the operator is the
    # EXPECTED steady state, never a warning (the human Review gate is deliberately kept, not automated).
    try:
        from fanops.ledger import Ledger
        from fanops.models import PostState

        aw = Ledger.load(cfg).state_histogram().get(PostState.awaiting_approval, 0)
        if aw:
            notes.append(
                f"approval backlog: {aw} post(s) awaiting your approval in Review (expected — nothing auto-publishes)"
            )
    except ControlFileError as e:
        if decide("observability", 0) is EscalationPosture.degrade:
            notes.append(f"approval backlog: could not read ({type(e).__name__})")
        else:
            raise
    return notes


_COUNT_WARN_AFTER = timedelta(hours=2)  # due names with no successful count this long: WARN
_COUNT_FAIL_AFTER = timedelta(hours=12)  # ... this long, while a queued post is held for its tags: FAIL


def _count_remedy(plat: str, reason: str) -> str:
    """The operator's next step for a recorded counting stop, per the reasons `tag_activity` stops on."""
    from fanops.tag_activity import _HOLD, _RETRY_HOLD, MAX_AGE, NAMES

    name, hours = NAMES[plat], int(_HOLD.total_seconds() // 3600)
    if plat == "tiktok" and reason in ("blocked", "refused"):
        return (
            f"TikTok is refusing FanOps's counts. Nothing to do now: FanOps retries every {hours} hours, and "
            f"earlier counts stay valid for {MAX_AGE.days} days."
        )
    if reason == "refused":
        return "YouTube refused the key. Check YOUTUBE_API_KEY, and that the YouTube Data API v3 is enabled for it."
    return {
        "unreachable": (
            f"{name} could not be reached. FanOps tries again after "
            f"{int(_RETRY_HOLD.total_seconds() // 60)} minutes, twice as long after each retry that "
            f"fails, up to {hours} hours."
        ),
        "shape": f"{name}'s answer changed shape. FanOps needs a code update to read it.",
        "quota_exhausted": "YouTube's daily API quota is used up. It resets at midnight Pacific time.",
        "rate_limited": f"YouTube is limiting requests. FanOps retries in {hours} hours.",
    }.get(reason, "See the tag_activity lines in run.log.")


def _tag_counting_checks(cfg: Config, now: datetime) -> list[dict]:
    """One row per platform FanOps counts tags on (TikTok, YouTube), judged on the outcome, not on stop records
    alone: the names unsent posts need (`tag_line.demand`), each fresh / waiting / due / zero, the last successful
    count (its `sources` stamp; for a store written before that stamp, its newest reading), and the recorded stop.
    No row when nothing needs a name. FAIL only while a queued post on that platform is
    held for its tags (`send_hold`) and the cause will not clear on its own: a `tag_activity.lasting` stop, a missing
    YouTube key, or due names with no successful count for `_COUNT_FAIL_AFTER`. WARN: any recorded stop or missing key, or due names with no success for `_COUNT_WARN_AFTER`.
    A pause is INFO: counting stops with the pipeline by design."""
    from fanops.caption_compose import send_hold
    from fanops.ledger import Ledger
    from fanops.models import PostState
    from fanops.pipeline_run import paused
    from fanops.tag_activity import NAMES, _ts, count_summary, counting_source, counting_stop, lasting
    from fanops.tag_line import TAGS_INCOMPLETE, demand, load_reads
    from fanops.timeutil import iso_z

    led, reads, is_paused = Ledger.load(cfg), load_reads(cfg), paused(cfg)
    rows = []
    for plat, name in NAMES.items():
        needed = demand(cfg, led, plat, locks=reads.locks, relevance=reads.relevance)
        if not needed:
            continue
        n = count_summary(plat, needed, store=reads.store, now=now)
        stop, src = counting_stop(reads.store, plat), counting_source(reads.store, plat)
        last_ok = src["last_success_at"]
        if last_ok is None:  # a store from before the `sources` stamp: its newest reading
            recs = reads.store.get(plat) if isinstance(reads.store.get(plat), dict) else {}
            last_ok = max(
                (t for t in (_ts(r.get("measured_at")) for r in recs.values() if isinstance(r, dict)) if t is not None),
                default=None,
            )
        quiet = None if last_ok is None else now - last_ok  # since the last successful count
        stalled_warn = n["due"] > 0 and (quiet is None or quiet > _COUNT_WARN_AFTER)
        stalled_fail = n["due"] > 0 and (quiet is None or quiet > _COUNT_FAIL_AFTER)
        held = sum(
            1
            for p in led.posts_in_state(PostState.queued)
            if str(getattr(p.platform, "value", p.platform)) == plat
            and (send_hold(cfg, led, p, reads=reads, now=now) or "").startswith(TAGS_INCOMPLETE)
        )
        stuck = lasting(stop, now) or src["key_missing"] or stalled_fail
        if is_paused:
            sev = "info"
        elif held and stuck:
            sev = "fail"
        elif stop is not None or src["key_missing"] or stalled_warn:
            sev = "warn"
        else:
            sev = "info"
        parts = ["counting is paused with the pipeline"] if is_paused else []
        if stop is not None:
            parts.append(
                f"{name} counting stopped ({stop['reason']}) since {iso_z(stop['since'])}, "
                f"{stop['streak']} in a row; next try after {iso_z(stop['until'])} — "
                f"{_count_remedy(plat, stop['reason'])}"
            )
        elif src["key_missing"]:
            parts.append(f"no YOUTUBE_API_KEY — Add YOUTUBE_API_KEY to {cfg.root / '.env'}.")
        elif stalled_warn:
            parts.append(
                f"Counting hasn't succeeded since {iso_z(last_ok) if last_ok else 'it began'}; "
                f"see the tag_activity lines in run.log."
            )
        parts.append(
            f"{n['fresh']} fresh, {n['due']} due, {n['zero']} zero of the {len(needed)} names unsent posts need"
        )
        if n["failed"]:
            parts.append(
                f"{n['failed']} whose last count failed"
                + (f", next try after {iso_z(n['retry_at'])}" if n["retry_at"] is not None else "")
            )
        if n["expires_at"] is not None:
            parts.append(f"oldest needed count expires {iso_z(n['expires_at'])}")
        if held:
            parts.append(f"{held} queued post(s) held for their tags")
        rows.append(_check(f"{name} tag counting making progress", severity=sev, hint="; ".join(parts)))
    return rows


# A sensor whose file, ledger or value cannot be read.
_SENSOR_ERRORS = (*CONTROL_FILE_ERRORS, TypeError, ValueError)


def _operational_sensor_checks(cfg: Config) -> list[dict]:
    """Operational sensors for live backlog. Progress-blocking classes emit Severity.FAIL so
    report_is_healthy / doctor exit are NONZERO (MOL-960/MOL-965). Optional Layer A scrape cooldown
    is Severity.WARN (non-blocking); an unreadable cooldown file is Severity.FAIL (nothing scrapes until
    the operator repairs it). Any other cooldown-sensor error is Severity.FAIL. Other sensor read
    failures → Severity.UNKNOWN (required → unhealthy). TikTok / YouTube tag counting: `_tag_counting_checks`.
    No mutation. Severity is set at construction via _check — not a post-hoc ok+warn soft-lie."""
    from datetime import datetime

    out: list[dict] = []

    # 1. pending agent-gates — unknown age (missing opened_at) is NOT clean silence: FAIL (required unknown).
    #    Known age: surface only when the OLDEST has aged past _GATE_STALE_TICKS ticks. A fresh
    #    pending gate is normal transient work the responder is clearing, so it is not surfaced.
    try:
        from fanops import daemon, pipeline_status

        gates = pipeline_status._pending_gates(cfg)  # (opened_at_epoch|None, kind, key); unknown age first
        if gates:
            oldest_opened = gates[0][0]
            interval = daemon.installed_interval(cfg) or _DAEMON_DEFAULT_INTERVAL_S
            if oldest_opened is None:
                n_unknown = sum(1 for g in gates if g[0] is None)
                out.append(
                    _check(
                        "no stale agent gates (responder answering)",
                        severity="unknown",
                        hint=f"gate age unknown — {n_unknown} pending agent gate(s) missing readable "
                        f"opened_at; cannot prove freshness (not clean silence)",
                    )
                )
            else:
                age_s = max(0.0, datetime.now(UTC).timestamp() - oldest_opened)
                if age_s > _GATE_STALE_TICKS * interval:
                    out.append(
                        _check(
                            "no stale agent gates (responder answering)",
                            severity="fail",
                            hint=f"{len(gates)} pending agent gate(s); oldest ~{int(age_s // 60)}m old "
                            f"(> {_GATE_STALE_TICKS}x the {interval}s tick) — the LLM responder may be "
                            f"stuck; check `fanops status` and that the daemon gates loop is running",
                        )
                    )
    except _SENSOR_ERRORS as e:
        if decide("operator", 0) is EscalationPosture.nonzero:
            out.append(
                _check(
                    "pending-gate sensor readable",
                    severity="unknown",
                    hint=f"pending-gate sensor failed ({type(e).__name__}: {str(e)[:120]}) — "
                    f"doctor cannot prove agent gates are clear",
                )
            )
        else:
            raise

    # 2-4. ledger-derived backlog: sources awaiting a gate answer, degraded/errored sources, parked re-opens.
    try:
        from fanops.ledger import Ledger
        from fanops.pipeline_status import source_backlog

        led = Ledger.load(cfg)
        bl = source_backlog(led, cfg)
        if bl.blocked_on_gates:
            out.append(
                _check(
                    "no sources awaiting gate answers",
                    severity="fail",
                    hint=f"{bl.blocked_on_gates} source(s) awaiting gate answer(s) — answer in "
                    f"Studio Gates or run `fanops status`",
                )
            )
        if bl.recoverable:
            out.append(
                _check(
                    "no degraded/errored sources",
                    severity="fail",
                    hint=f"{bl.recoverable} source(s) in error/moments-empty — Resume/Reset in "
                    f"Studio Make or run `fanops status`",
                )
            )
        parked = sum(1 for src in led.sources.values() if src.meta.get("pending_reopen"))
        if parked:
            out.append(
                _check(
                    "no parked machine re-opens",
                    severity="fail",
                    hint=f"{parked} source(s) hold a parked amplify re-open (FANOPS_QUEUE_GATE) — "
                    f"release them in Studio Make",
                )
            )
    except _SENSOR_ERRORS as e:
        if decide("operator", 0) is EscalationPosture.nonzero:
            out.append(
                _check(
                    "source backlog sensor readable",
                    severity="unknown",
                    hint=f"backlog sensor failed ({type(e).__name__}: {str(e)[:120]}) — "
                    f"doctor cannot prove sources are unblocked",
                )
            )
        else:
            raise

    # 5. hashtag-scrape cooldown — optional enrichment; Severity.WARN (non-blocking). Surface WHY Layer A
    #    is frozen with the honest remedy from _OUTAGE_REMEDY when NO healthy peer remains. An unreadable
    #    cooldown file raises ControlFileError: Severity.FAIL with the remedy the tick's scrape_outage logs.
    #    Any other sensor error is Severity.FAIL (a debug fail_open must not swallow it).
    try:
        from fanops.hashtag_scrape_policy import _OUTAGE_REMEDY, _read_active_cooldown

        cool = _read_active_cooldown(cfg, datetime.now(UTC))
        if cool:
            reason = cool.get("reason") or "cooldown"
            remedy = _OUTAGE_REMEDY.get(reason, "wait for the cooldown to clear")
            until = cool.get("until") or "?"
            out.append(
                _check(
                    "hashtag Layer A not in cooldown",
                    severity="warn",
                    hint=f"scrape frozen ({reason}) until {until} — {remedy}",
                )
            )
    except ControlFileError as e:
        from fanops.hashtag_refresh import _COOLDOWN_UNREADABLE_REMEDY

        out.append(
            _check(
                "hashtag Layer A not in cooldown",
                severity="fail",
                hint=f"scrape stopped: {e} — {_COOLDOWN_UNREADABLE_REMEDY}",
            )
        )
    except _SENSOR_ERRORS as e:
        if decide("operator", 0) is EscalationPosture.nonzero:
            out.append(
                _check(
                    "hashtag scrape cooldown sensor readable",
                    severity="fail",
                    hint=f"scrape-cooldown sensor failed ({type(e).__name__}: {str(e)[:120]}) — "
                    f"doctor cannot prove Layer A cooldown state",
                )
            )
        else:
            raise

    # 6. LLM breaker — the LLM refused a call for rate, quota or login, so every LLM call (gates, the tag
    #    nominator, the relevance judge, Studio Regenerate) waits without spawning the CLI until it runs out, then
    #    one call probes. Severity.WARN: it clears itself; the stale-gate sensor above owns the blocking verdict.
    from fanops.llm import breaker_hold

    held = breaker_hold(cfg)
    if held:
        why = (
            "claude is not signed in on your Claude plan (run `claude auth login`)"
            if held.get("login")
            else "the LLM refused for rate or quota"
        )
        out.append(
            _check(
                "LLM calls not held by the breaker",
                severity="warn",
                hint=f"{why}; LLM calls wait until {held.get('until')}, then one call probes — "
                f"{held.get('reason') or 'rate limit'}"[:300],
            )
        )

    # 7. TikTok / YouTube tag counting, judged on its outcome: are the names unsent posts need counted, and is
    #    counting making progress. No row when no unsent post needs a name.
    try:
        out.extend(_tag_counting_checks(cfg, datetime.now(UTC)))
    except _SENSOR_ERRORS as e:
        if decide("operator", 0) is EscalationPosture.nonzero:
            out.append(
                _check(
                    "tag counting sensor readable",
                    severity="unknown",
                    hint=f"tag counting sensor failed ({type(e).__name__}: {str(e)[:120]}) — doctor cannot prove "
                    f"the names waiting posts need are being counted",
                )
            )
        else:
            raise

    return out


_LOGIN_ENDING_SOON = timedelta(days=7)


def _claude_login_check(cfg: Config, cli_bin: str) -> dict:
    """The `claude on PATH` row once claude is on PATH. FAIL when it cannot answer on the operator's Claude plan;
    else INFO naming the login method and, for a stored login, the latest date it ends by (`loginExpiresAt`) — WARN
    within 7 days of it, since the unattended daemon stops calling the LLM when the login ends. Never the email, org
    or ids."""
    from fanops.llm import claude_login_problem, claude_login_status

    env_file = cfg.root / ".env"
    status = claude_login_status()
    if problem := claude_login_problem(status, env_file):
        return _check(f"{cli_bin} on PATH", False, problem)
    hint = f"signed in with {status.get('authMethod')}"
    ends = status.get("loginExpiresAt")
    if ends is not None:
        hint += f"; this login ends by {ends.date().isoformat()}"
        if ends - datetime.now(UTC) <= _LOGIN_ENDING_SOON:
            return _check(
                f"{cli_bin} on PATH",
                severity="warn",
                hint=f"{hint}. The daemon stops calling the LLM when it ends; `claude setup-token` + "
                f"CLAUDE_CODE_OAUTH_TOKEN in {env_file} keeps unattended runs signed in",
            )
    return _check(f"{cli_bin} on PATH", hint=hint, severity="info")


def _assemble_doctor_checks(
    cfg: Config, *, get=None, zernio_auth=None, daemon_status=None, probe_policy: str = "live"
) -> list[dict]:
    """Setup gate checks only (deps/field-shape composed by health_model.build_health_report).

    probe_policy='observe': skip live Meta token network; zernio/daemon use injectables
    (caller supplies snapshot readers). probe_policy='live' (default): real probes."""
    checks: list[dict] = []
    checks.append(_env_settings_check(cfg))
    # 1. media toolchain (host-dependent — informational pass/fail, the operator installs what's red)
    checks.extend(
        _check(f"{tool} on PATH", shutil.which(tool) is not None, f"install {tool} (brew install ffmpeg)")
        for tool in ("ffmpeg", "ffprobe")
    )
    from fanops import transcribe

    checks.append(
        _check(
            "faster-whisper importable ([asr] extra)",
            transcribe._fw_available(),
            "python3.12 -m venv .venv && .venv/bin/pip install -e '.[asr]' — "
            "required. Transcribe refuses without it; there is no whisper CLI fallback",
        )
    )
    checks.append(
        _check(
            "yt-dlp on PATH (only for `fanops pull <url>`)", shutil.which("yt-dlp") is not None, "pip install yt-dlp"
        )
    )
    # 2. gates are answered ONLY by the LLM, so the LLM CLI is ALWAYS required on PATH (mirrors preflight).
    cli_bin = cfg.llm_cli_binary
    if shutil.which(cli_bin) is None:
        checks.append(
            _check(
                f"{cli_bin} on PATH",
                False,
                "install Claude Code + run `claude auth login` with your Claude account (no API key)",
            )
        )
    else:
        checks.append(_claude_login_check(cfg, cli_bin))
    # 2b. brand brief present + non-empty. context.md is injected verbatim into every moment +
    # caption decision (the #1 output lever); its absence used to be SILENT (load_guidance now warns,
    # but a preflight is the visible gate). Read directly + safely so the report never crashes.
    try:
        brief_ok = bool(cfg.context_path.read_text().strip()) if cfg.context_path.exists() else False
    except OSError:
        brief_ok = False
    checks.append(
        _check(
            "brand brief present (context.md)",
            brief_ok,
            f"create {cfg.context_path} — it steers every clip/caption; without it the engine runs UNGROUNDED",
        )
    )
    # 3. accounts.json valid + every active account has a numeric account_id (human step 2)
    try:
        accts = Accounts.load(cfg)
        problems = accts.validate()
        routes = _route_checks(accts)
    except CONTROL_FILE_ERRORS as e:  # malformed accounts.json -> a check failure, not a crash
        if decide("operator", 0) is EscalationPosture.nonzero:
            logging.getLogger("fanops.doctor").debug("accounts.json validate failed: %s", e)
            problems = [str(e)[:160]]
            routes = []
        else:
            raise
    checks.append(
        _check(
            "accounts.json valid (every active channel mapped to an id)",
            not problems,
            "; ".join(problems) + " — add accounts + map each channel in the Studio Go-Live tab",
        )
    )
    checks.extend(routes)
    # personas.json valid — same MOL-79 surface as accounts: per-row skips promote via validate(),
    # corrupt JSON / wrong top-level shape fail the check (never a silent pass).
    try:
        persona_problems = Personas.load(cfg).validate()
    except CONTROL_FILE_ERRORS as e:
        if decide("operator", 0) is EscalationPosture.nonzero:
            logging.getLogger("fanops.doctor").debug("personas.json validate failed: %s", e)
            persona_problems = [str(e)[:160]]
        else:
            raise
    checks.append(
        _check(
            "personas.json valid (malformed rows skipped loud)",
            not persona_problems,
            "; ".join(persona_problems) + " — fix the row in personas.json",
        )
    )
    # D15: live-route COHERENCE via health_model.half_live_state — ONE compute for doctor + UI (MOL-965 WP2).
    from fanops.health_projectors import half_live_state
    from fanops.health_types import HALF_LIVE_CHECK_LABEL

    hl = half_live_state(cfg)
    if cfg.is_live:
        # Always emit the check from half_live_state — same hint strip/Go-Live project.
        checks.append(
            _check(
                HALF_LIVE_CHECK_LABEL,
                not hl.is_half_live,
                hl.hint
                or (
                    "LIVE flag set but nothing routes live — FANOPS_POSTER is a legacy bridge, not "
                    "the switch. Route a channel to a provider with creds (Studio Go-Live tab), or "
                    "`fanops` back to dryrun. Every publish stays stuck in `queued` until then."
                ),
            )
        )

    # Hashtag Layer A Safari seat — omit when FANOPS_IG_SCRAPE_USER is unset (N/A, not green PASS).
    htag = _hashtag_scrape_check(cfg)
    if htag is not None:
        checks.append(htag)
    gtag = _instagram_graph_check(cfg, get=get, probe_policy=probe_policy)
    if gtag is not None:
        checks.append(gtag)

    # T10: REAL backend reachability on the publish path (the operator-confirms-health step, as code). Zernio
    # auth can lapse while the host answers. The check is applicable ONLY when Zernio has creds (else it is N/A),
    # FAILS CLOSED on a down/unauthorized/erroring probe, and NEVER echoes a key. The probe is injected so tests
    # never hit the network; None -> the real client. Observe: never default to live.
    # no live Zernio on observe unless injectable supplied
    observing = probe_policy == "observe" and zernio_auth is None
    zcheck = None if observing else _zernio_reach_check(cfg, auth=zernio_auth)
    if zcheck is not None:
        checks.append(zcheck)

    # T12: PERMANENT daemon-liveness + past-due-backlog sensor. The launchd daemon runs `fanops run` ticks
    # that call publish_due; if that pump is dead/stopped, approved posts silently never send (27-queued-stuck
    # incident). FAIL when the last heartbeat is stale (dead pump) OR queued posts are past-due beyond a grace
    # window (backlog piling up). FAIL CLOSED: no heartbeat signal at all -> FAIL (unknown != healthy). Signal
    # is REAL, not a proxy: daemon._heartbeat_age_s reads the `heartbeat` line `fanops run` writes to run.log
    # every completed tick (a live clock -> a frozen age means the cron is dead / the tick crashes before the
    # heartbeat). The past-due gate mirrors the pump's own due-check (timeutil.is_due_or_past).
    # Observe: status_reader from snapshot (no daemon.status / launchctl).
    dchk = _daemon_liveness_check(cfg, status_reader=daemon_status)
    checks.append(dchk)
    checks.append(_queued_live_destination_check(cfg))
    checks.append(_source_files_check(cfg))
    dep = _deploy_code_check(cfg, daemon_status=daemon_status)
    if dep is not None:
        checks.append(dep)
    # Operational sensors: progress-blocking backlog → ok=False (doctor exit NONZERO); Layer A cooldown
    # stays warn-only unless its file is unreadable or the sensor itself errors (both FAIL).
    # See _operational_sensor_checks.
    checks.extend(_operational_sensor_checks(cfg))
    checks.extend(_sibling_launchd_checks())
    schk = _studio_resident_check()
    if schk is not None:
        checks.append(schk)
    return checks


def _studio_resident_check() -> dict | None:
    """KeepAlive Studio resident: plist-on-disk + not-loaded alarm. Omitted when never installed."""
    from fanops import daemon

    st = daemon.studio_agent_status()
    if not st.get("installed"):
        return None
    lbl = "launchd Studio resident loaded (KeepAlive, localhost cockpit)"
    if st.get("alarm"):
        return _check(lbl, False, f"{st['verdict']} — reload with `fanops studio --install`")
    return _check(lbl, True, "")


def _sibling_launchd_checks() -> list[dict]:
    """M2-D: poll-timer siblings share M2-C's plist-on-disk + not-loaded alarm. N/A when not installed."""
    from fanops import daemon_siblings

    checks: list[dict] = []
    for sib in daemon_siblings.sibling_agents_status():
        if not sib.get("installed"):
            continue
        lbl = (
            f"launchd sibling {sib['short']} loaded "
            f"(StartInterval {daemon_siblings.SIBLING_POLL_INTERVAL_S}s poll-timer)"
        )
        if sib.get("alarm"):
            checks.append(
                _check(
                    lbl,
                    False,
                    f"{sib['verdict']} — reload ~/Library/LaunchAgents/{sib['label']}.plist "
                    f"then `launchctl bootstrap gui/$UID` that plist",
                )
            )
        else:
            checks.append(_check(lbl, True, ""))
    return checks


class SetupState:
    """MOL-302: derived setup position — never persisted, recomputed on every read."""

    NOT_CONFIGURED = "NOT_CONFIGURED"
    CONFIGURED = "CONFIGURED"
    CONNECTED = "CONNECTED"
    VALIDATED = "VALIDATED"
    LIVE = "LIVE"


def _brief_ok(cfg: Config) -> bool:
    try:
        return bool(cfg.context_path.read_text().strip()) if cfg.context_path.exists() else False
    except OSError:
        return False


def _accounts_problems(cfg: Config) -> list[str]:
    try:
        return Accounts.load(cfg).validate()
    except CONTROL_FILE_ERRORS as e:
        if decide("operator", 0) is EscalationPosture.nonzero:
            logging.getLogger("fanops.doctor").debug("accounts problems read failed: %s", e)
            return [str(e)[:160]]
        raise


def setup_state(cfg: Config) -> str:
    """Derive the operator's setup position from existing signals (never cached)."""
    if not _brief_ok(cfg) or _accounts_problems(cfg):
        return SetupState.NOT_CONFIGURED
    if cfg.zernio_api_key is None:
        return SetupState.CONFIGURED
    try:
        ready = bool(Accounts.load(cfg).live_ready_channels())
    except CONTROL_FILE_ERRORS as e:
        if decide("observability", 0) is EscalationPosture.degrade:
            logging.getLogger("fanops.doctor").debug("setup_state live_ready read failed: %s", e)
            ready = False
        else:
            raise
    if not ready:
        return SetupState.CONNECTED
    if not learning_validated(cfg):
        return SetupState.CONNECTED
    if not cfg.is_live:
        return SetupState.VALIDATED
    return SetupState.LIVE


def setup_next_action(cfg: Config) -> str:
    """Next operator action for the current setup_state."""
    from fanops.ledger import Ledger
    from fanops.pipeline_status import source_backlog

    led = Ledger.load(cfg)
    bl = source_backlog(led, cfg)
    if bl.blocked_on_gates:
        return (
            f"{bl.blocked_on_gates} source(s) awaiting gate answer(s) — answer in Studio Gates or run `fanops status`"
        )
    if bl.recoverable:
        return f"{bl.recoverable} source(s) need attention — run `fanops status` then Resume/Reset in Studio Make"
    state = setup_state(cfg)
    problems = _accounts_problems(cfg)
    if state == SetupState.NOT_CONFIGURED:
        if not _brief_ok(cfg):
            return f"create {cfg.context_path} — it steers every clip/caption"
        return "; ".join(problems) + " — add accounts + map each channel in the Studio Go-Live tab"
    if state == SetupState.CONFIGURED:
        return "Connect Zernio (Go-Live > 1 · Connect Zernio)"
    if state == SetupState.CONNECTED:
        if problems:
            return "map every channel (Go-Live > 3 · Map channels)"
        if not learning_validated(cfg):
            return "go live when ready (Go-Live > 5 · Go live) — learning confirms itself on the first real live metric"
        return "map every channel (Go-Live > 3 · Map channels)"
    if state == SetupState.VALIDATED:
        return "go live when ready (Go-Live > flip to LIVE, or `fanops init --go-live`)"
    return "operating — run `fanops run` or open the Studio"


def doctor_report(cfg: Config, *, get=None, zernio_auth=None) -> dict:
    """Return {checks, notes, deps?, field_shape?} — thin view over health_model.build_health_report."""
    from fanops.health_model import build_health_report

    return build_health_report(cfg, get=get, zernio_auth=zernio_auth).as_dict()
