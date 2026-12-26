"""Personas: named records in 00_control/personas.json that say how an account sounds and which moments it clips. An
account links to one (`Account.persona_id`) and carries its fields once loaded. `persona_store` writes them,
`persona_directives` puts them into the questions."""

from __future__ import annotations

import logging
import re

from pydantic import BaseModel, Field

from fanops.config import Config
from fanops.controlio import load_raw_list
from fanops.errors import reason as _reason

_log = logging.getLogger("fanops.personas")


class Persona(BaseModel):
    """A row may hold keys of older versions; they are ignored and stay in the file."""

    id: str  # what Account.persona_id names
    name: str = ""
    voice: str = ""  # how the hook and the caption sound
    content_focus: str | None = None  # what the account is about, in the operator's words
    cut_policy: list[str] = Field(default_factory=list)  # the kinds of moment to pick
    selection_scope: str | None = None  # what the pick must keep to, in the operator's words
    intensity: str | None = None  # high | medium | low: which peaks the pick is shown


class Personas:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.personas: list[Persona] = []
        # The rows that could not be read, with the reason. The others still count, and `validate` names these.
        self.skipped_rows: list[str] = []

    @classmethod
    def load(cls, cfg: Config) -> Personas:
        r = cls(cfg)
        p = cfg.personas_path
        if p.exists():
            _, rows = load_raw_list(p, "personas")  # a file that is not this shape is refused as a whole
            for i, x in enumerate(rows):
                try:
                    r.personas.append(Persona.model_validate(x))
                except ValueError as e:
                    reason = _reason(e)
                    r.skipped_rows.append(f"row {i}: {reason}")
                    _log.warning("personas.json %s — malformed, skipped: %s", f"row {i}", reason)
        return r

    def get(self, pid: str | None) -> Persona | None:
        return next((p for p in self.personas if p.id == pid), None) if pid else None

    def all(self) -> list[Persona]:
        return list(self.personas)

    def validate(self) -> list[str]:
        """What is wrong with the file, for the doctor: the rows that were left out."""
        return [f"personas.json {s} — malformed, skipped (fix the row in personas.json)" for s in self.skipped_rows]


def slug(s: str) -> str:
    """An id from a name: small letters and digits, and one `-` for anything between them."""
    s = (s or "").strip().lower().lstrip("@")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")
