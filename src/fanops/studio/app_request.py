"""Stateless Studio request/render helpers: arg parsers + chip context builders.

Route modules import them from here and not from app.py, which imports the route modules. They read `flask.request`, and
the Config from the running app."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Concatenate, TypedDict, cast

from flask import current_app, g, request
from flask.typing import ResponseReturnValue

from fanops.config import Config
from fanops.studio import views
from fanops.studio.actions_common import ActionResult
from fanops.timeutil import local_input_to_utc_z

# The addresses of a page: the method, the path, and the function that answers it. `app.create_app` hands each function the
# Config, and what stands in <…> in the path. The function's name is the endpoint that a template gives to `url_for`.
type Routes = tuple[tuple[str, str, Callable[Concatenate[Config, ...], ResponseReturnValue]], ...]


def acted(result: ActionResult) -> ActionResult:
    """Keep what this request did for its audit line, which `app.create_app` writes when the request ends."""
    g.result = result
    return result


def servable(cfg: Config, candidate: Path | str | None) -> Path | None:
    """The path of a file that may be served: one inside FanOps' data. The ledger is trusted, but one that was edited by hand
    must not turn the Studio into a server of any file on this Mac. Anything else is a 404."""
    if not candidate:
        return None
    p = Path(candidate).resolve()
    return p if p.is_relative_to(cfg.base.resolve()) else None


def _cfg() -> Config:
    return cast(Config, current_app.config["FANOPS_CFG"])


def time_arg() -> str:
    # The datetime-local control submits naive LOCAL; convert to canonical UTC before the action sees it.
    # A Z/offset value passes through normalized; garbage passes through so reschedule_post raises 'bad time'.
    return local_input_to_utc_z(request.form.get("new_time", ""), _cfg().settings.FANOPS_OPERATOR_TZ)


def offset_arg() -> int:
    # The grid show-more offset from ?offset=. A garbage/negative value -> 0 (paginate clamps too),
    # so a hand-typed URL can never 500 the grid.
    try:
        return max(0, int(request.args.get("offset", 0)))
    except (TypeError, ValueError):
        return 0


def month_arg() -> tuple[int, int]:
    """U7: ?month=YYYY-MM for the Schedule calendar; absent, or no month -> current operator-local month."""
    if asked := re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", (request.args.get("month") or "").strip()):
        return int(asked[1]), int(asked[2])
    cfg = _cfg()
    today = cfg.host.now().astimezone(cfg.settings.FANOPS_OPERATOR_TZ).date()
    return today.year, today.month


def account_arg() -> str | None:
    # P5: the per-account filter from ?account=. A blank/absent param -> None (the unfiltered "All"
    # view); read from request.args, so an htmx POST that carries account= in its action URL re-applies
    # the same scope after a mutation (R1). An unknown handle matches zero rows.
    # @-agnostic: operators may type @handle while accounts.json/ledger use bare handles.
    # S07: account=all -> None (mixed view) BEFORE resolve_account_handle ("all" is not a handle).
    v = (request.args.get("account") or "").strip()
    if not v or v.lower() == "all":
        return None
    return views.resolve_account_handle(v, _cfg())


def batch_arg() -> str | None:
    # Face 4 follow-up (B2): drill into ONE batch from ?batch=<Batch.id> (content-addressed id, NOT name —
    # names aren't unique). Mirrors account_arg: blank/absent -> None (unfiltered); read from request.args so
    # an htmx POST carrying batch= in its action URL re-applies the same scope after a mutation (R1). Review-
    # local (NOT injected into the cross-tab nav like account) — a batch id is meaningless on other tabs.
    v = (request.args.get("batch") or "").strip()
    return v or None


def delivery_arg() -> str | None:
    v = (request.args.get("delivery") or "").strip().lower()
    return v or None


def failure_arg() -> str | None:
    v = (request.args.get("failure") or "").strip().lower()
    return v or None


def source_arg() -> str | None:
    # Phase 4: the per-source filter from ?source=<Source.id>. Mirrors account_arg/batch_arg — blank/absent
    # -> None (unfiltered); read from request.args so an htmx POST carrying source= re-applies scope (R1).
    # Keyed on the STABLE source id (NOT the basename — two sources can share a filename); never raises.
    v = (request.args.get("source") or "").strip()
    return v or None


class Chips(TypedDict):
    """What `_account_filter.html` reads."""

    chip_accounts: list[str]
    chip_counts: dict[str, int]
    chip_route: str
    chip_total: int
    active: str | None


def row_chips(accounts: Sequence[str], route: str, active: str | None) -> Chips:
    """The account filter of a page whose rows belong to these `accounts`, one entry per row. The filter that is on always
    has its chip, so an account whose last row just left the page can still be cleared."""
    counts = Counter(accounts)
    return {
        "chip_accounts": sorted({*counts, *([active] if active else [])}),
        "chip_counts": dict(counts),
        "chip_route": route,
        "chip_total": len(accounts),
        "active": active,
    }
