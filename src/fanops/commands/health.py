"""How FanOps is doing: `status` counts the work, `doctor` names what keeps it from working, `config` lists the settings,
`audit tail` shows the last actions of the operator, and `restore` brings a snapshot of the ledger back."""

from __future__ import annotations

import argparse
import json
import sys

from fanops.accounts import effective_publish_mode, load_accounts_safe
from fanops.adjust import offers
from fanops.agentstep import pending
from fanops.audit import read_audit_tail
from fanops.commands import Group
from fanops.config import Config
from fanops.config_introspect import config_rows, format_config_report, settings_table
from fanops.doctor import build_health_report, setup_next_action, setup_state
from fanops.health import Severity, report_is_healthy, worst_first
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import PostState, SourceState
from fanops.pipeline_run import paused, run_status_line
from fanops.pipeline_status import (
    pending_gates,
    source_backlog,
    source_wait_line,
    top_wait_line,
    visible_source_ids,
)
from fanops.responder import KINDS

_MARK = {
    Severity.OK: "PASS",
    Severity.INFO: "INFO",
    Severity.WARN: "WARN",
    Severity.FAIL: "FAIL",
    Severity.UNKNOWN: "FAIL",
}


def add(sub: Group) -> None:
    p = sub.add_parser("status", help="how much work stands at each stage, and the next step")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser(
        "doctor", help="what keeps FanOps from working, the worst first (exit 1 while something is stopped)"
    )
    p.add_argument("--all", action="store_true", help="print the rows that are fine too")
    p.add_argument(
        "--fix-routing",
        action="store_true",
        help="READ-ONLY: list every accounts.json (handle, platform) routing-drift state with a proposed fix",
    )
    p.add_argument("--json", action="store_true", help="machine-readable health JSON (exit 1 when unhealthy)")
    p.set_defaults(func=cmd_doctor)
    p = sub.add_parser("config", help="every setting, its value and who set it")
    p.add_argument("--table", action="store_true", help="print the table of docs/CONFIG.md instead")
    p.set_defaults(func=cmd_config)
    p_audit = sub.add_parser("audit", help="operator audit-trail commands")
    audit = p_audit.add_subparsers(dest="audit_cmd", required=True)
    p = audit.add_parser("tail", help="print the last N lines of 00_control/studio_audit.log")
    p.add_argument("-n", type=int, default=20)
    p.set_defaults(func=cmd_audit)
    p = sub.add_parser("restore", help="restore the ledger from a snapshot")
    p.add_argument("snapshot_path", help="path to a ledger.snapshot.*.sqlite in 00_control")
    p.set_defaults(func=cmd_restore)


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    """One line of counts, the next step, and every video. `awaiting_approval` counts what Review shows, `awaiting_raw` every
    post in that state: they differ by the posts of a moment that is out of use."""
    led = Ledger.load(cfg)
    wait_line = top_wait_line(cfg, pending_gates(cfg))
    bl = source_backlog(led, cfg)
    print(
        f"sources={len(led.sources)} moments={len(led.moments)} clips={len(led.clips)} "
        f"posts={len(led.posts)} "
        f"backlog_actionable={bl.actionable} backlog_blocked={bl.blocked_on_gates} "
        f"backlog_recoverable={bl.recoverable} backlog_inventory={bl.inventory} "
        # These two wait for the operator (`retry-source`): the model found nothing in the video, or it failed.
        f"moments_empty={len(led.sources_in_state(SourceState.moments_empty))} "
        f"sources_error={len(led.sources_in_state(SourceState.error))} "
        f"awaiting_approval={len(led.review_posts())} "
        f"awaiting_raw={led.state_histogram()[PostState.awaiting_approval]} "
        f"published={len(led.posts_in_state(PostState.published))} "
        f"rejected={len(led.posts_in_state(PostState.rejected))} "
        f"failed={len(led.posts_in_state(PostState.failed))} "
        f"needs_reconcile={len(led.posts_in_state(PostState.needs_reconcile))} "
        # Videos with a clip that viewers wanted. The operator asks for more of them on the Make page.
        f"more_offered={len(offers(led, load_accounts_safe(cfg)[0]))} "
        f"backend={effective_publish_mode(cfg)} "
        f"paused={str(paused(cfg)).lower()} "
        + " ".join(f"awaiting_{k}={len(pending(cfg, kind=k))}" for k in KINDS)
        + f" {run_status_line(cfg)}"
        + (f" {wait_line}" if wait_line else "")
    )
    print(f"setup={setup_state(cfg)} next={setup_next_action(cfg, led)}")
    for sid in visible_source_ids(led, cfg):
        s = led.sources[sid]
        sw = source_wait_line(cfg, led, sid)
        extra = f" {sw}" if sw else ""
        print(f"  {sid} state={s.state.value}{extra}")
    return 0


def cmd_doctor(cfg: Config, args: argparse.Namespace) -> int:
    """The health report: what is not fine, the worst first. Exits 1 while something is stopped."""
    if args.fix_routing:
        return _fix_routing(cfg)
    report = build_health_report(cfg)
    if args.json:
        print(json.dumps(report.to_json_dict(), indent=2))
        return 0 if report_is_healthy(report) else 1
    rows = worst_first(report)
    shown = [row for row in rows if args.all or row[0] not in (Severity.OK, Severity.INFO)]
    print("fanops doctor")
    for severity, label, hint in shown:
        print(f"  [{_MARK[severity]}] {label}" + (f"  -> {hint}" if hint else ""))
    if len(shown) < len(rows):
        print(f"  {len(rows) - len(shown)} other rows are fine (`fanops doctor --all` prints them)")
    for note in report.notes:
        print(f"  - {note}")
    return 0 if report_is_healthy(report) else 1


def _fix_routing(cfg: Config) -> int:
    """Each channel of accounts.json that has an id and no provider, or a provider and no id, with a fix to paste. It writes
    nothing: which provider owns an id is the operator's decision. Always exits 0."""
    accts, err = load_accounts_safe(cfg)
    if err:
        print(f"accounts.json unreadable: {err}", file=sys.stderr)
        return 0
    print("fanops doctor --fix-routing (routing-drift survey, read-only)")
    drift_count = 0
    for a in accts.accounts:
        for p in a.platforms:
            has_integ = bool(a.integrations.get(p.value))
            has_backend = bool(a.backends.get(p.value))
            if has_integ == has_backend:
                continue
            drift_count += 1
            if has_integ and not has_backend:
                proposal = "zernio"
                integ_id = a.integrations.get(p.value)
                print(f"  DRIFT: {a.handle}/{p.value}: integrations={integ_id!r}, backends=<UNSET>")
                print(
                    f"     fix: Studio Go-Live tab → map {a.handle}/{p.value} to backend {proposal} "
                    f"(integration id {integ_id})"
                )
                print("     reason: a channel without a provider is never published")
            else:
                bk = a.backends.get(p.value)
                print(f"  DRIFT: {a.handle}/{p.value}: backends={bk!r}, integrations=<UNSET>")
                print(f"     fix: connect the {bk} integration first (Studio Go-Live tab), then re-route")
                print("     reason: backend has no id to publish through")
    if not drift_count:
        print("  no routing-drift found — every (handle, platform) is consistent.")
    else:
        print(f"  total drift channels: {drift_count}. NONE was modified — paste the proposed fix to apply.")
    return 0


def cmd_config(cfg: Config, args: argparse.Namespace) -> int:
    """Every setting with its value and who set it; exit code 1 when one is refused. `--table` prints docs/CONFIG.md's."""
    if args.table:
        print(settings_table())
        return 0
    rows = config_rows(cfg)
    print(format_config_report(rows))
    return 1 if any(row.refused for row in rows) else 0


def cmd_audit(cfg: Config, args: argparse.Namespace) -> int:
    print("\n".join(read_audit_tail(cfg, n=args.n)) or "(audit log empty — no state-changing actions recorded yet)")
    return 0


def cmd_restore(cfg: Config, args: argparse.Namespace) -> int:
    """A file that is missing or holds no ledger raises `ControlFileError`, which `run_command` prints."""
    Ledger.restore_snapshot(cfg, args.snapshot_path)
    get_logger(cfg)("restore", str(args.snapshot_path), "restored")
    return 0
