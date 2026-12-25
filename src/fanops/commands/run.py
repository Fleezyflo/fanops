"""`fanops run`, one pass of the pump or its endless loop, and its brake: `pause`, `resume`."""

from __future__ import annotations

import argparse
import json
import sys
from functools import partial

from fanops import cli_run, daemon
from fanops.accounts import Accounts
from fanops.config import Config
from fanops.health import refresh_runtime_snapshots
from fanops.log import get_logger
from fanops.pipeline_run import _paused_path, set_paused
from fanops.runner import Step, run_steps


def add(sub) -> None:
    p = sub.add_parser("run", help="make, send and measure whatever is due, once")
    p.add_argument("--loop", action="store_true", help="resident outer loop: re-run each --interval")
    p.add_argument("--interval", default="10m", help="sleep between --loop iterations (e.g. 10m, 90s)")
    p.set_defaults(func=cmd_run)
    p_pause = sub.add_parser(
        "pause", help="stop the unattended pump and all publishing (survives restarts; other operator verbs still run)"
    )
    p_pause.set_defaults(func=cmd_pause)
    p_resume = sub.add_parser("resume", help="clear the pause marker")
    p_resume.set_defaults(func=cmd_resume)


def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    if rc := _check_accounts(cfg):
        return rc
    if args.loop:
        try:
            interval = daemon.parse_interval(args.interval)
        except (RuntimeError, ValueError, OSError) as e:
            print(f"run: {e}", file=sys.stderr)
            return 2
        # The loop does not restart itself for new code: a pump that hangs, or that fails before it gets there, could
        # not. The keeper, a process of its own, compares the commit each turn names with the one on disk, and restarts
        # the pump (`daemon.ensure`).
        while True:
            cfg.read_env_file()  # what the operator changed since the last turn
            _tick(cfg)
            cfg.host.sleep(interval)
    return _pass(cfg)


def cmd_pause(cfg: Config, args: argparse.Namespace) -> int:
    """The unattended pump stands down and nothing publishes by any path, until `resume`. The other commands still run."""
    set_paused(cfg, True)
    get_logger(cfg)("pause", "-", "paused", marker=str(_paused_path(cfg)))
    return 0


def cmd_resume(cfg: Config, args: argparse.Namespace) -> int:
    set_paused(cfg, False)
    get_logger(cfg)("pause", "-", "resumed", marker=str(_paused_path(cfg)))
    return 0


def _check_accounts(cfg: Config) -> int:
    """Fail a run early if the active-account config is unusable (README promise: an empty
    account_id on an active account is caught before a run, never reaching the backend).
    Returns 0 when clean, else prints the problems and returns 2."""
    problems = Accounts.load(cfg).validate()
    if problems:
        print("accounts.json has problems:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 2
    return 0


def _tick(cfg: Config) -> None:
    """One turn of the loop. What fails in it is logged, and the next turn tries again. Its first line names the commit this
    process runs, so the keeper knows a fresh pump within seconds, and its last line ends it (`daemon.pump_lines`)."""
    log = get_logger(cfg)
    log("run", "-", "tick", code=cli_run.running_code_sha(cfg))
    run_steps(
        cfg,
        (
            Step("keeper", daemon.ensure_keeper_loaded),  # it cannot reload itself when unloaded
            Step("snapshots_before", refresh_runtime_snapshots),
            Step("pass", partial(_pass, origin="loop")),
            Step("snapshots_after", refresh_runtime_snapshots),
        ),
    )
    log("run", "-", "done")


def _pass(cfg: Config, *, origin: str | None = None) -> int:
    """One pass, printed, with a heartbeat when it was a whole one. Returns the exit code: 1 while something waits for the
    operator (a step that was not done, a question nobody answers, a refused login), 0 after a pause or a finished pass."""
    s = cli_run.cmd_run_pass(cfg)
    if note := cli_run.gates_blocked_note(s):
        print(note, file=sys.stderr)
    if not s["undone"]:
        _heartbeat(cfg, s, origin=origin)
    print(s)
    return 1 if s["undone"] or s["auth_refused"] or note else 0


def _heartbeat(cfg: Config, s: dict, *, origin: str | None = None) -> None:
    """One line after every whole pass, printed for cron and mail (flushed: launchd reads a pipe) and in run.log. Its time
    moves on even when nothing was published, so a monitor can tell an idle pump from a dead one. `origin='loop'` marks
    the passes of the resident pump."""
    hb = cli_run.heartbeat_dict(cfg, s)
    print(json.dumps(hb), flush=True)
    cli_run.heartbeat_log(cfg, hb, origin=origin)
