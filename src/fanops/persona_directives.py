"""What the questions to the model say about an account. `accounts.Account` carries the fields of its linked persona."""

from __future__ import annotations

from typing import NamedTuple

from fanops import persona_levers as _levers

_FOCUS_CLAUSE = _levers.clause_map("cut_policy")


class Directive(NamedTuple):
    """The account's part of the pick question."""

    select_rule: str
    scope_lens: str


def _base_voice(p) -> str:
    """How the account sounds: a persona's `voice`, or the `persona` text of an account."""
    return (getattr(p, "voice", None) or getattr(p, "persona", None) or "").strip()


def casting_directive(p) -> Directive:
    """Which moments this account clips for: its focus and its kinds of moment, and its scope. Its voice stands beside them
    (`caption_directive`)."""
    kinds = "; ".join(_FOCUS_CLAUSE[c] for c in p.cut_policy)
    wanted = " ".join(x for x in ((p.content_focus or "").strip(), f"{kinds}." if kinds else "") if x)
    rule = f"Clip for this account: {wanted}" if wanted else ""
    return Directive(select_rule=rule, scope_lens=(p.selection_scope or "").strip())


def caption_directive(p) -> str:
    """The voice the account is picked for and its hooks and captions are written in."""
    return _base_voice(p)


def lever_catalog() -> list[dict]:
    """The fields of a persona and what each option does, for the page."""
    return _levers.build_catalog()
