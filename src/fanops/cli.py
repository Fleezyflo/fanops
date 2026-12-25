"""The start of every `fanops` command: `main` reads the environment, runs the command's function (`fanops.commands`) and
turns what it raises into an exit code."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from fanops import daemon
from fanops.cli_parser import build_parser
from fanops.config import Config
from fanops.errors import ControlFileError, DownloadError, LockBusyError, RunBusyError, ToolchainMissingError
from fanops.log import configure, get_logger, init_sentry


def main(argv: list[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    parser = build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    named = env.get("FANOPS_ROOT")
    root = Path(named).expanduser().resolve() if named else Path.cwd()
    if not named and not (root / "MohFlow-FanOps").is_dir():
        print(f"ERROR: no FanOps data in {root} -- set FANOPS_ROOT to its folder, or cd there.", file=sys.stderr)
        return 2
    cfg = Config(root, env=env)
    cfg.read_env_file()
    pinned = None if named else daemon.root_divergence(cfg)
    if pinned is not None:  # this folder is not the daemon's
        print(
            f"ERROR: FanOps is operating on {cfg.root} (the current folder) but the installed daemon "
            f"is pinned to {pinned} -- export FANOPS_ROOT={pinned} or cd there so this command reads "
            f"the same ledger.",
            file=sys.stderr,
        )
        if not (args.cmd == "daemon" and args.dae_cmd == "status"):  # which prints both folders
            return 2
    else:  # a diverged root is not the live one: a log line there would start a second data tree
        # Every process starts here, the launchd pump (`fanops run --loop`) and the keeper included.
        configure(cfg)
        init_sentry(cfg)
        if args.cmd in ("run", "studio"):  # the two that stay
            get_logger(cfg)("config", "-", "root", root=cfg.root)
    return run_command(cfg, args)


def run_command(cfg: Config, args: argparse.Namespace) -> int:
    """Run one parsed command and return its exit code. What the operator can repair is one line on stderr and exit code 2: a
    control file nobody can read, a program that is missing, a download that failed. While another FanOps process holds the
    ledger or the run it is exit code 1, and trying again helps."""
    try:
        return args.func(cfg, args)
    except (ControlFileError, ToolchainMissingError, DownloadError) as e:
        print(str(e), file=sys.stderr)
        return 2
    except (LockBusyError, RunBusyError) as e:
        print(str(e), file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired as e:  # of `pull`'s download; every other program's own caller handles its timeout
        tool = e.cmd[0] if isinstance(e.cmd, (list, tuple)) and e.cmd else str(e.cmd)
        print(f"{tool} timed out after {e.timeout:.0f}s — check the network/file and re-run", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
