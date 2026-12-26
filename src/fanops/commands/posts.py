"""What happens to posts by hand: a sent post's true state, a held clip, captions anew, back to review, post again, right tags."""

from __future__ import annotations

import argparse
import json
import sys

from fanops.audit import write_audit
from fanops.caption import release_clip
from fanops.commands import Group
from fanops.config import Config
from fanops.errors import ErrorKind
from fanops.ledger import Ledger
from fanops.models import POST_TERMINAL_REQUIRES_URL, PostState, is_real_submission_id
from fanops.recaption import journal_path, run_recaption
from fanops.reconcile import apply_published_resolve, lost_submission, reconcile_due
from fanops.studio.actions_crosspost import repost_live_posts, retag_live_posts
from fanops.studio.actions_recover import bulk_send_to_review


def add(sub: Group) -> None:
    p = sub.add_parser("reconcile", help="ask the providers what became of the posts that were sent")
    p.set_defaults(func=cmd_reconcile)
    p = sub.add_parser("resolve", help="record what became of one post, as you see it on the platform")
    p.add_argument("post_id")
    p.add_argument("status", choices=["published", "failed", "analyzed", "retired"])
    p.add_argument("--url", default=None)
    p.add_argument("--submission-id", default=None)
    p.set_defaults(func=cmd_resolve)
    p = sub.add_parser("unhold", help="let a held clip go on")
    p.add_argument("clip_id")
    p.set_defaults(func=cmd_unhold)
    p_posts = sub.add_parser("posts", help="post-lifecycle utilities")
    posts = p_posts.add_subparsers(dest="posts_cmd", required=True)
    p = posts.add_parser(
        "recaption",
        help="re-run the ORIGINAL caption pipeline over the backlog "
        "(awaiting_approval + non-imminent queued posts); default = read-only dry-run listing",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="MUTATE: request->answer->ingest->sync per clip; "
        "snapshot first; resumable via 00_control/.recaption_progress.json",
    )
    p.add_argument("--dry-run", action="store_true", help="READ-ONLY target listing (the default)")
    p.add_argument(
        "--limit", type=int, default=None, help="max clips after --account filter (positive int; omit = all)"
    )
    p.add_argument("--account", default=None, help="exact handle filter; unknown handle lists 0")
    p.set_defaults(func=cmd_recaption)
    p = sub.add_parser(
        "bulk-send-to-review",
        help="revert posts to awaiting_approval; clears scheduled_time/public_url/metrics/published_at",
    )
    p.add_argument("post_ids", nargs="+")
    p.add_argument("--reason", required=True, help="operator intent recorded in the audit (e.g. bad_batch_revert)")
    p.set_defaults(func=cmd_bulk_send_to_review)
    p = sub.add_parser(
        "repost",
        help="'Post again' an account's live posts in bulk, the best first; each re-post waits in Review "
        "and gets the right tags when it sends",
    )
    p.add_argument("account")
    p.add_argument("--platform", help="only this platform's live posts")
    p.add_argument("--limit", type=int, help="re-post at most N clips")
    p.add_argument("--dry-run", action="store_true", help="list the live posts it would re-post; mint nothing")
    p.set_defaults(func=cmd_repost)
    p = sub.add_parser(
        "retag-live",
        help="put the right 3 tags on an account's live posts in place (Instagram: "
        "edits each caption through the account's own web session)",
    )
    p.add_argument("account")
    p.add_argument("--limit", type=int, help="retag at most N posts")
    p.add_argument("--dry-run", action="store_true", help="show each live post's new tags or hold reason; edit nothing")
    p.set_defaults(func=cmd_retag_live)


def cmd_reconcile(cfg: Config, args: argparse.Namespace) -> int:
    """Ask the providers what became of the posts that were sent, as every pass does. A refused login is named and exits 1."""
    try:
        r = reconcile_due(cfg)
    except RuntimeError as e:
        print(f"reconcile skipped: {e}")
        return 0
    print(f"reconciled; needs_reconcile={r['needs_reconcile']} published={r['published']}")
    for refusal in r["auth_refused"].values():
        print(f"not read: {refusal}")
    return 1 if r["auth_refused"] else 0


def cmd_resolve(cfg: Config, args: argparse.Namespace) -> int:
    """The way out for a post whose provider never says what became of it (needs_reconcile): the operator looks on the
    platform and writes down what is true. A post that is live needs its link, `resolve <id> published --url <link>`; one that
    never went out has none. The post is looked up first, so a mistyped id is what the operator reads about.

    With --submission-id, or with the id of a send the provider's list proves to be this post, the numbers of the post are
    read again from then on."""
    url = (args.url or "").strip() or None
    sid = (args.submission_id or "").strip() or None
    st = PostState(args.status)
    if st is PostState.published and url and not sid:
        sid = lost_submission(cfg, args.post_id)
    with Ledger.transaction(cfg) as led:
        if args.post_id not in led.posts:
            print(f"no such post: {args.post_id}", file=sys.stderr)
            return 2
        if st in POST_TERMINAL_REQUIRES_URL and not url:
            print(
                f"--url is REQUIRED when resolving to {args.status!r}: the post is moving "
                f"to a terminal-success state and needs a permalink. If you don't have one, resolve "
                f"to 'failed' instead.",
                file=sys.stderr,
            )
            return 2
        if st is PostState.published and url and sid and not is_real_submission_id(sid):
            print("--submission-id must be a real backend id, not a fanops_ birth token", file=sys.stderr)
            return 2
        if st is PostState.published and url:
            ok, err = apply_published_resolve(cfg, led, args.post_id, url=url, submission_id=sid)
            if not ok:
                print(err, file=sys.stderr)
                return 2
        else:
            if url:  # before the state: a post that is live is never saved without its link
                led.posts[args.post_id].public_url = url
            if st is PostState.failed:
                led.set_post_state(args.post_id, st, error_kind=ErrorKind.unknown)
            else:
                led.set_post_state(args.post_id, st)
    print(f"resolved {args.post_id} -> {args.status}")
    return 0


def cmd_unhold(cfg: Config, args: argparse.Namespace) -> int:
    with Ledger.transaction(cfg) as led:
        error = release_clip(led, args.clip_id)
    if error is not None:
        print(error, file=sys.stderr)
        return 2
    print(f"unheld {args.clip_id}")
    return 0


def cmd_recaption(cfg: Config, args: argparse.Namespace) -> int:
    """New captions for the posts that wait; without --apply only a list of them. Exits 3 when some questions are still
    open: running it again goes on from there."""
    if args.apply and args.dry_run:
        print("--apply and --dry-run are mutually exclusive")
        return 2
    if args.limit is not None and args.limit <= 0:
        print("--limit must be a positive integer")
        return 2
    s = run_recaption(cfg, apply=args.apply, limit=args.limit, account=args.account)
    for r in s["rows"]:
        print(f"[{r['state']:>10}] clip {r['clip']}  posts={r['posts']}  earliest={r['earliest']}")
    if not args.apply:
        print(f"-- dry-run: {s['clips']} clip(s), {s['posts']} post(s) would re-caption. Run with --apply.")
        return 0
    print(
        f"-- recaptioned {s['done']}/{s['clips']} clip(s): {s['synced']} post(s) synced, "
        f"{s['skipped_imminent']} imminent skipped, {s['held']} held, {s['pending']} pending "
        f"(snapshot: {s.get('snapshot', '-')}; journal: {journal_path(cfg)})"
    )
    return 0 if not s.get("pending") else 3


def cmd_bulk_send_to_review(cfg: Config, args: argparse.Namespace) -> int:
    """`fanops bulk-send-to-review p1 p2 ... --reason=…` — revert N posts to awaiting_approval and clear publish telemetry.
    Atomic; audited."""
    res = bulk_send_to_review(cfg, list(args.post_ids))
    write_audit(cfg, "bulk-send-to-review", res.ids, ok=res.ok, reason=res.error or args.reason, detail=res.detail)
    if not res.ok:
        print(res.error, file=sys.stderr)
        return 2
    print(f"moved {res.detail['moved']} -> awaiting_approval")
    if unknown := res.detail["unknown"]:
        print(f"unknown ids skipped: {', '.join(unknown)}")
    return 0


def cmd_repost(cfg: Config, args: argparse.Namespace) -> int:
    """`fanops repost <account> [--platform P] [--limit N] [--dry-run]` — 'Post again' an account's live posts in
    bulk, the best first. Each re-post waits in Review (awaiting_approval); prints the result as JSON."""
    res = repost_live_posts(cfg, args.account, platform=args.platform, limit=args.limit, dry_run=args.dry_run)
    if not res.ok:
        print(res.error, file=sys.stderr)
        return 2
    print(json.dumps(res.detail, indent=2))
    return 0


def cmd_retag_live(cfg: Config, args: argparse.Namespace) -> int:
    """`fanops retag-live <account> [--limit N] [--dry-run]` — the right 3 tags on an account's live posts in
    place; prints the result as JSON (a refusal or a stop before any edit goes to stderr, exit 2)."""
    res = retag_live_posts(cfg, args.account, limit=args.limit, dry_run=args.dry_run)
    if not res.ok:
        print(res.error, file=sys.stderr)
        return 2
    print(json.dumps(res.detail, indent=2, ensure_ascii=False))
    return 0
