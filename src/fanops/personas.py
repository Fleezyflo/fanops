# src/fanops/personas.py
"""Personas: named records in 00_control/personas.json that say how an account sounds and which moments it clips. An
account links to one (`Account.persona_id`) and carries its fields once loaded. `persona_store` writes them,
`persona_directives` puts them into the questions."""

from __future__ import annotations

import json
import logging
import re

from pydantic import BaseModel, Field

from fanops.config import Config
from fanops.errors import ControlFileError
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
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.personas: list[Persona] = []
        # Per-row parse failures collected at load (index + reason). Mirrors Accounts.skipped_rows
        # (MOL-79): ONE stray null / missing-field row must degrade to "that row skipped" rather than
        # crash the whole registry. NOT silent: validate() promotes these to problems + load logs.
        self.skipped_rows: list[str] = []

    @classmethod
    def load(cls, cfg: Config) -> Personas:
        r = cls(cfg)
        p = cfg.personas_path
        if p.exists():
            text = p.read_bytes()  # an I/O error here is a real problem, not "invalid"
            try:
                raw = json.loads(text)  # a corrupt file (bad JSON, bad encoding) still fails loud
            except ValueError as e:
                raise ControlFileError(f"{p.name} invalid: {_reason(e)}") from e
            # Wrong top-level shape is NOT a per-row typo — fail loud like Accounts.load.
            if not isinstance(raw, dict) or not isinstance(raw.get("personas", []), list):
                raise ControlFileError(f"{p.name} invalid: top-level must be an object with a 'personas' list")
            # Per-ROW leniency (Accounts.load parity): one bad row is skipped + recorded + logged;
            # every other persona still loads. Skips surface via validate() -> doctor.
            for i, x in enumerate(raw.get("personas", [])):
                try:
                    if not isinstance(x, dict):
                        raise TypeError(f"expected object, got {type(x).__name__}")
                    r.personas.append(Persona(**x))
                except (TypeError, ValueError) as e:
                    reason = _reason(e)
                    r.skipped_rows.append(f"row {i}: {reason}")
                    _log.warning("personas.json %s — malformed, skipped: %s", f"row {i}", reason)
        return r

    def get(self, pid: str | None) -> Persona | None:
        return next((p for p in self.personas if p.id == pid), None) if pid else None

    def all(self) -> list[Persona]:
        return list(self.personas)

    def validate(self) -> list[str]:
        """Config-integrity problems to surface (doctor/health). A per-row parse skip at load is
        named HERE so a silently-dropped persona cannot vanish without a doctor hint — mirrors
        Accounts.validate's skipped_rows promotion."""
        return [f"personas.json {s} — malformed, skipped (fix the row in personas.json)" for s in self.skipped_rows]


def _slug(s: str) -> str:
    """A stable id from a name/handle: lowercase, drop a leading '@', non-alphanumerics -> single '-'."""
    s = (s or "").strip().lower().lstrip("@")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")
