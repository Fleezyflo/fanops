"""A command line with one verb, one `type=` callback, and a second verb that another function adds."""

import argparse

from system_map_pkg import cli, helpers, pipeline, seam, web


def _positive(raw):
    """The `type=` callback: refuses a count below one."""
    count = int(raw)
    if count < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {raw}")
    return count


def cmd_go(args):
    """Greet, then run the pass `--count` times."""
    helpers.greeting()
    seam.outside(seam.Config("."))
    for pid in range(args.count):
        pipeline.run(None, pid, log=None)


def cmd_greet(args):
    """Greet."""
    helpers.greeting()


def add(sub):
    """What this group adds to the command line."""
    p_greet = sub.add_parser("greet", help="greet")
    p_greet.set_defaults(func=cmd_greet)


def main(argv=None):
    """Parse, then call the verb's handler."""
    parser = argparse.ArgumentParser(prog="shapes")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_go = sub.add_parser("go", help="run the pass")
    p_go.add_argument("--count", type=_positive, default=1)
    p_go.set_defaults(func=cmd_go)
    for group in (cli, web):
        group.add(sub)
    args = parser.parse_args(argv)
    args.func(args)
