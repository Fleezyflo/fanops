"""One pass that holds every call shape."""

from __future__ import annotations

import os
from typing import TypedDict, Unpack

from system_map_pkg import helpers
from system_map_pkg.helpers import f as _y
from system_map_pkg.ledger import Ledger, PostState

HANDLERS = {"a": lambda cfg: helpers.handle_a(cfg)}


class Why(TypedDict, total=False):
    reason: str


def run(cfg, pid, log, **why: Unpack[Why]):
    """Call one of everything."""
    from system_map_pkg.helpers import lazy_target

    _y()
    lazy_target()
    HANDLERS["a"](cfg)
    getattr(helpers, f"on_{pid}")(cfg)
    cfg.no_such_method()
    if os.environ.get("FANOPS_X"):
        _y()
        helpers.gated()
    else:
        helpers.without_the_switch()
    with Ledger.transaction(cfg) as led:
        led.posts.pop(pid, None)
    log("stage", pid, "outcome")
    log("hold", pid, why["reason"])
    lasting(cfg, "run", pid, "paused")


def lasting(cfg, stage, unit_id, outcome):
    """Writes an event its callers name."""


def approve(led: Ledger, pid):
    """Queue a post that waits for approval."""
    if getattr(led, "size", 0) and led.posts[pid].state is PostState.awaiting_approval:
        led.set_post_state(pid, PostState.queued)
