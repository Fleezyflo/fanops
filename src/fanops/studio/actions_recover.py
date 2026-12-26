"""What the Studio does with a post that failed or hangs, without Flask: try it again, say what became of it, or send it
back to Review."""

from __future__ import annotations

from fanops.config import Config
from fanops.errors import LEDGER_ERRORS, RENDER_ERRORS, ErrorKind
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import POST_TERMINAL_REQUIRES_URL, REVIEW_REVERT_BLOCKED, Post, PostState, is_real_submission_id
from fanops.post.compress import fits_cap, publish_backend_for_post, upload_cap_bytes
from fanops.post.zernio import ZERNIO_ERRORS
from fanops.reconcile import apply_published_resolve, lost_submission
from fanops.schedule import give_slots
from fanops.studio.actions_common import ActionResult
from fanops.studio.views_posted import RETRYABLE_FAILURES, classify_failure


def _refuse_retired(cfg: Config, led: Ledger, p: Post) -> bool:
    """Whether a post must not go on because its clip is out of use (`Ledger.can_promote`). Asked before anything is
    written."""
    if led.can_promote(p):
        return False
    get_logger(cfg)("review", p.id, "skipped_retired_lineage", account=p.account)
    return True


def _rearm_to_queued(led: Ledger, pid: str) -> None:
    """Approve a failed post anew: without its error and the provider's id. The caller gives it a slot in the same
    transaction (`schedule.give_slots`)."""
    led.posts[pid].submission_id = None
    led.set_post_state(pid, PostState.queued, error_reason=None, error_kind=None)


def _apply_oversize_shrink(cfg: Config, led: Ledger, p: Post) -> bool:
    """Make the clip's file small enough. True when it is now."""
    backend = publish_backend_for_post(cfg, p)
    return fits_cap(cfg, led, p, backend=backend)


def _strip_remote_media_urls(p: Post) -> None:
    p.media_urls = [u for u in (p.media_urls or []) if not u.startswith("http")]


def _reset_media_for_retry(led: Ledger, p: Post) -> None:
    """Forget the uploaded files, so that the retry uploads the clip again."""
    _strip_remote_media_urls(p)


def _shrink_oversize_for_retry(cfg: Config, led: Ledger, p: Post, *, require_cap: bool = False) -> bool:
    """Make the clip's file small enough and forget the uploaded ones. False when it cannot be done."""
    if require_cap:
        backend = publish_backend_for_post(cfg, p)
        if upload_cap_bytes(cfg, p, backend) is None:
            return False
    if not _apply_oversize_shrink(cfg, led, p):
        return False
    _strip_remote_media_urls(p)
    return True


def resolve_post(
    cfg: Config, post_id: str, status: str, *, url: str | None = None, submission_id: str | None = None
) -> ActionResult:
    """Say what became of a post that hangs, like `fanops resolve`."""
    if post_id not in (Ledger.load(cfg).posts):
        return ActionResult(ok=False, error=f"no such post: {post_id}")
    try:
        st = PostState(status)
    except ValueError:
        st = PostState.published if status == "published" else PostState.failed
    if st not in (PostState.published, PostState.failed):
        return ActionResult(ok=False, error=f"resolve only supports published or failed, not {st.value!r}")
    url_stripped = (url or "").strip() or None
    sid = (submission_id or "").strip() or None
    if st in POST_TERMINAL_REQUIRES_URL and not url_stripped:
        return ActionResult(ok=False, error="Paste the live permalink to mark this post published.")
    try:
        if st is PostState.published and not sid:
            sid = lost_submission(cfg, post_id)
        with Ledger.transaction(cfg) as led:
            if post_id not in led.posts:
                return ActionResult(ok=False, error=f"no such post: {post_id}")
            if st is PostState.published and url_stripped:
                ok, err = apply_published_resolve(cfg, led, post_id, url=url_stripped, submission_id=sid)
                if not ok:
                    return ActionResult(ok=False, error=err)
            else:
                p = led.posts[post_id]
                if url_stripped:
                    p.public_url = url_stripped
                if st is PostState.failed:
                    led.set_post_state(
                        post_id,
                        st,
                        error_kind=ErrorKind.unknown,
                        error_reason=p.error_reason or "marked failed by operator",
                    )
                else:
                    led.set_post_state(post_id, st)
    except (*LEDGER_ERRORS, *ZERNIO_ERRORS, ValueError) as exc:
        get_logger(cfg)("resolve", post_id, "resolve_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"resolve failed: {str(exc)[:160]}")
    p = Ledger.load(cfg).posts[post_id]
    bound_sid = p.submission_id if is_real_submission_id(p.submission_id) else sid
    outcome = "live_shipped" if st is PostState.published else "failed"
    return ActionResult(
        ok=True,
        ids=(post_id,),
        detail={
            "post_id": post_id,
            "outcome": outcome,
            "state": st.value,
            "public_url": url_stripped,
            "submission_id": bound_sid,
        },
    )


def bulk_send_to_review(cfg: Config, post_ids: list[str]) -> ActionResult:
    """Send posts back to Review, without their time, link, numbers and error. A post keeps its batch and the provider's
    id. The answer names the ids that are no posts."""
    ids = [str(i) for i in (post_ids or []) if i]
    moved: list[str] = []
    skipped: list[str] = []
    skipped_retired: list[str] = []
    unknown: list[str] = []
    try:
        with Ledger.transaction(cfg) as led:
            for pid in ids:
                if pid not in led.posts:
                    unknown.append(pid)
                    continue
                p = led.posts[pid]
                if p.state in REVIEW_REVERT_BLOCKED:
                    skipped.append(pid)
                    continue
                if _refuse_retired(cfg, led, p):
                    skipped_retired.append(pid)
                    continue
                p.scheduled_time = None
                p.public_url = ""
                p.metrics = {}
                p.published_at = None
                led.set_post_state(pid, PostState.awaiting_approval, error_reason=None, error_kind=None)
                moved.append(pid)
    except (*LEDGER_ERRORS, ValueError) as exc:
        get_logger(cfg)("review", "-", "bulk_send_to_review_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"bulk_send_to_review failed: {str(exc)[:160]}")
    return ActionResult(
        ok=True,
        ids=tuple(moved),
        detail={
            "moved": len(moved),
            "skipped": len(skipped),
            "skipped_retired": len(skipped_retired),
            "unknown": unknown,
            "post_ids": moved,
        },
    )


def recover_posts(cfg: Config, post_ids: list[str], *, action: str) -> ActionResult:
    """What the Results page does with failed posts: `retry` approves them anew where that can help, `review` sends them
    back, and `discard` rejects them."""
    ids = list(dict.fromkeys(str(i) for i in (post_ids or []) if i))
    if not ids:
        return ActionResult(ok=True, detail={"retried": 0, "discarded": 0, "reviewed": 0, "skipped": 0, "unknown": []})
    action = (action or "").strip().lower()
    if action == "review":
        return bulk_send_to_review(cfg, ids)
    retried: list[str] = []
    discarded: list[str] = []
    skipped: list[str] = []
    skipped_retired: list[str] = []
    unknown: list[str] = []
    try:
        with Ledger.transaction(cfg) as led:
            for pid in ids:
                if pid not in led.posts:
                    unknown.append(pid)
                    continue
                p = led.posts[pid]
                if p.state not in (PostState.failed, PostState.error):
                    skipped.append(pid)
                    continue
                if action == "retry":
                    if classify_failure(p) not in RETRYABLE_FAILURES:
                        skipped.append(pid)
                        continue
                    if _refuse_retired(cfg, led, p):  # before the shrink below, which writes
                        skipped_retired.append(pid)
                        continue
                    if classify_failure(p) == "oversize" and not _shrink_oversize_for_retry(
                        cfg, led, p, require_cap=True
                    ):
                        skipped.append(pid)
                        continue
                    if classify_failure(p) == "bad_payload":
                        _reset_media_for_retry(led, p)
                    _rearm_to_queued(led, pid)
                    retried.append(pid)
                elif action == "discard":
                    led.set_post_state(pid, PostState.rejected)
                    discarded.append(pid)
                else:
                    return ActionResult(ok=False, error=f"unknown recover action: {action}")
            give_slots(cfg, led, [led.posts[pid] for pid in retried], now=cfg.host.now(), by="retry")
    except (*LEDGER_ERRORS, *RENDER_ERRORS) as exc:
        get_logger(cfg)("recover", "-", "recover_posts_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"recover_posts failed: {str(exc)[:160]}")
    detail = {
        "retried": len(retried),
        "discarded": len(discarded),
        "reviewed": 0,
        "skipped": len(skipped),
        "skipped_retired": len(skipped_retired),
        "unknown": unknown,
        "post_ids": retried or discarded,
    }
    return ActionResult(ok=True, ids=tuple(retried or discarded), detail=detail)
