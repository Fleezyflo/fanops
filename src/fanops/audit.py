"""R3: append-only operator audit trail for state-changing Studio/CLI actions.

The ledger records OUTCOME state; this module records the ACTION that caused it. One
JSON line per state-changing call to 00_control/studio_audit.log, so an operator can
reconstruct WHO/WHAT/WHEN even after the ledger has moved on (the 5 ghost-publishes
of 2026-06-29 had no such trail — pinned in R3 PRD).

The action has already happened when its line is written, so a line that cannot be written is
logged and changes nothing. Owner-only chmod 0o600 — the audit carries action context, not
secrets, but the convention matches log.py."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Sequence
from datetime import UTC, datetime

from fanops.config import Config
from fanops.log import get_logger


def write_audit(cfg: Config, action: str, post_ids: Sequence[str], *, reason: str, **kw) -> None:
    """Append ONE JSON line per state-changing action to 00_control/studio_audit.log.

    Schema: {ts, action, post_ids, reason, **kw}. kw lets callers carry per-action
    context (suggested_iso, rescheduled, url, handle, etc) without growing this API.

    A file that cannot be written (disk full, a directory in its place, permissions) leaves a warning in run.log."""
    entry = {
        "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "action": str(action),
        "post_ids": list(post_ids or []),
        "reason": str(reason),
    }
    for k, v in (kw or {}).items():
        entry[str(k)] = v
    path = cfg.control / "studio_audit.log"
    try:
        cfg.control.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
    except OSError as exc:
        get_logger(cfg)(
            "audit", "-", "write_failed", level="warning", action=action, posts=len(entry["post_ids"]), err=str(exc)
        )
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
