"""What the operator did: one JSON line in 00_control/studio_audit.log for every button of the Studio (`studio/app.py`) and
for the commands that change posts or videos by hand. The ledger holds how things are; this file holds who changed them,
when, and what was refused. Owner-only, like run.log."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Sequence

from fanops.config import Config
from fanops.log import get_logger


def write_audit(
    cfg: Config, action: str, ids: Sequence[str], *, ok: bool = True, reason: str = "", detail: dict | None = None
) -> None:
    """Append the line of one action: the Studio's address or the command, the rows it changed, and whether it did. `reason`
    is why it was refused, or why a command was given. `detail` is what the action answered.

    The action has happened when its line is due, so a line that cannot be written is a warning in run.log and no more."""
    entry = {
        "ts": cfg.host.now().isoformat().replace("+00:00", "Z"),
        "action": action,
        "ids": list(ids),
        "ok": ok,
        "reason": reason,
        "detail": detail or {},
    }
    path = cfg.control / "studio_audit.log"
    try:
        cfg.control.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
    except OSError as exc:
        get_logger(cfg)("audit", "-", "write_failed", level="warning", action=action, ids=len(ids), err=str(exc))
        return
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def read_audit_tail(cfg: Config, n: int = 20) -> list[str]:
    """Return the last N lines of the audit log (raw JSON strings; the caller may
    json.loads each). Missing log -> empty list. Read-only."""
    path = cfg.control / "studio_audit.log"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return lines[-n:] if n > 0 else lines
