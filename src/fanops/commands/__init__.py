"""The commands of `fanops`, in groups. Each stands here once: a group's `add` gives the command its words and its options,
next to the function that runs it, `(cfg, args) -> exit code`."""

from __future__ import annotations

import argparse
from typing import Protocol


class Group(Protocol):
    """Where commands are added: what `ArgumentParser.add_subparsers` returns."""

    def add_parser(self, name: str, *, help: str = ...) -> argparse.ArgumentParser: ...
