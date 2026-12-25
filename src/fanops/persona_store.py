"""Writes personas.json: every writer reads, changes and replaces the file under one lock, and refuses a value that is
not on the list before it takes the lock. It changes the raw rows, so what it does not know stays in the file."""

from __future__ import annotations

import json
from pathlib import Path

from fanops.config import Config
from fanops.controlio import control_file_txn, load_raw_list, write_json_atomic
from fanops.log import get_logger
from fanops.persona_levers import vocab as _lever_vocab
from fanops.personas import Persona, _slug

CUT_POLICY = _lever_vocab("cut_policy")
INTENSITY = _lever_vocab("intensity")

_BAKED_FILE = "baked_personas.json"
_UNSET = object()


def _baked_path() -> Path:
    return Path(__file__).resolve().parent / "data" / _BAKED_FILE


def baked_personas() -> list[Persona]:
    """The example personas in `docs/LEVERS.md`. They are not installed."""
    rows = json.loads(_baked_path().read_text())["personas"]
    return [Persona(id=x["id"], name=x["name"], voice=x["voice"], **_levers_of(x)) for x in rows]


def _levers_of(x: dict) -> dict:
    """The fields that say which moments to pick, checked; those that `x` does not name are left out."""
    read = {
        "content_focus": lambda v: _norm_directive(v, "content_focus"),
        "cut_policy": _norm_policy,
        "selection_scope": lambda v: _norm_directive(v, "selection_scope"),
        "intensity": lambda v: _enum_or_none(v, INTENSITY, "intensity"),
    }
    return {k: check(x[k]) for k, check in read.items() if x.get(k, _UNSET) is not _UNSET}


def _enum_or_none(v, names, label) -> str | None:
    """One option, lower case; blank -> None. Raises on one that is not on the list."""
    v = (v or "").strip().lower()
    if v and v not in names:
        raise ValueError(f"unknown {label}: {v!r}")
    return v or None


def _norm_directive(v, label, max_len=200) -> str | None:
    """A free text, stripped; blank -> None. Raises on one that is too long."""
    s = (v or "").strip()
    if len(s) > max_len:
        raise ValueError(f"{label} too long (max {max_len} chars)")
    return s or None


def _norm_policy(cut_policy) -> list[str]:
    """The kinds of moment, lower case, each once. Raises on one that is not on the list."""
    out = list(dict.fromkeys(s for c in cut_policy or [] if (s := str(c).strip().lower())))
    if unknown := [s for s in out if s not in CUT_POLICY]:
        raise ValueError(f"unknown cut_policy: {unknown[0]!r}")
    return out


def _load_raw(p) -> tuple[dict, list]:
    return load_raw_list(p, "personas")


def _personas_txn(cfg: Config):
    return control_file_txn(cfg.personas_lock_path, mkdir_parent=True)


def add_persona(
    cfg: Config,
    name: str,
    voice: str = "",
    id: str = "",
    *,
    content_focus: str = "",
    cut_policy=None,
    selection_scope: str = "",
    intensity: str = "",
) -> str:
    """Add a persona and answer its id: the given one, or one made from the name. Raises ValueError on a blank name, an id
    that exists, or a value that is not on the list."""
    nm = (name or "").strip()
    if not nm:
        raise ValueError("persona name is required")
    pid = _slug(id) or _slug(nm)
    if not pid:
        raise ValueError(f"could not derive a persona id from name {name!r}")
    fields = {
        "content_focus": content_focus,
        "cut_policy": cut_policy,
        "selection_scope": selection_scope,
        "intensity": intensity,
    }
    row = {"id": pid, "name": nm, "voice": str(voice or ""), **_levers_of(fields)}
    p = cfg.personas_path
    with _personas_txn(cfg):
        raw, plist = _load_raw(p)
        if any(isinstance(d, dict) and d.get("id") == pid for d in plist):
            raise ValueError(f"duplicate persona id {pid!r} (already exists)")
        plist.append(row)
        write_json_atomic(p, raw)
    get_logger(cfg)("persona", pid, "saved", changed=",".join(k for k, v in row.items() if v and k != "id"))
    return pid


def update_persona(
    cfg: Config,
    pid: str,
    *,
    name=_UNSET,
    voice=_UNSET,
    content_focus=_UNSET,
    cut_policy=_UNSET,
    selection_scope=_UNSET,
    intensity=_UNSET,
) -> str:
    """Change the fields that are passed; a blank one is cleared, except the name. Raises KeyError on an unknown id and
    ValueError on a blank name or a value that is not on the list."""
    fields = {
        "content_focus": content_focus,
        "cut_policy": cut_policy,
        "selection_scope": selection_scope,
        "intensity": intensity,
    }
    new = _levers_of(fields)
    if name is not _UNSET:
        new["name"] = str(name).strip()
        if not new["name"]:
            raise ValueError("persona name cannot be blank")
    if voice is not _UNSET:
        new["voice"] = str(voice or "")
    p = cfg.personas_path
    with _personas_txn(cfg):
        raw, plist = _load_raw(p)
        row = next((d for d in plist if isinstance(d, dict) and d.get("id") == pid), None)
        if row is None:
            raise KeyError(pid)
        changed = [k for k, v in new.items() if (row.get(k) or None) != (v or None)]
        row.update(new)
        write_json_atomic(p, raw)
    get_logger(cfg)("persona", pid, "saved", changed=",".join(changed))
    return pid


def delete_persona(cfg: Config, pid: str) -> str:
    """Remove a persona. Raises KeyError on an unknown id and ValueError while an account is linked to it."""
    p = cfg.personas_path
    with _personas_txn(cfg):
        raw, plist = _load_raw(p)
        kept = [d for d in plist if not (isinstance(d, dict) and d.get("id") == pid)]
        if len(kept) == len(plist):
            raise KeyError(pid)
        _raw, accounts = load_raw_list(cfg.accounts_path, "accounts")
        if linked := [a["handle"] for a in accounts if isinstance(a, dict) and a.get("persona_id") == pid]:
            raise ValueError(f"{', '.join(linked)} still uses it: link the account to another persona first")
        raw["personas"] = kept
        write_json_atomic(p, raw)
    get_logger(cfg)("persona", pid, "deleted")
    return pid
