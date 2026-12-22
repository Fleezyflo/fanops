# src/fanops/persona_research.py
"""Persona niche terms. Caption hashtags are the source lock (`ship_from_lock`), not a derived corpus."""

from __future__ import annotations

from fanops.hashtags import is_curatable


def _seed_token(raw) -> str | None:
    """Normalize one candidate to a tag body, or None if empty / not structurally curatable."""
    if not isinstance(raw, str):
        return None
    t = raw.strip().lstrip("#").lower().replace("-", "").replace(" ", "")
    if not t or not is_curatable("#" + t):
        return None
    return t


def niche_terms(per) -> list[str]:
    """Operator-declared niche bodies. Order preserved. Not caption-tag membership."""
    out: list[str] = []
    seen: set[str] = set()
    for n in getattr(per, "niche", None) or []:
        t = _seed_token(n)
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out
