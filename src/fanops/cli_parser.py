"""Everything `fanops` understands, put together from the groups in `fanops.commands`."""

from __future__ import annotations

import argparse

from fanops.commands import accounts, daemon, health, posts, run, sources, studio


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fanops")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for group in (run, health, sources, posts, accounts, daemon, studio):
        group.add(sub)
    return parser
