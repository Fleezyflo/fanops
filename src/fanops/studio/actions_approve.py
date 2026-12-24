"""Studio approval mutations (no Flask): the human gate that promotes awaiting_approval posts to queued."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from fanops.accounts import Accounts
from fanops.audit import write_audit
from fanops.caption_compose import send_caption
from fanops.config import Config
from fanops.errors import LEDGER_ERRORS
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import PLATFORM_MAX_SECONDS, Platform, Post, PostState, validate_account_handle
from fanops.schedule import give_slots
from fanops.studio.actions_common import ActionResult, _normalize_ids, _now
from fanops.timeutil import iso_z, schedule_utc


def _clip_over_cap(cfg: Config, led: Ledger, clip, platform) -> tuple[float, int] | None:
    """Return (duration, cap) when a clip exceeds its platform ceiling, else None."""
    cap = PLATFORM_MAX_SECONDS.get(platform)
    if cap is None:
        return None
    from fanops.window_math import realized_clip_seconds

    m = led.moments.get(clip.parent_id)
    dur = realized_clip_seconds(clip, m)
    if dur is None or dur <= 0 or dur <= cap:
        return None
    return dur, cap


def _over_cap_refusal(cfg: Config, led: Ledger, post) -> str | None:
    """THE platform-duration gate on the approve side — sole owner of the `cut_over_cap` refusal, asked by
    every approve route. Returns the operator reason (stamped on the post and logged) when the post's
    realized cut exceeds its platform ceiling, else None. A second hand-written copy of this predicate once
    let one button approve what the other refused (MOL-832)."""
    clip = led.clips.get(post.parent_id)
    if clip is None:
        return None
    over = _clip_over_cap(cfg, led, clip, post.platform)
    if over is None:
        return None
    dur, cap = over
    post.error_reason = reason = f"realized cut {round(dur, 1)}s exceeds {post.platform.value} cap {cap}s"
    get_logger(cfg)("approve", post.id, "cut_over_cap", realized=round(dur, 1), cap=cap)
    return reason


def _approve_ids_with_render(
    cfg: Config, *, resolve_ids: Callable[[Ledger], Sequence[str]], now: datetime | None, detail: dict
) -> ActionResult:
    """Queue the chosen posts: a time the operator set stays while it lies ahead, every other post gets a slot. No other
    post moves. What is refused is counted, and logged with its reason."""
    now = _now(now)
    log = get_logger(cfg)
    skipped_retired = 0
    cut_over_cap = 0
    not_active: list[str] = []
    try:
        with Ledger.transaction(cfg) as led:
            accounts = Accounts.load(cfg)
            chosen: dict[str, Post] = {}
            for pid in resolve_ids(led):
                post = led.posts.get(pid)
                # Pressed twice, or on a page that is behind: only an unapproved post is approved.
                if post is None or post.state is not PostState.awaiting_approval:
                    continue
                # A RETIRED lineage is never approvable. crosspost/crosspost_to_account already refuse to MINT
                # onto one; this is the missing APPROVE-side twin — these posts were minted BEFORE their parent
                # was retired (re-decision cascade preserves awaiting_approval posts and retires the MOMENT),
                # so they survive with a live clip under a dead moment. Promoting one to `queued` publishes
                # lineage the system already dropped. Asked of `Ledger.can_promote`, the OWNER — which closes the
                # old `clip is not None` fail-open (a post whose clip row is GONE was approvable) because
                # is_suppressed fails CLOSED. Counted in `skipped_retired` — never silently swallowed.
                if not led.can_promote(post):
                    skipped_retired += 1
                    log("approve", pid, "skipped_retired_lineage", account=post.account)
                    continue
                row = accounts.non_active_row(post.account)
                if row is not None:
                    not_active.append(row.status.value)
                    log("approve", pid, "skipped_not_active", account=post.account, status=row.status.value)
                    continue
                if _over_cap_refusal(cfg, led, post) is not None:
                    cut_over_cap += 1
                    continue
                chosen[pid] = post
            by_hand = [p for p in chosen.values() if (at := schedule_utc(p.scheduled_time)) is not None and at > now]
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
    sched_detail: dict = {}
    if chosen:
        write_audit(cfg, "approve", list(chosen), reason="studio_approve_batch", approved=len(chosen), now=iso_z(now))
        handles = {p.account for p in chosen.values()}
        sched_detail = {
            "outcome": "approved_scheduled",
            "next_time": times[0],
            "last_time": times[-1],
            "schedule_account": handles.pop() if len(handles) == 1 else None,
        }
    return ActionResult(
        ok=True,
        detail={
            **detail,
            "approved": len(chosen),
            "skipped_retired": skipped_retired,
            "skipped_not_active": len(not_active),
            "not_active_status": ", ".join(sorted(set(not_active))),
            "cut_over_cap": cut_over_cap,
            **sched_detail,
        },
    )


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
    return _approve_ids_with_render(cfg, resolve_ids=lambda led: sel, now=now, detail={})


def reject_posts(cfg: Config, ids: Sequence[str]) -> ActionResult:
    sel = _normalize_ids(ids)
    audited_ids: list[str] = []
    try:
        with Ledger.transaction(cfg) as led:
            # Audit what DISCARDED, not what was offered (same rule as the approve side): reject_post silently
            # no-ops on a missing or already-decided post, so the awaiting_approval PRE-state is the only truth
            # about which ids this call moved. Without this line a rejection leaves no trace at all, and "the
            # operator never rejected" is indistinguishable from "the rejection was re-minted away".
            audited_ids = [
                i for i in sel if (p := led.posts.get(i)) is not None and p.state is PostState.awaiting_approval
            ]
            for pid in sel:
                led.reject_post(pid)
    except LEDGER_ERRORS as exc:
        get_logger(cfg)("reject", "-", "reject_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"reject failed: {str(exc)[:160]}")
    if audited_ids:
        write_audit(cfg, "reject", audited_ids, reason="studio_reject_batch", rejected=len(audited_ids))
    # MOL-834: banner count = discarded set (audited_ids), not offered selection (sel).
    return ActionResult(ok=True, detail={"rejected": len(audited_ids)})


def unapprove_post(cfg: Config, post_id: str) -> ActionResult:
    try:
        with Ledger.transaction(cfg) as led:
            if post_id not in led.posts:
                return ActionResult(ok=False, error=f"no such post: {post_id}")
            led.unapprove_post(post_id)
    except LEDGER_ERRORS as exc:
        get_logger(cfg)("unapprove", post_id, "unapprove_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"unapprove failed: {str(exc)[:160]}")
    return ActionResult(ok=True, detail={"post_id": post_id})


def _approve_matching(
    cfg: Config, pred=None, *, pred_for=None, now: datetime | None = None, detail: dict | None = None
) -> ActionResult:
    def _resolve(led):
        p = pred_for(led) if pred_for is not None else pred
        # T2.5: off the owned state accessor, not a hand-rolled scan of `led.posts`. The worklist's OTHER half
        # (`can_promote` — a live lineage) is deliberately NOT applied here: `_approve_ids_with_render` asks it
        # per post and COUNTS the refusal into `skipped_retired` + a `skipped_retired_lineage` breadcrumb.
        # Pre-filtering to `review_posts()` would resolve to the same promotions and lose that report, so a
        # stale Review page approving a since-retired clip would come back "approved 0" with no reason and no
        # log line. Selection states the operator's intent; the owner states the verdict, out loud.
        return [post.id for post in led.posts_in_state(PostState.awaiting_approval) if p(post)]

    return _approve_ids_with_render(cfg, resolve_ids=_resolve, now=now, detail=detail or {})


def approve_batch(cfg: Config, batch_id: str, *, now: datetime | None = None) -> ActionResult:
    bid = (batch_id or "").strip()
    if not bid:
        return ActionResult(ok=True, detail={"batch": None, "approved": 0})
    return _approve_matching(cfg, lambda p: p.batch_id == bid, now=now, detail={"batch": bid})


def approve_clip(cfg: Config, clip_id: str, *, now: datetime | None = None) -> ActionResult:
    return _approve_matching(cfg, lambda p: p.parent_id == clip_id, now=now, detail={"clip_id": clip_id})


def approve_account(
    cfg: Config,
    handle: str,
    *,
    batch: str | None = None,
    source: str | None = None,
    platform: str | None = None,
    now: datetime | None = None,
) -> ActionResult:
    handle = (handle or "").strip()
    if not handle:
        return ActionResult(ok=True, detail={"account": None, "approved": 0})
    try:
        handle = validate_account_handle(handle)
    except ValueError:
        return ActionResult(ok=True, detail={"account": handle, "approved": 0})
    det = {"account": handle, "batch": batch, "source": source, "platform": platform}

    def _chan(p) -> bool:
        return platform is None or p.platform.value == platform

    if source is None:
        return _approve_matching(
            cfg,
            lambda p: p.account == handle and (batch is None or p.batch_id == batch) and _chan(p),
            now=now,
            detail=det,
        )

    def _pred_for(led):
        src_of = {
            c.id: (m.parent_id if (m := led.moments.get(c.parent_id)) is not None else None) for c in led.clips.values()
        }
        return lambda p: (
            p.account == handle
            and (batch is None or p.batch_id == batch)
            and _chan(p)
            and src_of.get(p.parent_id) == source
        )

    return _approve_matching(cfg, pred_for=_pred_for, now=now, detail=det)


def approve_moment(cfg: Config, moment_id: str, *, now: datetime | None = None) -> ActionResult:
    def _pred_for(led):
        clip_ids = {c.id for c in led.clips.values() if c.parent_id == moment_id}
        return lambda p: p.parent_id in clip_ids

    return _approve_matching(cfg, pred_for=_pred_for, now=now, detail={"moment": moment_id})


def _wire_after_edit(post, edit_text: str, cur_text: str) -> str:
    """The send string after this edit, for the Approve compare: the edit's sentence with the tags the
    current send carries. The tags are decided at the claim, never by the box, so only the sentence can
    differ from `cur_text`."""
    from fanops.caption_compose import compose_posted_caption, split_posted_caption

    return compose_posted_caption(
        split_posted_caption(edit_text)[0], split_posted_caption(cur_text)[1], youtube=post.platform is Platform.youtube
    )


def approve_with_edits(
    cfg: Config, post_id: str, *, caption: str, hook: str | None = None, now: datetime | None = None
) -> ActionResult:
    """U6: composite approve — persist caption/hook edits when dirty, then promote ONE awaiting post.

    The feed textarea is the sentence. `_wire_after_edit` composes it with the tags the
    current send carries and compares that to `send_caption`: only a changed sentence is an
    edit. An absent hook is left alone — Re-burn owns the on-screen line.
    """
    from fanops.studio import actions_common
    from fanops.studio.actions_edit import _guard_editable_post, edit_caption, reburn_hook

    now = actions_common._now(now)
    led = Ledger.load(cfg)
    p, err = _guard_editable_post(led, post_id, now)
    if err:
        return ActionResult(ok=False, error=err)
    if p.state is not PostState.awaiting_approval:
        return ActionResult(ok=False, error=f"post {post_id} is {p.state.value}; only awaiting posts can be approved")
    clip = led.clips.get(p.parent_id)
    mom = led.moments.get(clip.parent_id) if clip is not None else None
    cur_caption = send_caption(cfg, led, p)[0]
    cur_hook = ((mom.hook if mom is not None else None) or "").strip()
    if _wire_after_edit(p, caption, cur_caption) != cur_caption:
        res = edit_caption(cfg, post_id, caption, now=now)
        if not res.ok:
            return res
    if hook is not None and (hook or "").strip() != cur_hook:
        res = reburn_hook(cfg, post_id, (hook or "").strip(), now=now)
        if not res.ok:
            return res
    return _approve_ids_with_render(cfg, resolve_ids=lambda led: [post_id], now=now, detail={"post_id": post_id})


def approve_as_is(cfg: Config, clip_id: str, *, now: datetime | None = None) -> ActionResult:
    return approve_clip(cfg, clip_id, now=now)
