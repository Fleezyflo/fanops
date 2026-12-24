"""CLI run loop — respond+advance converge, learning passes, heartbeat (extracted from cli.py, SA-C8-4).

Public callers and tests should continue to import run-loop symbols from ``fanops.cli``; this module is
the implementation home for the unattended ``fanops run`` pump.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import fanops
from fanops import daemon
from fanops.adjust import amplify, classify_outcomes
from fanops.config import Config
from fanops.errors import AuthError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import PostState
from fanops.track import _default_list_posts, pull_metrics


def gates_blocked_note(s) -> str | None:
    """A LOUD note when the run loop ends with gates still awaiting — distinguishes 'all blocked'
    from 'nothing to do' (which the bare summary buries). None when converged / no status, so the
    caller can `if (note := ...)` unconditionally."""
    aw = (s or {}).get("awaiting", {})
    # WS2 (audit x-f2): EVERY agent gate blocks downstream work — moments (pick) blocks the hook gate,
    # moment_hooks blocks the clip/caption stages, captions blocks crosspost. Iterate the awaiting dict itself
    # (built from pipeline.GATE_KINDS) so a stuck gate (the bug) — or any future gate — raises the same loud
    # signal; a hardcoded subset let a wedged gate read as converged. (P11/MOL-152: moment_casting is gone.)
    open_gates = {k: v for k, v in aw.items() if v}
    if open_gates:
        detail = " ".join(f"{k}={v}" for k, v in open_gates.items())
        return (
            f"gates STILL BLOCKED after the run loop: {detail} — the responder is not clearing "
            f"them (claude not signed in? rate limit? repeated validation failures? run `fanops doctor`)"
        )
    return None


def learn_pass(cfg: Config, *, window: str = "30d") -> None:
    """Pull the numbers of live posts, then re-open the source of a winner if the operator switched that on. The numbers
    are fetched without the ledger lock, which may take half a minute; what came back is applied in one transaction.
    A failure is raised, and the tick stops there."""
    led0 = Ledger.load(cfg)
    pollable_posts = [
        p
        for p in led0.posts.values()  # P3: published OR analyzed (re-pollable)
        if p.submission_id and p.state in (PostState.published, PostState.analyzed)
    ]
    rows = list(
        _default_list_posts(cfg, posts=pollable_posts)(window)
    )  # network, NO lock held (per-post backend routing)
    with Ledger.transaction(cfg) as led:
        led = pull_metrics(led, cfg, list_posts=lambda _w: rows, window=window)
        winners = classify_outcomes(led, per_surface=cfg.adjust_per_surface)
        if cfg.learn_amplify:
            before = {sid: int(s.meta.get("amplify_count", 0)) for sid, s in led.sources.items()}
            led = amplify(led, cfg, winners)
            fired = [sid for sid, s in led.sources.items() if int(s.meta.get("amplify_count", 0)) > before.get(sid, 0)]
            get_logger(cfg)("learn", "-", "amplified", sources=len(fired), winners=len(winners))
        else:
            get_logger(cfg)("learn", "-", "amplify_skipped", winners=len(winners))


def fresh_run_base_time() -> str:
    """UTC now as --base-time (matches a per-iteration resident loop advance)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class _CmdRunPassOutcome:
    status: dict
    gates_stderr: str | None = None
    learn_skip_stderr: str | None = None


def cmd_run_pass(cfg: Config, base_time: str) -> _CmdRunPassOutcome:
    """One respond+advance converge-then-learn pass. A failure in any step ends the pass at the tick boundary, `cli._tick`,
    which logs it with the functions it came through."""
    from fanops import cli
    from fanops.ig_safari_shell import reset_safari_tick_slot
    from fanops.pipeline_run import paused, run_lease

    reset_safari_tick_slot()
    # T1.3: the operator brake, checked BEFORE the lease is taken — a paused pump must not even
    # contend for the run flock, so `fanops advance` by hand stays unblocked while paused. Returning a
    # DICT (not None) is load-bearing twice over: the --loop path still emits its heartbeat (a silent
    # pause would age the completed-tick heartbeat that daemon.status, doctor and the Prometheus gauge
    # read), and the one-shot path exits 0 because a pause is not a failure. `awaiting: {}`
    # keeps gates_blocked_note quiet — no open gates, so it returns None.
    if paused(cfg):
        get_logger(cfg)("run", "-", "paused")
        return _CmdRunPassOutcome(status={"paused": True, "awaiting": {}})
    # U3c: a due demanded Instagram name takes this tick's Safari slot ahead of the lock walk in advance()
    # (a held post waits on it; tag_line reads nothing the walk's Safari visits make, and naming needs no
    # seat). Reads only and marks the slot; the remesure itself runs after advance. Nothing demanded due:
    # the lock walk goes first.
    from fanops.hashtag_refresh import refresh_store_if_due, reserve_seat_for_demand

    reserve_seat_for_demand(cfg)
    # Unattended: respond to gates, advance, repeat until no progress.
    # ONE responder serves the whole pass (built in round 1): a gate whose attempt failed is not called again
    # in a later round, so its attempt ceiling spans passes, not rounds.
    s = responder = None
    with run_lease(cfg):
        for _ in range(10):
            responder = responder or cli.get_responder(cfg)
            responder.answer_pending(cfg)
            s = cli.advance(cfg, base_time=base_time)
            # Converge only when EVERY gate is clear. any() over all awaiting kinds (moments, captions)
            # is robust to future gates too — a run that exits with any open has not produced its clips/posts.
            if not any(s["awaiting"].values()):
                break
    # B2 / MOL-960: gates still awaiting after converge → LOUD stderr + run.log; cmd_run maps this
    # to exit 1 (intentional pause keeps awaiting={} so exit stays 0).
    gates_stderr = gates_blocked_note(s)
    if gates_stderr:
        get_logger(cfg)(
            "run", "-", "gates_blocked", **s["awaiting"]
        )  # WS2: log EVERY gate kind, not just moments/captions
    learn_skip_stderr = None
    # Each step below runs once, after the converge loop. The first needs a live backend; the last four only measure.
    if cfg.is_live_backend:
        try:
            learn_pass(cfg)
        except AuthError as e:
            # A bad or rotated key is actionable, so it is named on stderr. The read path skips; only the WRITE
            # path, publish_due, halts the run.
            learn_skip_stderr = f"learn skipped: auth failure ({type(e).__name__}) — check the API key"
            get_logger(cfg)("learn", "-", "auth_error", err=f"{type(e).__name__}: {str(e)[:120]}")
    # Remeasure sidecar names at most once per cadence. A skip or an abort is logged: a missing scrape session must
    # not look like a correctly throttled tick (MOL-525).
    r = refresh_store_if_due(cfg)
    if r.get("aborted"):
        get_logger(cfg)("hashtags", "-", "store_refresh_aborted", aborted=r.get("aborted"), reason=r.get("reason", ""))
    elif r.get("refreshed"):
        get_logger(cfg)("hashtags", "-", "store_refreshed", measured=r.get("measured", 0), total=r.get("total", 0))
    elif r.get("reason") and r.get("reason") != "fresh":
        get_logger(cfg)("hashtags", "-", "store_refresh_skipped", reason=r.get("reason", ""))
    # Recent activity for candidate tags on TikTok and YouTube; Instagram is the remeasure above.
    from fanops.tag_activity import measure_activity_if_due

    measure_activity_if_due(cfg)
    # Which catalog names each unsent clip names: one source per tick, one LLM call.
    from fanops.tag_line import judge_relevance_if_due

    judge_relevance_if_due(cfg)
    from fanops.fanops_account_stats import refresh_account_stats_if_due

    r = refresh_account_stats_if_due(cfg)
    if r.get("refreshed"):
        get_logger(cfg)("account_stats", "-", "refreshed", updated=r.get("updated", 0), total=r.get("total", 0))
    return _CmdRunPassOutcome(status=s, gates_stderr=gates_stderr, learn_skip_stderr=learn_skip_stderr)


_RUNNING_CODE_SHA: tuple[str | None] | None = None  # process-lifetime snapshot; see running_code_sha


def running_code_sha(cfg: Config) -> str | None:
    """The git-HEAD SHA this pump PROCESS was loaded from, snapshotted ONCE at the loop's first tick
    attestation (before the first pass) and cached for the process's life. This is deliberately NOT
    re-read per tick: _version_signal reads the checkout's CURRENT on-disk HEAD, so after an operator
    `git pull` it would report the NEW disk SHA while this process still runs the OLD code in memory —
    which would make the keeper's drift check (attested `code` vs disk SHA) ALWAYS equal and adoption
    NEVER fire. A start-of-process snapshot is the running-code truth the keeper needs: it stays the OLD
    SHA until a restart loads the new code and a fresh process snapshots the new SHA (clearing the
    drift). Also spares a `git rev-parse` per tick."""
    global _RUNNING_CODE_SHA
    if _RUNNING_CODE_SHA is None:
        _RUNNING_CODE_SHA = (daemon._version_signal(cfg)[0],)
    return _RUNNING_CODE_SHA[0]


def heartbeat_dict(cfg: Config, s: dict) -> dict:
    """Build the heartbeat JSON payload (stdout print stays in cli.py for the print-count ratchet)."""
    from fanops import cli

    return {
        "heartbeat": datetime.now(UTC).isoformat(),
        "fanops_version": fanops.__version__,
        "published_in_run": s.get("published_in_run", 0),
        # UNCONDITIONAL, unlike `origin`: a monitor telling "paused" from "dead" needs the key on EVERY
        # line — a key present only when true makes its absence ambiguous between "not paused" and "old code".
        "paused": bool(s.get("paused", False)),
        "last_published_age_hours": s.get("last_published_age_hours"),
        "code": cli._running_code_sha(cfg),  # patch surface: tests stub fanops.cli._running_code_sha
    }


def heartbeat_log(cfg: Config, hb: dict, *, origin: str | None = None) -> None:
    """Append heartbeat to run.log via get_logger (follows the stdout print in cli._heartbeat)."""
    fields = dict(hb)
    if origin:
        fields["origin"] = origin
    get_logger(cfg)("heartbeat", "-", "ok", **fields)
