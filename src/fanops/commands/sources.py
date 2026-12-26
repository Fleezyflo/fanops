"""The videos: fetch one, take a failed one up again, retire one, and name one anew."""

from __future__ import annotations

import argparse
import json
import sys

from fanops.audit import write_audit
from fanops.commands import Group
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.hashtag_scrape_policy import clear_cooldown
from fanops.ig_hashtag_scrape import ScrapeUnavailable, ensure_scrape_safari, safari_profile_name
from fanops.ig_safari_shell import safari_logged_in
from fanops.ingest import archive_staged, download_url, ingest_staged, pull_stage, stage_inbox_candidates
from fanops.ledger import Ledger, snapshot_is_restorable
from fanops.log import get_logger
from fanops.pipeline import resume_source
from fanops.source_tags_sidecar import clear_catalog_at
from fanops.tag_activity import measure_activity_if_due


def _http_url(s: str) -> str:
    """The address goes to yt-dlp as it stands, so a file:// address or a text yt-dlp would read as an option is refused here."""
    if not s.startswith(("http://", "https://")):
        raise argparse.ArgumentTypeError(f"url must be http(s)://, got {s[:60]!r}")
    return s


def add(sub: Group) -> None:
    p = sub.add_parser("pull", help="fetch a video with yt-dlp and take it in")
    p.add_argument("url", type=_http_url)
    p.set_defaults(func=cmd_pull)
    p = sub.add_parser("retry-source", help="take a video that failed up again")
    p.add_argument("source_id")
    p.add_argument(
        "--from-stage",
        choices=["auto", "catalogued", "transcribed"],
        default="auto",
        help="auto keeps a transcript that is good",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="purge caches + rewind terminal sources to catalogued (requires --from-stage catalogued)",
    )
    p.set_defaults(func=cmd_retry_source)
    p = sub.add_parser(
        "retire-source", help="preview or execute source retire (cascade-deletes unshipped media; snapshot-gated)"
    )
    p.add_argument("source_id")
    p.add_argument(
        "--i-understand-this-deletes-unshipped-media",
        action="store_true",
        help="execute retire-source (requires a verified-restorable pre-retire snapshot)",
    )
    p.set_defaults(func=cmd_retire_source)
    p_names = sub.add_parser("hashtags", help="the names of each video and their recent activity")
    names = p_names.add_subparsers(dest="hashtags_cmd", required=True)
    measure = "measure due candidate tags' recent activity on TikTok and YouTube now"
    p = names.add_parser("activity", help=measure, description=measure)
    p.set_defaults(func=cmd_activity)
    anew = "re-open one source's tag names: the next tick names it again and re-judges its clips"
    p = names.add_parser("renominate", help=anew, description=anew)
    p.add_argument("source_id")
    p.set_defaults(func=cmd_renominate)
    login = "check each account's Safari Instagram login and clear its auth hold"
    p = names.add_parser("scrape-login", help=login, description=login)
    p.set_defaults(func=cmd_scrape_login)


def cmd_pull(cfg: Config, args: argparse.Namespace) -> int:
    """The download takes minutes and holds no lock; only taking in what landed does. It reads the folder of this download
    alone, so a video the operator drops into the inbox meanwhile is not taken for a part of it."""
    produced = download_url(cfg, args.url)
    staged = stage_inbox_candidates(cfg, origin="url", inbox=pull_stage(cfg), origin_paths=produced)
    with Ledger.transaction(cfg) as led:
        led, counts = ingest_staged(led, cfg, staged)
        total = len(led.sources)
    archive_staged(cfg, staged)
    print(f"pulled -> {counts.added} new ({total} total)")
    return 0


def cmd_retry_source(cfg: Config, args: argparse.Namespace) -> int:
    with Ledger.transaction(cfg) as led:
        if args.source_id not in led.sources:
            print(f"no such source: {args.source_id}", file=sys.stderr)
            return 2
        if not resume_source(led, args.source_id, from_stage=args.from_stage, force=args.force, cfg=cfg):
            st = led.sources[args.source_id].state.value
            print(
                f"retry-source {args.source_id}: not recoverable (state={st}; use --force --from-stage catalogued for terminal sources)",
                file=sys.stderr,
            )
            return 2
    print(f"retry-source {args.source_id}")
    return 0


def cmd_retire_source(cfg: Config, args: argparse.Namespace) -> int:
    """Shows what would go. With the long option it goes, after a snapshot that was read back, and is audited."""
    led_ro = Ledger.load(cfg)
    if args.source_id not in led_ro.sources:
        print(f"no such source: {args.source_id}", file=sys.stderr)
        return 2
    preview = led_ro.preview_retire_cascade(args.source_id)
    if not args.i_understand_this_deletes_unshipped_media:
        line = json.dumps({"source_id": args.source_id, **preview}, indent=2)
    else:
        snap = Ledger.snapshot(cfg)
        if not snapshot_is_restorable(cfg, snap):
            raise ControlFileError(f"the snapshot {snap} cannot be read back; nothing was changed")
        with Ledger.transaction(cfg) as led:
            led.retire_source(args.source_id)
        write_audit(cfg, "retire-source", [args.source_id])
        line = f"retire-source {args.source_id}"
    print(line)
    return 0


def cmd_activity(cfg: Config, args: argparse.Namespace) -> int:
    """Measure every due candidate tag now, on TikTok and YouTube. Each tag's outcome and every typed unmeasured reason go to
    run.log. Exit 2 when the pass could not run."""
    return 2 if "error" in measure_activity_if_due(cfg, limit=None) else 0


def cmd_renominate(cfg: Config, args: argparse.Namespace) -> int:
    """Re-open one source's catalogue. The next tick names the source again from its transcript and judges its clips against
    the new names; its posts are held until three qualify. Exit 1 when there is nothing to re-open."""
    log = get_logger(cfg)
    if not clear_catalog_at(cfg, args.source_id):
        why = "unknown id, or not named yet (it is named on its own)"
        log("tags", args.source_id, "renominate_skipped", level="warning", reason=why)
        return 1
    log("tags", args.source_id, "renominate_queued", hint="the next tick names this source again")
    return 0


def cmd_scrape_login(cfg: Config, args: argparse.Namespace) -> int:
    """The Safari seat check, run after the operator logs in.

    For every FANOPS_IG_SCRAPE_USER: seat the account's Safari profile on Instagram (`ensure_scrape_safari`
    reopens a closed profile window) and read whether the tab is a login wall (`safari_logged_in` reads
    the tab's location and DOM — no Instagram API request). Logged in → clear THAT user's cooldown,
    auth hold included. Exit 0 when at least one user cleared, else 2."""
    log, cleared = get_logger(cfg), 0
    users = cfg.settings.FANOPS_IG_SCRAPE_USER
    if not users:
        log("hashtags", "-", "scrape_login_failed", level="error", reason="FANOPS_IG_SCRAPE_USER unset")
    for user in users:
        why = f'log in to Instagram in Safari\'s "{safari_profile_name(user)}" window'
        try:
            seated = ensure_scrape_safari(cfg, user) and safari_logged_in(cfg, user)
        except ScrapeUnavailable as e:
            seated, why = False, str(e)[:200]
        if not seated:
            log("hashtags", "-", "scrape_login_failed", level="error", user=user, reason=why)
            continue
        clear_cooldown(cfg, user)
        cleared += 1
        log("hashtags", "-", "scrape_login_ok", user=user, cooldown="cleared")
    return 0 if cleared else 2
