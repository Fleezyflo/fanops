"""The human gate (no Flask): approve, approve with changes, reject, and send an approved post back."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from fanops.accounts import Accounts
from fanops.caption_compose import send_caption
from fanops.config import Config
from fanops.errors import LEDGER_ERRORS
from fanops.hashtags import split_posted_caption
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import PLATFORM_MAX_SECONDS, Clip, Platform, Post, PostState
from fanops.schedule import give_slots, own_time
from fanops.studio.actions_common import ActionResult, _normalize_ids
from fanops.studio.actions_edit import _guard_editable_post, edit_caption, reburn_hook
from fanops.window_math import realized_clip_seconds


def over_cap(led: Ledger, clip: Clip, platform: Platform) -> tuple[float, int] | None:
    """(length, limit) of a clip that is too long for the platform, else None."""
    limit = PLATFORM_MAX_SECONDS.get(platform)
    seconds = realized_clip_seconds(clip, led.moments.get(clip.parent_id))
    return (seconds, limit) if limit is not None and seconds is not None and seconds > limit else None


def _approve(cfg: Config, ids: Sequence[str], *, by: str, now: datetime | None) -> ActionResult:
    """Queue the chosen posts: a time the operator set stays while it lies ahead, every other post gets a slot. No other
    post moves. What is refused is counted, and logged with its reason."""
    now = now or cfg.host.now()
    log = get_logger(cfg)
    skipped_retired = 0
    cut_over_cap = 0
    not_active: list[str] = []
    try:
        with Ledger.transaction(cfg) as led:
            accounts = Accounts.load(cfg)
            chosen: dict[str, Post] = {}
            for pid in ids:
                post = led.posts.get(pid)
                # Pressed twice, or on a page that is behind: only an unapproved post is approved.
                if post is None or post.state is not PostState.awaiting_approval:
                    continue
                if not led.can_promote(post):  # its clip or its moment was retired while the page was open
                    skipped_retired += 1
                    log("approve", pid, "skipped_retired_lineage", account=post.account)
                    continue
                row = accounts.non_active_row(post.account)
                if row is not None:
                    not_active.append(row.status.value)
                    log("approve", pid, "skipped_not_active", account=post.account, status=row.status.value)
                    continue
                if (over := over_cap(led, led.clips[post.parent_id], post.platform)) is not None:
                    cut_over_cap += 1
                    seconds, cap = round(over[0], 1), over[1]
                    post.error_reason = f"realized cut {seconds}s exceeds {post.platform.value} cap {cap}s"
                    log("approve", pid, "cut_over_cap", realized=seconds, cap=cap)
                    continue
                chosen[pid] = post
            by_hand = [p for p in chosen.values() if own_time(p, now)]
            for post in by_hand:  # queued first, so the slots of the others keep clear of them
                led.approve_post(post.id)
            rest = [chosen[pid] for pid in chosen.keys() - {p.id for p in by_hand}]
            give_slots(cfg, led, rest, now=now, by="approve")
            for post in rest:
                led.approve_post(post.id)
            times = sorted(led.posts[pid].scheduled_time or "" for pid in chosen)
    except (*LEDGER_ERRORS, ValueError) as exc:
        log("approve", "-", "approve_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"approve failed: {str(exc)[:160]}")
    detail = {
        "approved": len(chosen),
        "skipped_retired": skipped_retired,
        "skipped_not_active": len(not_active),
        "not_active_status": ", ".join(sorted(set(not_active))),
        "cut_over_cap": cut_over_cap,
    }
    if chosen:
        log("approve", "-", "done", by=by, ids=sorted(chosen))
        detail |= {"outcome": "approved_scheduled", "next_time": times[0]}
    return ActionResult(ok=True, ids=tuple(chosen), detail=detail)


BULK_APPROVE_CONFIRM_AT = 15


def approve_posts(
    cfg: Config, ids: Sequence[str], *, now: datetime | None = None, confirmed: bool = False
) -> ActionResult:
    sel = _normalize_ids(ids)
    if len(sel) > BULK_APPROVE_CONFIRM_AT and not confirmed:
        return ActionResult(
            ok=False,
            error=(
                f"Approving {len(sel)} posts queues them for the daemon — "
                "approved ≠ live. Tick batch confirm, then approve again."
            ),
        )
    return _approve(cfg, sel, by="ticked", now=now)


def approve_with_edits(
    cfg: Config, post_id: str, *, caption: str, hook: str | None, now: datetime | None = None
) -> ActionResult:
    """Approve one waiting post with the caption and the hook in its card. Only what differs from the post is an edit, and
    a hook of None is a page without that box. A caption that is refused, or a hook that cannot be cut into the clip,
    leaves the post waiting."""
    now = now or cfg.host.now()
    led = Ledger.load(cfg)
    post, err = _guard_editable_post(led, post_id, now)
    if post is None:
        return ActionResult(ok=False, error=err)
    if post.state is not PostState.awaiting_approval:
        return ActionResult(
            ok=False, error=f"post {post_id} is {post.state.value}; only awaiting posts can be approved"
        )
    if not led.can_promote(post):
        return _approve(cfg, [post_id], by="with_edits", now=now)
    if split_posted_caption(caption)[0] != split_posted_caption(send_caption(cfg, led, post)[0])[0]:
        edited = edit_caption(cfg, post_id, caption, now=now)
        if not edited.ok:
            return edited
    burned_in = led.moments[led.clips[post.parent_id].parent_id].hook or ""
    if hook is not None and hook.strip() != burned_in.strip():
        burned = reburn_hook(cfg, post_id, hook.strip(), now=now)
        if not burned.ok:
            return burned
    return _approve(cfg, [post_id], by="with_edits", now=now)


def reject_posts(cfg: Config, ids: Sequence[str]) -> ActionResult:
    """Discard the chosen posts that still wait. A post that was decided meanwhile stays as it is."""
    try:
        with Ledger.transaction(cfg) as led:
            found = [led.posts[i] for i in _normalize_ids(ids) if i in led.posts]
            waiting = [p.id for p in found if p.state is PostState.awaiting_approval]
            for pid in waiting:
                led.reject_post(pid)
    except LEDGER_ERRORS as exc:
        get_logger(cfg)("reject", "-", "reject_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"reject failed: {str(exc)[:160]}")
    return ActionResult(ok=True, ids=tuple(waiting), detail={"rejected": len(waiting)})


def unapprove_post(cfg: Config, post_id: str) -> ActionResult:
    """Send an approved post back to Review."""
    try:
        with Ledger.transaction(cfg) as led:
            if post_id not in led.posts:
                return ActionResult(ok=False, error=f"no such post: {post_id}")
            led.unapprove_post(post_id)
    except LEDGER_ERRORS as exc:
        get_logger(cfg)("unapprove", post_id, "unapprove_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"unapprove failed: {str(exc)[:160]}")
    return ActionResult(ok=True, ids=(post_id,), detail={"post_id": post_id})
