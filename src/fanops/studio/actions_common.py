"""What the Studio's actions share (no Flask). Imports nothing from fanops."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


def _normalize_ids(ids: Sequence[str] | None) -> list[str]:
    """Drop falsy entries from a Studio form/htmx id list (approve/reject bulk routes)."""
    return [i for i in (ids or []) if i]


@dataclass(frozen=True)
class ActionResult:
    """The outcome of one Studio action."""

    ok: bool
    error: str | None = None
    detail: dict | None = None
    ids: tuple[str, ...] = ()  # what it changed; the audit line names them (`app.create_app`)
