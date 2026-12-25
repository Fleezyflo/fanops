"""What `fanops --help` offers, read the way an operator reads it."""

import argparse
import re

import pytest

from fanops.cli_parser import build_parser


def _commands(capsys, *path: str) -> list[str]:
    """Every command below `path`, spelled as it is typed."""
    with pytest.raises(SystemExit):
        build_parser().parse_args([*path, "--help"])
    usage = capsys.readouterr().out.partition("\n\n")[0]
    below = re.search(r"\{([^}]*)\}\s+\.\.\.", usage)
    if below is None:
        return [" ".join(path)]
    return [found for name in below[1].split(",") for found in _commands(capsys, *path, name)]


_ALL = """\
audit tail
bulk-send-to-review
config
daemon ensure
daemon install
daemon status
daemon stop
doctor
gc
hashtags activity
hashtags renominate
hashtags scrape-login
lever docs
pause
posts recaption
pull
reconcile
repost
resolve
restore
resume
retag-live
retire-source
retry-source
run
status
studio
unhold
youtube connect
"""


def test_the_command_list(capsys):
    assert sorted(_commands(capsys)) == _ALL.splitlines()


def test_every_command_has_a_handler():
    def leaves(parser):
        groups = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        return [leaf for g in groups for p in g.choices.values() for leaf in leaves(p)] if groups else [parser]

    handlers = [p.get_default("func") for p in leaves(build_parser())]
    assert len(handlers) == len(_ALL.splitlines()) and all(map(callable, handlers))
