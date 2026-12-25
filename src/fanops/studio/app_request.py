"""Stateless Studio request/render helpers: arg parsers + chip context builders.

Lifted out of app.py so route-group modules can import them directly without
pulling in create_app. They close over flask.request + module imports only,
never cfg/app — lazy current_app imports inside individual parsers preserve the
original Flask import order and keep this module cycle-free."""

from __future__ import annotations

from collections import Counter
from datetime import UTC
from pathlib import Path

from flask import g, request

from fanops.config import Config
from fanops.studio import views
from fanops.studio.actions_common import ActionResult
from fanops.timeutil import local_input_to_utc_z


def acted(result: ActionResult) -> ActionResult:
    """Keep what this request did for its audit line, which `app.create_app` writes when the request ends."""
    g.result = result
    return result


def _bounded(cfg: Config, candidate) -> Path | None:
    """Require a servable path to resolve INSIDE cfg.base (the FanOps data tree). Ledger paths are
    trusted in normal operation, but a hand-edited/corrupt ledger must not turn the localhost
    cockpit into an arbitrary-file server (stage-5/6 audit) — anything else is a 404, not a serve."""
    if not candidate:
        return None
    p = Path(candidate).resolve()
    return p if p.is_relative_to(cfg.base.resolve()) else None


def _time_arg() -> str:
    # The datetime-local control submits naive LOCAL; convert to canonical UTC before the action sees it.
    # A Z/offset value passes through normalized; garbage passes through so reschedule_post raises 'bad time'.
    from flask import current_app

    cfg = current_app.config.get("FANOPS_CFG")
    return local_input_to_utc_z(request.form.get("new_time", ""), cfg=cfg)


def _offset_arg() -> int:
    # The grid show-more offset from ?offset=. A garbage/negative value -> 0 (paginate clamps too),
    # so a hand-typed URL can never 500 the grid.
    try:
        return max(0, int(request.args.get("offset", 0)))
    except (TypeError, ValueError):
        return 0


def _month_arg() -> tuple[int, int]:
    """U7: ?month=YYYY-MM for the Schedule calendar; absent -> current operator-local month."""
    raw = (request.args.get("month") or "").strip()
    if raw:
        try:
            y, m = raw.split("-", 1)
            return int(y), int(m)
        except (ValueError, TypeError):
            pass
    from flask import current_app

    from fanops.timeutil import _operator_zone

    cfg = current_app.config["FANOPS_CFG"]
    today = cfg.host.now().astimezone(_operator_zone(cfg) or UTC).date()
    return today.year, today.month


def _account_arg():
    # P5: the per-account filter from ?account=. A blank/absent param -> None (the unfiltered "All"
    # view); read from request.args, so an htmx POST that carries account= in its action URL re-applies
    # the same scope after a mutation (R1). An unknown handle matches zero rows.
    # @-agnostic: operators may type @handle while accounts.json/ledger use bare handles.
    # S07: account=all -> None (mixed view) BEFORE resolve_account_handle ("all" is not a handle).
    v = (request.args.get("account") or "").strip()
    if not v or v.lower() == "all":
        return None
    from flask import current_app

    cfg = current_app.config.get("FANOPS_CFG")
    if cfg:
        return views.resolve_account_handle(v, cfg)
    return v


def _batch_arg():
    # Face 4 follow-up (B2): drill into ONE batch from ?batch=<Batch.id> (content-addressed id, NOT name —
    # names aren't unique). Mirrors _account_arg: blank/absent -> None (unfiltered); read from request.args so
    # an htmx POST carrying batch= in its action URL re-applies the same scope after a mutation (R1). Review-
    # local (NOT injected into the cross-tab nav like account) — a batch id is meaningless on other tabs.
    v = (request.args.get("batch") or "").strip()
    return v or None


def _delivery_arg():
    v = (request.args.get("delivery") or "").strip().lower()
    return v or None


def _failure_arg():
    v = (request.args.get("failure") or "").strip().lower()
    return v or None


def _source_arg():
    # Phase 4: the per-source filter from ?source=<Source.id>. Mirrors _account_arg/_batch_arg — blank/absent
    # -> None (unfiltered); read from request.args so an htmx POST carrying source= re-applies scope (R1).
    # Keyed on the STABLE source id (NOT the basename — two sources can share a filename); never raises.
    v = (request.args.get("source") or "").strip()
    return v or None


def _with_active(counts, active):
    # The chip UNIVERSE = the accounts present in the (unfiltered) list, PLUS the active filter itself, so
    # an account whose last item just left the list still shows its (active) chip — the filter stays
    # visible + recoverable ("No work for @a — clear the filter") instead of silently vanishing.
    accts = set(counts)
    if active:
        accts.add(active)
    return sorted(accts)


def _row_chips(rows, route, active):
    # Chip context for a row/dict-based surface: the distinct account UNIVERSE + per-account counts,
    # derived from the POSTS in this list (never accounts.json — a retired account's history stays
    # filterable). Splatted into render_template; the _account_filter.html include reads these.
    counts = Counter((r["account"] if isinstance(r, dict) else r.account) for r in rows)
    return {
        "chip_accounts": _with_active(counts, active),
        "chip_counts": dict(counts),
        "chip_route": route,
        "chip_total": len(rows),
        "active": active,
    }
