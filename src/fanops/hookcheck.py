"""What a hook cannot be, whatever it says: empty, the same line as another clip's, or the fourth of a video that begins
alike. Whether a hook is good is for the model that writes it, and how long it may be stands in its question. A
refused hook leaves the clip without one."""

from __future__ import annotations

import re
from collections.abc import Collection

# Hooks that begin with the same three words read like a template. Two words would be too few: many good hooks begin
# with `you ever`.
_TEMPLATE_PREFIX_TOKENS = 3
_TEMPLATE_CLUSTER_MAX = 3  # this many may begin alike


def _prefix_key(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\w+", text.lower())[:_TEMPLATE_PREFIX_TOKENS])


def is_weak_hook(text: str | None, used: Collection[str] = (), *, cluster_scope: Collection[str] | None = None) -> bool:
    """Whether a hook is refused. `used` are the hooks of all other clips, none of which may be repeated.
    `cluster_scope` are the hooks that must not begin alike too often: those of the same video, since other videos
    may begin as they like. Without it that is `used` as well."""
    if not text or not text.strip():
        return True
    low = text.strip().lower()
    if low in {u.strip().lower() for u in used}:
        return True
    scope = used if cluster_scope is None else cluster_scope
    key = _prefix_key(low)
    return bool(key) and sum(1 for u in scope if _prefix_key(u) == key) >= _TEMPLATE_CLUSTER_MAX
