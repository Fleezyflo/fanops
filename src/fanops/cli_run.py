"""One pass of the pump (`fanops run`): its steps (`STEPS`), what they left, and the heartbeat after a whole one."""

from __future__ import annotations

from datetime import UTC, datetime

import fanops
from fanops import daemon
from fanops.adjust import amplify, classify_outcomes
from fanops.config import Config
from fanops.errors import AuthError
from fanops.fanops_account_stats import refresh_account_stats_if_due
from fanops.hashtag_refresh import measure_instagram
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import PostState
from fanops.pipeline import FIRST_STEPS, _heal_hookless_clips, make_clips, pending_gate_count, run_pass
from fanops.pipeline_run import paused, run_lease
from fanops.responder import get_responder
from fanops.runner import Step
from fanops.source_tags_shortlist import name_next_source
from fanops.tag_activity import measure_activity_if_due
from fanops.tag_line import judge_relevance_if_due, log_waiting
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
    are fetched without the ledger lock, which may take half a minute; what came back is applied in one transaction."""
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


def _numbers(cfg: Config) -> dict:
    """`learn_pass`, while a channel can publish. A refused login leaves the numbers for the next pass."""
    if not cfg.is_live_backend:
        return {}
    try:
        learn_pass(cfg)
    except AuthError as e:
        get_logger(cfg)("learn", e.login, "auth_refused", level="error", provider=e.provider, err=str(e))
        return {"auth_refused": {e.login: str(e)}}
    return {}


def _answer_and_make(cfg: Config) -> None:
    """Answer the open questions, make what the answers allow, and again while a question is open. One responder and one
    set of refused clips serve the whole pass: what failed is not tried again in a later round, so its tries count passes."""
    with run_lease(cfg):
        responder = get_responder(cfg)
        refused: set[str] = set()
        for _ in range(10):
            responder.answer_pending(cfg)
            make_clips(cfg, refused)
            if not pending_gate_count(cfg):
                return


# One pass of the pump, in this order. A step that fails stops only those that need it (`runner.run_steps`).
STEPS = (
    *FIRST_STEPS,
    Step("make", _answer_and_make, needs=("accounts", "ledger")),
    Step("heal_hooks", _heal_hookless_clips, needs=("ledger",)),
    Step("numbers", _numbers, needs=("accounts", "ledger")),
    # The three hashtags of the waiting posts: name a video, decide which of its names each of its clips names, count
    # these names on each platform, and say how many posts still wait.
    Step("name_video", name_next_source, needs=("ledger",)),
    Step("judge_names", judge_relevance_if_due, needs=("ledger",)),
    Step("measure_instagram", measure_instagram, needs=("ledger",)),
    Step("measure_others", measure_activity_if_due, needs=("ledger",)),
    Step("count_waiting", log_waiting, needs=("ledger",)),
    Step("account_numbers", refresh_account_stats_if_due, needs=("accounts",)),
)


def cmd_run_pass(cfg: Config) -> dict:
    """One pass of the pump, summed up. While the operator's pause is on it does nothing and does not take the run lease,
    so `fanops advance` by hand stays free; its summary is that of a pass with nothing left to do."""
    if paused(cfg):
        get_logger(cfg)("run", "-", "paused")
        return {"paused": True, "awaiting": {}, "auth_refused": {}, "undone": {}}
    s = run_pass(cfg, STEPS)
    if gates_blocked_note(s):
        get_logger(cfg)("run", "-", "gates_blocked", **s["awaiting"])
    return s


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
    """What the heartbeat says of a pass."""
    return {
        "heartbeat": datetime.now(UTC).isoformat(),
        "fanops_version": fanops.__version__,
        "published_in_run": s.get("published_in_run", 0),
        # UNCONDITIONAL, unlike `origin`: a monitor telling "paused" from "dead" needs the key on EVERY
        # line — a key present only when true makes its absence ambiguous between "not paused" and "old code".
        "paused": bool(s.get("paused", False)),
        "last_published_age_hours": s.get("last_published_age_hours"),
        "code": running_code_sha(cfg),
    }


def heartbeat_log(cfg: Config, hb: dict, *, origin: str | None = None) -> None:
    """Append heartbeat to run.log via get_logger (follows the stdout print in cli._heartbeat)."""
    fields = dict(hb)
    if origin:
        fields["origin"] = origin
    get_logger(cfg)("heartbeat", "-", "ok", **fields)
