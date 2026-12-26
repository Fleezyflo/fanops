"""The actions of the Personas page. Each answers with an `ActionResult`: what was done, or one line that says why not."""

from __future__ import annotations

from typing import Unpack

from fanops import persona_store
from fanops import personas as core
from fanops.accounts import link_persona as _link_persona
from fanops.config import Config
from fanops.errors import CONTROL_WRITE_ERRORS
from fanops.log import get_logger
from fanops.studio.actions_common import ActionResult


def create_persona(cfg: Config, name: str, voice: str = "", **levers: Unpack[persona_store.Levers]) -> ActionResult:
    """Add a persona."""
    try:
        pid = persona_store.add_persona(cfg, name=name, voice=voice, **levers)
    except ValueError as exc:
        return ActionResult(ok=False, error=str(exc))
    except CONTROL_WRITE_ERRORS as exc:
        get_logger(cfg)("personas", name, "create_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not create persona: {str(exc)[:160]}")
    return ActionResult(ok=True, ids=(pid,), detail={"created": pid})


def edit_persona(
    cfg: Config, pid: str, name: str, voice: str = "", **levers: Unpack[persona_store.Levers]
) -> ActionResult:
    """Save the whole form: a field left blank is cleared."""
    try:
        persona_store.update_persona(cfg, pid, name=name, voice=voice, **levers)
    except KeyError:
        return ActionResult(ok=False, error=f"no such persona: {pid}")
    except ValueError as exc:
        return ActionResult(ok=False, error=str(exc))
    except CONTROL_WRITE_ERRORS as exc:
        get_logger(cfg)("personas", pid, "edit_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not save {pid}: {str(exc)[:160]}")
    return ActionResult(ok=True, ids=(pid,), detail={"saved": pid})


def delete_persona(cfg: Config, pid: str) -> ActionResult:
    """Delete a persona that no account is linked to."""
    try:
        persona_store.delete_persona(cfg, pid)
    except KeyError:
        return ActionResult(ok=False, error=f"no such persona: {pid}")
    except (*CONTROL_WRITE_ERRORS, ValueError) as exc:
        get_logger(cfg)("personas", pid, "delete_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not delete {pid}: {str(exc)[:160]}")
    return ActionResult(ok=True, ids=(pid,), detail={"deleted": pid})


def connect_account(cfg: Config, handle: str, persona_id: str) -> ActionResult:
    """Link one account to a persona; a blank id takes the link away."""
    handle = (handle or "").strip()
    pid = (persona_id or "").strip()
    if not handle:
        return ActionResult(ok=False, error="no account selected")
    if pid and core.Personas.load(cfg).get(pid) is None:
        return ActionResult(ok=False, error=f"no such persona: {pid}")
    try:
        _link_persona(cfg, handle, pid)
    except KeyError:
        return ActionResult(ok=False, error=f"no such account: {handle}")
    except (*CONTROL_WRITE_ERRORS, ValueError) as exc:
        get_logger(cfg)("personas", handle, "connect_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not connect {handle}: {str(exc)[:160]}")
    return ActionResult(ok=True, ids=(handle,), detail={"handle": handle, "persona_id": pid or None})
