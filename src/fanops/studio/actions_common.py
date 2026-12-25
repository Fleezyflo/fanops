"""What the Studio's actions share (no Flask). Imports nothing from fanops."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass


def _normalize_ids(ids: Sequence[str] | None) -> list[str]:
    """Drop falsy entries from a Studio form/htmx id list (approve/reject bulk routes)."""
    return [i for i in (ids or []) if i]


def _inherit_captions(meta: dict | None) -> dict:
    """DEEP-copy a sibling clip's meta_captions for an inheriting clip (reburn_hook).
    A shallow dict()/model_copy shares the inner {caption,hashtags} dicts, so a later in-place edit to one
    clip's caption would silently corrupt the other — defended here (latent today; captions are replaced, not
    mutated in place — but this makes it structural)."""
    return copy.deepcopy(meta or {})


@dataclass(frozen=True)
class ActionResult:
    """The outcome of one Studio action."""

    ok: bool
    error: str | None = None
    detail: dict | None = None
    ids: tuple[str, ...] = ()  # what it changed; the audit line names them (`app.create_app`)
