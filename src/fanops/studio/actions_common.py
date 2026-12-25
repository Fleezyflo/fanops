"""What the Studio's actions share (no Flask). Imports nothing from fanops."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass


def _normalize_ids(ids: Sequence[str] | None) -> list[str]:
    """Drop falsy entries from a Studio form/htmx id list (approve/reject bulk routes)."""
    return [i for i in (ids or []) if i]


def _inherit_captions(meta: dict | None) -> dict:
    """A copy of a clip's sentences for the clip that takes its place (`reburn_hook`), so that a change to one is none to
    the other."""
    return copy.deepcopy(meta or {})


@dataclass(frozen=True)
class ActionResult:
    """The outcome of one Studio action."""

    ok: bool
    error: str | None = None
    detail: dict | None = None
    ids: tuple[str, ...] = ()  # what it changed; the audit line names them (`app.create_app`)
