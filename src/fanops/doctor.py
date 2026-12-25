"""The health report behind `fanops doctor` and Go-Live's Readiness (`build_health_report`), and how far the setup has come
(`setup_state`). It changes nothing: each row gives the answer of whoever owns the question, and what to do about it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum

from fanops import daemon
from fanops.accounts import Accounts, load_accounts_safe, not_connected_note
from fanops.config import Config
from fanops.errors import CONTROL_FILE_ERRORS, LEDGER_ERRORS, ControlFileError
from fanops.health import (
    PUMP_REMEDY,
    HealthReport,
    PumpState,
    PumpWord,
    Severity,
    half_live_state,
    pump_state,
    sending_backend_label,
    system_health,
)
from fanops.ledger import Ledger
from fanops.models import ErrorKind, Platform, PostState
from fanops.personas import Personas
from fanops.pipeline_status import pending_gates, source_backlog
from fanops.post.publish_errors import refused_logins
from fanops.retention import unknown


def _check(label: str, ok: bool = True, hint: str = "", *, severity: str | None = None) -> dict:
    """One row. A severity goes before `ok`, and a row that is fine carries no hint."""
    sev = Severity(severity or (Severity.OK if ok else Severity.FAIL))
    fine = sev not in (Severity.FAIL, Severity.UNKNOWN)
    return {"label": label, "ok": fine, "severity": sev.value, "hint": "" if sev is Severity.OK else hint}


def _env_settings_check(cfg: Config) -> dict:
    """Strict Settings boundary — FAIL LOUD on enum/bool typos the runtime path would fail-open on."""
    from pydantic import ValidationError

    from fanops.settings import Settings

    cfg.read_env_file()
    lbl = ".env / FANOPS_* vars valid (strict Settings)"
    try:
        Settings.strict_validate(cfg.env, cfg.host.secret)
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
    """Every scrape account's Safari seat that Instagram has not refused — judged from the
    cooldown file, without calling Instagram (HT3). The tick records a refusal as an auth hold on that account,
    cleared only by `fanops hashtags scrape-login`: FAIL when every scrape account is held, WARN when some are.

    FANOPS_IG_SCRAPE_USER unset is N/A — omit the check (MOL-965: never ok=True pretend PASS). An unreadable
    cooldown file is FAIL."""
    from fanops.errors import ControlFileError
    from fanops.hashtag_scrape_policy import _account_rec, _is_auth_hold, _load_cooldown_blob
    from fanops.ig_hashtag_scrape import scrape_users

    lbl = "Instagram logins in Safari accepted"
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


def _instagram_graph_check(cfg: Config) -> dict | None:
    """Instagram tag activity's Meta Graph source: Meta's own word on the CURRENT token (one GET /me, no hashtag
    quota), asked now and never read from a stored verdict. FAIL when Meta refuses the token (code 190: expired
    or revoked) or refuses the read; WARN when Meta cannot be reached, or the token or META_IG_USER_ID is unset.
    N/A (omitted) when Instagram tags are measured by nothing (no Graph credential, no scrape account). Never echoes the
    token."""
    from fanops.errors import redact
    from fanops.hashtag_scrape_policy import _SCRAPE_DAY_BUDGET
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
            hint=f"{missing} unset — Instagram tags are measured only through Safari, {_SCRAPE_DAY_BUDGET} names a day "
            "for each login; paste a long-lived token into ~/FanOps/.env",
        )
    try:
        check_graph_token(cfg)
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


def _route_checks(accts: Accounts) -> list[dict]:
    """One row per active YouTube channel, connected or not, and one per other channel that is not connected. WARN, never
    FAIL: every other channel keeps publishing, and validate() (which blocks runs) does not see it."""
    rows = []
    for a in accts.active():
        for p in a.platforms:
            if p is Platform.youtube and accts.channel_provider_if_ready(a.handle, p):
                rows.append(_check(f"{a.handle}/youtube connected to the YouTube API", True))
            elif p is Platform.youtube or accts.effective_provider(a.handle, p) is None:
                hint = "see README.md, Connecting YouTube" if p is Platform.youtube else "see docs/GOLIVE.md, Path A"
                rows.append(
                    _check(f"{a.handle}/{p.value} {not_connected_note(a.handle, p)}", severity="warn", hint=hint)
                )
    return rows


_QUESTION_TICKS = 2  # claude has had two turns to answer an open question that is older than this


def backlog_grace_s(interval_s: int) -> int:
    """Seconds a due post may sit before it is a backlog: two daemon ticks.

    `publish_due` re-slots rows older than this. `_due_posts_check` counts the same window."""
    return 2 * int(interval_s)


def _pump_check(pump: PumpState) -> dict:
    label = "the pump runs"
    if pump.alive:
        return _check(label, severity="info", hint=str(pump))
    severity = "warn" if pump.word is PumpWord.paused else "fail"
    return _check(label, severity=severity, hint=f"{pump} — {PUMP_REMEDY[pump.word]}")


def _due_posts_check(cfg: Config, led: Ledger, accounts: Accounts) -> dict:
    """Every queued post has gone out by its time, give or take two turns of the pump. A post that `publish_due` leaves
    queued on purpose is counted apart: its clip is retired, its account not in use, its login refused, its channel without
    a provider, or its caption or hashtags are not ready (`send_hold`)."""
    from fanops.caption_compose import send_hold
    from fanops.tag_line import load_reads
    from fanops.timeutil import is_due_or_past, parse_iso

    now, grace = cfg.host.now(), backlog_grace_s(daemon.tick_s(cfg))
    reads = load_reads(cfg)
    queued = led.posts_in_state(PostState.queued)
    late: list[float] = []
    parked = lineage = refused = held = unprovided = 0
    for p in queued:
        if not is_due_or_past(p.scheduled_time, now):
            continue
        try:
            due_age = (now - parse_iso(p.scheduled_time or "")).total_seconds()
        except (ValueError, TypeError):
            due_age = grace + 1  # unparseable due time counts as stale-past (mirrors is_due_or_past)
        if due_age <= grace:
            continue
        if not led.can_promote(p):
            lineage += 1
        elif accounts.non_active_row(p.account) is not None:
            parked += 1
        elif p.error_kind is ErrorKind.auth:  # `_refused_logins_check` names it
            refused += 1
        elif send_hold(cfg, led, p, reads=reads, now=now) is not None:
            held += 1
        elif accounts.effective_provider(p.account, p.platform) is None:
            unprovided += 1
        else:
            late.append(due_age / 3600.0)
    return _check(
        "due posts go out",
        not late,
        f"{len(late)} should have gone out (up to {max(late, default=0):.1f}h ago); of the {len(queued)} queued, "
        f"{parked} wait for an account that is not in use, {lineage} belong to a retired clip, {refused} stand behind a "
        f"refused login, {held} are held and {unprovided} have a channel without a provider",
    )


def _refused_logins_check(cfg: Config) -> dict:
    """The posts that wait because a provider refused their login."""
    refused = refused_logins(cfg, Ledger.counts(cfg).refused)
    waits = (f"{n} post{'s wait' if n != 1 else ' waits'}: {said}" for said, n in refused.items())
    return _check("every provider accepts its login", not refused, "; ".join(waits))


def _queued_live_destination_check(led: Ledger, accounts: Accounts) -> dict:
    """The queued posts of an account that is not in use, past their time or not: how many, and the oldest."""
    by_handle: dict[str, list[str]] = {}
    for post in led.posts_in_state(PostState.queued):
        row = accounts.non_active_row(post.account)
        if row is not None:
            by_handle.setdefault(row.handle, []).append(post.scheduled_time or "")
    parts: list[str] = []
    for handle, times in sorted(by_handle.items()):
        oldest = min(filter(None, times), default="unscheduled")
        parts.append(f"{handle}: {len(times)} queued, oldest {oldest}")
    label = "every queued post has a live destination"
    return _check(label, severity="warn", hint="; ".join(parts)) if parts else _check(label)


def _source_files_check(led: Ledger) -> dict:
    """Every source the ledger keeps has its working copy (`Source.source_path`) on disk.

    A source whose file is gone renders nothing: its decided moments wait (`render_skipped source_missing`)
    and its clips that lack their hook are never re-rendered, so the posts `hook_unburned` holds stay held.
    WARN, one part per missing source, by its length and size (ingest keeps no file name), and what waits on it.
    Dropping the same file into the inbox again puts it back (`ingest.stage_inbox_candidates`). Retired
    sources are not counted."""
    from fanops.clip import _source_on_disk
    from fanops.models import ClipState, MomentState, SourceState

    label = "every source file is on disk"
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


def _deploy_code_check(cfg: Config, pump: PumpState) -> dict | None:
    """The pump runs what is on disk, and that is what was merged (origin/main as last fetched). The keeper brings both about
    within two of its runs, unless it has to leave the pump alone. No row while no pump runs."""
    if pump.pid is None:
        return None
    disk, merged = daemon._version_signal(cfg)[0], daemon.merged_code(cfg)
    why = daemon.stale_code_reason(pump.commit, disk)
    if merged is not None and merged.commit != disk:
        why = f"{merged.commit[:12]} is merged but disk is {(disk or 'unknown')[:12]}"
    label = "the pump runs the merged code"
    soon = merged is not None and cfg.host.now() - merged.at <= timedelta(seconds=2 * daemon.KEEPER_POLL_INTERVAL_S)
    if why is None or soon or daemon._leave_pump_alone(cfg, daemon.pump_job(cfg)):
        return _check(label)
    return _check(label, False, f"{why} — `fanops daemon ensure` puts it right, or says what is in the way")


def _publishing_note(cfg: Config, deps: list) -> str:
    return f"publishing: {sending_backend_label(cfg, deps)}" + (" (LIVE)" if cfg.is_live else " (nothing is sent)")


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


def _tag_counting_checks(cfg: Config, led: Ledger, now: datetime) -> list[dict]:
    """One row per platform FanOps counts tags on (TikTok, YouTube), judged on the outcome, not on stop records
    alone: the names unsent posts need (`tag_line.demand`), each fresh / waiting / due / zero, the last successful
    count (its `sources` stamp; for a store written before that stamp, its newest reading), and the recorded stop.
    No row when nothing needs a name. FAIL only while a queued post on that platform is
    held for its tags (`send_hold`) and the cause will not clear on its own: a `tag_activity.lasting` stop, a missing
    YouTube key, or due names with no successful count for `_COUNT_FAIL_AFTER`. WARN: any recorded stop or missing key, or due names with no success for `_COUNT_WARN_AFTER`.
    A pause is INFO: counting stops with the pipeline by design."""
    from fanops.caption_compose import send_hold
    from fanops.pipeline_run import paused
    from fanops.tag_activity import NAMES, _ts, count_summary, counting_source, counting_stop, lasting
    from fanops.tag_line import TAGS_INCOMPLETE, demand, load_reads
    from fanops.timeutil import iso_z

    reads, is_paused = load_reads(cfg), paused(cfg)
    rows = []
    for plat, name in NAMES.items():
        needed = demand(cfg, led, plat)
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


# A sensor whose file or value cannot be read.
_SENSOR_ERRORS = (*CONTROL_FILE_ERRORS, TypeError, ValueError)


def _question_check(cfg: Config) -> dict:
    """The open questions to claude. A fresh one is the usual state of a video in work; one that is older than two turns of
    the pump was put to claude and not answered."""
    label = "claude answers the open questions"
    opened = [at for at, _, _ in pending_gates(cfg)]  # one without a readable time comes first
    if not opened:
        return _check(label)
    if opened[0] is None:
        hint = f"{opened.count(None)} question(s) without a readable `opened_at`: nobody can say how long they wait"
        return _check(label, severity="unknown", hint=hint)
    age = max(0.0, cfg.host.now().timestamp() - opened[0])
    late = age > _QUESTION_TICKS * daemon.tick_s(cfg)
    hint = f"{len(opened)} open, the oldest for {int(age // 60)} min"
    return _check(
        label,
        severity="fail" if late else "info",
        hint=f"{hint} — the `responder` lines of run.log say why claude does not answer" if late else hint,
    )


def _source_checks(cfg: Config, led: Ledger) -> list[dict]:
    """The videos that stand still until the operator does something."""
    failed = source_backlog(led, cfg).recoverable
    parked = sum(1 for src in led.sources.values() if src.meta.get("pending_reopen"))
    return [
        _check("no video has failed", not failed, f"{failed} failed — read why and resume them on the Library page"),
        _check(
            "no winner waits to be made again",
            severity="warn" if parked else "ok",
            hint=f"{parked} video(s) wait for your word to make more of a post that did well — release them on the Make page",
        ),
    ]


def _instagram_wait_check(cfg: Config) -> dict:
    """Whether a login can be asked for hashtags now, and the honest remedy when none can."""
    from fanops.hashtag_scrape_policy import _COOLDOWN_UNREADABLE_REMEDY, _OUTAGE_REMEDY, _read_active_cooldown

    label = "an Instagram login can be asked for hashtags"
    try:
        cool = _read_active_cooldown(cfg, cfg.host.now())
    except ControlFileError as e:  # no login is asked until the operator repairs the file
        return _check(label, False, f"none can: {e} — {_COOLDOWN_UNREADABLE_REMEDY}")
    if not cool:
        return _check(label)
    until = f" until {cool['until']}" if cool["until"] else ""
    remedy = _OUTAGE_REMEDY.get(cool["reason"], "it ends on its own")
    return _check(label, severity="warn", hint=f"none can ({cool['reason']}){until} — {remedy}")


def _breaker_check(cfg: Config) -> dict:
    """After a refusal for rate, quota or login every call to claude waits, then one tries. WARN: it clears itself."""
    from fanops.llm import breaker_hold

    label, held = "calls to claude are not held", breaker_hold(cfg)
    if not held:
        return _check(label)
    why = (
        "claude is not signed in on your Claude plan (run `claude auth login`)"
        if held.get("login")
        else "the LLM refused for rate or quota"
    )
    hint = (
        f"{why}; LLM calls wait until {held.get('until')}, then one call probes — {held.get('reason') or 'rate limit'}"
    )
    return _check(label, severity="warn", hint=hint[:300])


def _setup_checks(cfg: Config) -> list[dict]:
    """What has to be installed and written before anything can be made."""
    package = cfg.host.package("faster_whisper") is not None
    return [
        _env_settings_check(cfg),
        *(
            _check(f"{tool} on PATH", cfg.host.which(tool) is not None, f"install {tool} (brew install ffmpeg)")
            for tool in ("ffmpeg", "ffprobe")
        ),
        _check(
            "faster-whisper importable ([asr] extra)",
            package,
            "python3.12 -m venv .venv && .venv/bin/pip install -e '.[asr]' — "
            "required. Transcribe refuses without it; there is no whisper CLI fallback",
        ),
        _check(
            "yt-dlp on PATH (only for `fanops pull <url>`)", cfg.host.which("yt-dlp") is not None, "pip install yt-dlp"
        ),
        _check(
            "brand brief present (context.md)",
            _brief_ok(cfg),
            f"create {cfg.context_path} — it steers every clip/caption; without it the engine runs UNGROUNDED",
        ),
    ]


def _account_checks(cfg: Config, accounts: Accounts, unreadable: str | None) -> list[dict]:
    """accounts.json and personas.json can be read, every active channel has its id, and a live system has a channel."""
    problems = [unreadable] if unreadable else accounts.validate()
    rows = [
        _check(
            "accounts.json valid (every active channel mapped to an id)",
            not problems,
            "; ".join(problems) + " — adopt each channel in the Studio Go-Live tab",
        ),
        *_route_checks(accounts),
    ]
    try:
        persona_problems = Personas.load(cfg).validate()
    except CONTROL_FILE_ERRORS as e:
        persona_problems = [str(e)[:160]]
    rows.append(
        _check(
            "personas.json valid (malformed rows skipped loud)",
            not persona_problems,
            "; ".join(persona_problems) + " — fix the row in personas.json",
        )
    )
    if cfg.is_live:
        half = half_live_state(cfg)
        rows.append(_check("live route exists (FANOPS_LIVE=1 actually publishes)", not half.is_half_live, half.hint))
    return rows


def build_health_report(cfg: Config) -> HealthReport:
    """Everything that can keep FanOps from working. The ledger, the accounts and the pump are each asked once."""
    deps, pump = system_health(cfg), pump_state(cfg)
    accounts, unreadable = load_accounts_safe(cfg)
    checks = [*_setup_checks(cfg), *_account_checks(cfg, accounts, unreadable)]
    notes = [_publishing_note(cfg, deps)]

    def ask(about: str, rows: Callable[[], dict | list[dict] | None]) -> None:
        try:
            said = rows()
        except _SENSOR_ERRORS as e:
            hint = f"cannot be read ({type(e).__name__}: {str(e)[:120]})"
            said = _check(f"{about} can be read", severity="unknown", hint=hint)
        checks.extend(said if isinstance(said, list) else [said] if said else [])

    ask("the Instagram logins", lambda: _hashtag_scrape_check(cfg))
    ask("Meta's hashtag search", lambda: _instagram_graph_check(cfg))
    ask("the pump", lambda: _pump_check(pump))
    ask("the pump's code", lambda: _deploy_code_check(cfg, pump))
    ask("the open questions", lambda: _question_check(cfg))
    ask("the wait of the Instagram logins", lambda: _instagram_wait_check(cfg))
    ask("the hold on claude", lambda: _breaker_check(cfg))
    ask("the other launchd jobs", lambda: _sibling_launchd_checks(cfg))
    ask("the Studio", lambda: _studio_resident_check(cfg))
    ask("the data folder", lambda: _unknown_files_check(cfg))
    try:
        led = Ledger.load(cfg)
    except LEDGER_ERRORS as e:
        checks.append(_check("the ledger can be read", False, str(e)[:160]))
        return HealthReport(checks, notes, deps)
    ask("the due posts", lambda: _due_posts_check(cfg, led, accounts))
    ask("the refused logins", lambda: _refused_logins_check(cfg))
    ask("the queued posts", lambda: _queued_live_destination_check(led, accounts))
    ask("the source files", lambda: _source_files_check(led))
    ask("the videos", lambda: _source_checks(cfg, led))
    ask("the hashtag counts", lambda: _tag_counting_checks(cfg, led, cfg.host.now()))
    if waiting := led.state_histogram().get(PostState.awaiting_approval, 0):
        # Expected, so no row: nothing is published without a person's yes.
        notes.append(f"approval backlog: {waiting} post(s) awaiting your approval in Review")
    return HealthReport(checks, notes, deps)


def _unknown_files_check(cfg: Config) -> dict:
    names = unknown(cfg)
    return _check(
        "every file in the data folder is FanOps' own",
        severity="warn" if names else "ok",
        hint=f"it does not know, and never deletes: {', '.join(names)} — delete them yourself, or move them elsewhere",
    )


def _studio_resident_check(cfg: Config) -> dict | None:
    """KeepAlive Studio resident: plist-on-disk + not-loaded alarm. Omitted when never installed."""
    st = daemon.studio_agent_status(cfg)
    if not st.get("installed"):
        return None
    lbl = "launchd Studio resident loaded (KeepAlive, localhost cockpit)"
    if st.get("alarm"):
        return _check(lbl, False, f"{st['verdict']} — reload with `fanops studio --install`")
    return _check(lbl, True, "")


def _sibling_launchd_checks(cfg: Config) -> list[dict]:
    """M2-D: poll-timer siblings share M2-C's plist-on-disk + not-loaded alarm. N/A when not installed."""
    from fanops import daemon_siblings

    checks: list[dict] = []
    for sib in daemon_siblings.sibling_agents_status(cfg):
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


class SetupState(StrEnum):
    """How far the setup has come. Worked out whenever it is asked, never stored."""

    NOT_CONFIGURED = "NOT_CONFIGURED"
    CONFIGURED = "CONFIGURED"
    CONNECTED = "CONNECTED"  # Zernio has a key, and no channel can publish yet
    READY = "READY"  # a channel could send; publishing is not switched on
    LIVE = "LIVE"


def _brief_ok(cfg: Config) -> bool:
    try:
        return bool(cfg.context_path.read_text().strip()) if cfg.context_path.exists() else False
    except OSError:
        return False


def setup_state(cfg: Config) -> SetupState:
    accounts, unreadable = load_accounts_safe(cfg)
    if not _brief_ok(cfg) or unreadable or accounts.validate():
        return SetupState.NOT_CONFIGURED
    if cfg.zernio_api_key is None:
        return SetupState.CONFIGURED
    if not accounts.live_ready_channels():
        return SetupState.CONNECTED
    return SetupState.LIVE if cfg.is_live else SetupState.READY


def setup_next_action(cfg: Config, led: Ledger) -> str:
    """The operator's next step."""
    if failed := source_backlog(led, cfg).recoverable:
        return f"{failed} source(s) need attention — run `fanops status` then Resume/Reset in Studio Make"
    state = setup_state(cfg)
    if state is SetupState.NOT_CONFIGURED:
        if not _brief_ok(cfg):
            return f"create {cfg.context_path} — it steers every clip/caption"
        accounts, unreadable = load_accounts_safe(cfg)
        problems = [unreadable] if unreadable else accounts.validate()
        return "; ".join(problems) + " — adopt each channel in the Studio Go-Live tab"
    return {
        SetupState.CONFIGURED: "enter the Zernio key (Studio > Go Live)",
        SetupState.CONNECTED: "adopt a channel (Studio > Go Live > Discover)",
        SetupState.READY: "go live when ready (Studio > Go Live)",
        SetupState.LIVE: "operating — run `fanops run` or open the Studio",
    }[state]
