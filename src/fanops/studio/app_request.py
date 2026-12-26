"""What the pages have in common: the filters they read from the address, and the chips that show them. Route modules
import it from here and not from app.py, which imports them. The Config is that of the running app."""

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
    # The field sends the operator's local time. What is no time goes through, and `reschedule_post` says so.
    return local_input_to_utc_z(request.form.get("new_time", ""), _cfg().settings.FANOPS_OPERATOR_TZ)


def offset_arg() -> int:
    # What is no number begins at the first card.
    try:
        return max(0, int(request.args.get("offset", 0)))
    except (TypeError, ValueError):
        return 0


def month_arg() -> tuple[int, int]:
    """The month of the calendar, `?month=YYYY-MM`. This month without one."""
    if asked := re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", (request.args.get("month") or "").strip()):
        return int(asked[1]), int(asked[2])
    cfg = _cfg()
    today = cfg.host.now().astimezone(cfg.settings.FANOPS_OPERATOR_TZ).date()
    return today.year, today.month


def account_arg() -> str | None:
    # `?account=`: None for all of them, which 'all' says too. With or without the @. A button repeats the filter in its
    # own address, so that the page it gets back is filtered alike.
    v = (request.args.get("account") or "").strip()
    if not v or v.lower() == "all":
        return None
    return views.resolve_account_handle(v, _cfg())


def batch_arg() -> str | None:
    # `?batch=`, by its id: names are not unique.
    v = (request.args.get("batch") or "").strip()
    return v or None


def delivery_arg() -> str | None:
    v = (request.args.get("delivery") or "").strip().lower()
    return v or None


def failure_arg() -> str | None:
    v = (request.args.get("failure") or "").strip().lower()
    return v or None


def source_arg() -> str | None:
    # `?source=`, by its id: two videos can have the same file name.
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
