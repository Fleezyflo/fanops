"""`fanops daemon`: FanOps as a launchd agent that survives a logout and starts again after a crash."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from functools import wraps

from fanops import daemon, launchd
from fanops.commands import Group
from fanops.config import Config
from fanops.health import PUMP_REMEDY, note_pump, pump_state
from fanops.log import get_logger, scrubber

# What a command here raises: not a Mac or a refused deploy (RuntimeError), a launchctl that is missing or fails, or an
# interval nobody can read (ValueError).
_REFUSALS = (RuntimeError, *launchd.LAUNCHCTL_ERRORS)

_Command = Callable[[Config, argparse.Namespace], int]


def add(sub: Group) -> None:
    p_daemon = sub.add_parser("daemon", help="run fanops unattended via launchd (survives logout, restarts on crash)")
    agent = p_daemon.add_subparsers(dest="dae_cmd", required=True)
    p = agent.add_parser("install", help="install + load the launchd agent (macOS)")
    p.add_argument("--interval", default="10m")
    p.set_defaults(func=cmd_install)
    p = agent.add_parser("status", help="is the pump alive, and what is it doing?")
    p.set_defaults(func=cmd_status)
    p = agent.add_parser("ensure", help="re-assert main daemon load if absent (keeper hook)")
    p.set_defaults(func=cmd_ensure)
    p = agent.add_parser("stop", help="unload the launchd agent")
    p.add_argument("--remove", action="store_true")
    p.set_defaults(func=cmd_stop)


def _says_why(command: _Command) -> _Command:
    """What it raises is one line on stderr and exit code 2."""

    @wraps(command)
    def run(cfg: Config, args: argparse.Namespace) -> int:
        try:
            return command(cfg, args)
        except _REFUSALS as e:
            print(f"daemon: {e}", file=sys.stderr)
            return 2

    return run


@_says_why
def cmd_install(cfg: Config, args: argparse.Namespace) -> int:
    interval = launchd.parse_interval(args.interval)
    res = daemon.install(cfg, interval=interval)
    print(f"daemon installed -> {res['plist']}")
    print(f"  fanops {launchd.fanops_bin()}  |  interval {interval}s  |  loaded {res['loaded']}")
    print(f"  hands-off answers pending gates with the LLM CLI (~every {interval}s).")
    print("  next: fanops daemon status   |   stop: fanops daemon stop")
    return 0


@_says_why
def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    pump, installed = pump_state(cfg), daemon.installed_root(cfg)
    print(f"fanops daemon ({launchd.PUMP_LABEL}): {pump}")
    if remedy := PUMP_REMEDY.get(pump.word):
        print(f"  {remedy}")
    if pump.pid is not None:
        print(f"  pid {pump.pid}  |  code {(pump.commit or 'not named yet')[:12]}  |  every {launchd.tick_s(cfg)}s")
    differs = "  ⚠ DIFFERS" if installed and installed != cfg.root else ""
    print(f"  this cmd root {cfg.root}  |  daemon root {installed or '(none installed)'}{differs}")
    return 0


@_says_why
def cmd_ensure(cfg: Config, args: argparse.Namespace) -> int:
    """The keeper's turn, every two minutes: it notes how it found the pump, then puts right what it can."""
    try:
        note_pump(cfg)
        res = daemon.ensure(cfg)
    except daemon.DeployRefused as e:  # launchd runs it, and nobody reads its stderr
        get_logger(cfg)("deploy", "-", "refused", level="error", err=scrubber(cfg)(str(e)))
        raise
    except _REFUSALS as e:
        get_logger(cfg)(
            "daemon", "ensure", "failed", level="error", err=scrubber(cfg)(f"{type(e).__name__}: {e}")[:300]
        )
        raise
    deps = f"; {res['deps']}" if res["deps"] else ""
    print(f"daemon ensure -> {res['label']} loaded={res['loaded']} action={res['action']}{deps}")
    return 0


@_says_why
def cmd_stop(cfg: Config, args: argparse.Namespace) -> int:
    res = daemon.stop(cfg, remove=args.remove)
    removed = "  + plist removed" if res["removed"] else ""
    if not res["stopped"]:
        print(
            f"daemon may still be loaded (label {res['label']}) — run `fanops daemon status`" + removed, file=sys.stderr
        )
        return 1
    print(f"daemon stopped (label {res['label']})" + removed)
    return 0
