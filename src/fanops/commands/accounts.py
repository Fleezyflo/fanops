"""The accounts: a YouTube channel's sign-in, an account's Instagram login in Safari, and the documents of the persona levers."""

from __future__ import annotations

import argparse
import sys

from fanops.commands import Group
from fanops.config import Config
from fanops.errors import AuthError, YouTubeApiError
from fanops.lever_docs import write_docs
from fanops.log import get_logger
from fanops.post import youtube


def add(sub: Group) -> None:
    p_youtube = sub.add_parser("youtube", help="YouTube channels, published through the YouTube Data API")
    channels = p_youtube.add_subparsers(dest="youtube_cmd", required=True)
    connect = "connect one account's YouTube channel: opens Google's consent page in the browser"
    p = channels.add_parser("connect", help=connect, description=connect)
    p.add_argument("handle")
    p.set_defaults(func=cmd_youtube_connect)
    p_lever = sub.add_parser("lever", help="persona lever reference docs (generated from the live registry)")
    levers = p_lever.add_subparsers(dest="lever_cmd", required=True)
    p = levers.add_parser("docs", help="regenerate docs/LEVERS.md + docs/LEVER-THRESHOLDS.md")
    p.set_defaults(func=cmd_lever_docs)


def cmd_youtube_connect(cfg: Config, args: argparse.Namespace) -> int:
    try:
        title, channel_id = youtube.connect(cfg, args.handle)
    except (ValueError, OSError, AuthError, YouTubeApiError) as e:
        print(f"youtube connect: {e}", file=sys.stderr)
        return 2
    print(f"{args.handle} is connected to {title} ({channel_id})")
    return 0


def cmd_lever_docs(cfg: Config, args: argparse.Namespace) -> int:
    levers, thresholds = write_docs(cfg)
    get_logger(cfg)("lever_docs", "-", "wrote", levers=str(levers), thresholds=str(thresholds))
    return 0
