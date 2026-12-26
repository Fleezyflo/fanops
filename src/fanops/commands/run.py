"""`fanops run`, one pass of the pump or its endless loop, and its brake: `pause`, `resume`."""

from __future__ import annotations

import argparse
import sys
from functools import partial

from fanops import cli_run, daemon, launchd
from fanops.accounts import Accounts
from fanops.commands import Group
from fanops.config import Config
from fanops.health import refresh_dep_snapshot
from fanops.log import get_logger, state
from fanops.pipeline import RunSummary
from fanops.pipeline_run import paused_path, set_paused
from fanops.runner import Step, run_steps
from fanops.settings import Settings


def add(sub: Group) -> None:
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
    """One pass, summed up on the terminal, or the pump's loop, which says everything in run.log. The exit code of a pass is
    1 while something waits for the operator (a step that was not done, a question nobody answers, a refused login)."""
    if rc := _check_accounts(cfg):
        return rc
    if args.loop:
        try:
            interval = launchd.parse_interval(args.interval)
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
    s = _pass(cfg)
    if note := cli_run.gates_blocked_note(s):
        print(note, file=sys.stderr)
    print(s)
    return 1 if s["undone"] or s["auth_refused"] or note else 0


def cmd_pause(cfg: Config, args: argparse.Namespace) -> int:
    """The unattended pump stands down and nothing publishes by any path, until `resume`. The other commands still run."""
    set_paused(cfg, True)
    get_logger(cfg)("pause", "-", "paused", marker=str(paused_path(cfg)))
    return 0


def cmd_resume(cfg: Config, args: argparse.Namespace) -> int:
    set_paused(cfg, False)
    get_logger(cfg)("pause", "-", "resumed", marker=str(paused_path(cfg)))
    return 0


def _check_accounts(cfg: Config) -> int:
    """Stop a run whose accounts.json has a mistake (`Accounts.validate`): 0 when it has none, else 2, with each one printed.
    A channel that is not connected yet is no mistake."""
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
    log("run", "-", "tick", code=cfg.host.running_code)
    if unknown := sorted(cfg.env_file.keys() - Settings.model_fields.keys()):
        state(cfg, "config", ".env", "unknown", names=", ".join(unknown), hint="nothing reads these names")
    run_steps(
        cfg,
        (
            Step("keeper", daemon.ensure_keeper_loaded),  # it cannot reload itself when unloaded
            Step("snapshots_before", refresh_dep_snapshot),
            Step("pass", partial(_pass, origin="loop")),
            Step("snapshots_after", refresh_dep_snapshot),
        ),
    )
    log("run", "-", "done")


def _pass(cfg: Config, *, origin: str | None = None) -> RunSummary:
    """One pass, with a heartbeat in run.log when it was a whole one."""
    s = cli_run.cmd_run_pass(cfg)
    if not s["undone"]:
        cli_run.heartbeat(cfg, s, origin=origin)
    return s
