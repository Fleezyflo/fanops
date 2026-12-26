"""Batches: videos that come in together under a name, for some of the accounts or for all."""

from __future__ import annotations

from fanops.ledger import Ledger
from fanops.models import Batch, batch_id, validate_account_handle


def create_batch(
    led: Ledger,
    *,
    name: str,
    target_accounts: list[str],
    now_iso: str,
    active_handles: set[str] | None = None,
) -> Batch:
    """Make a batch in `led`, in the caller's transaction. The same name at the same `now_iso` is the same batch. A
    blank name raises ValueError.

    `target_accounts` are the only accounts whose posts are made from its videos, and an empty list means every
    active one. When none of them is in `active_handles`, the batch says so in `error_reason` and is made all the
    same: the operator may switch one on later."""
    name = (name or "").strip()
    if not name:
        raise ValueError("batch name must be non-blank")
    tgt: list[str] = []
    for h in target_accounts:
        try:
            h = validate_account_handle(h)
        except ValueError:
            h = h.strip()
        if h and h not in tgt:
            tgt.append(h)
    err = None
    if active_handles is not None and tgt and not (set(tgt) & active_handles):
        err = "targets no active account: " + ", ".join(sorted(tgt))
    b = Batch(
        id=batch_id(name, now_iso),
        name=name,
        target_accounts=tgt,
        created_at=now_iso,
        error_reason=err,
    )
    led.add_batch(b)
    return b
