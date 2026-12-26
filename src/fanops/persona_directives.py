"""What the questions to the model say about an account. `accounts.Account` carries the fields of its linked persona."""

from __future__ import annotations

from typing import NamedTuple

from fanops import persona_levers as _levers
from fanops.accounts import Account
from fanops.personas import Persona
from fanops.shapes import Object

_FOCUS_CLAUSE = _levers.clause_map("cut_policy")


class Directive(NamedTuple):
    """The account's part of the pick question."""

    select_rule: str
    scope_lens: str


def casting_directive(p: Account | Persona) -> Directive:
    """Which moments this account clips for: its focus and its kinds of moment, and its scope. Its voice stands beside them
    (`caption_directive`)."""
    kinds = "; ".join(_FOCUS_CLAUSE[c] for c in p.cut_policy)
    wanted = " ".join(x for x in ((p.content_focus or "").strip(), f"{kinds}." if kinds else "") if x)
    rule = f"Clip for this account: {wanted}" if wanted else ""
    return Directive(select_rule=rule, scope_lens=(p.selection_scope or "").strip())


def caption_directive(p: Account | Persona) -> str:
    """The voice the account is picked for and its hooks and captions are written in."""
    return ((p.voice if isinstance(p, Persona) else p.persona) or "").strip()


def lever_catalog() -> list[Object]:
    """The fields of a persona and what each option does, for the page."""
    return _levers.build_catalog()
