"""Studio publish mutations (no Flask): ship, reconcile, preflight, mark-by-hand."""

from __future__ import annotations

from fanops.audit import write_audit
from fanops.config import Config
from fanops.errors import LEDGER_ERRORS, AuthError, NoStatusBackendError, PosterConfigError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import ErrorKind, Platform, PostState
from fanops.post.zernio import ZERNIO_ERRORS
from fanops.studio.actions_common import ActionResult
from fanops.text import post_link

# Non-terminal states an operator may mark "posted by hand". `error` is included (ecc:python-review):
# it is semantically a recoverable failure like `failed`, so the UI
# must not strand an error-state post. Excludes the terminal published/analyzed/retired.
_POSTABLE = {
    PostState.queued,
    PostState.needs_reconcile,
    PostState.submitting,
    PostState.submitted,
    PostState.failed,
    PostState.error,
}


def mark_published(cfg: Config, post_id: str, url: str | None = None) -> ActionResult:
    """The operator posted this clip by hand: the post is published, at the link they paste. Nothing is sent or asked.

    The link has to lead to one post on the post's platform, which is neither recorded with another post nor on another
    account. An Instagram link holds another number than `Post.media_id` (`ig_web_scrape.media_pk_from_url`), so the id
    in the link is kept for YouTube only. No provider sent the post, so none reports its numbers."""
    from fanops.reconcile import record_published

    if not (url or "").strip():
        return ActionResult(ok=False, error="Paste the link to the post.")
    with Ledger.transaction(cfg) as led:
        p = led.posts.get(post_id)
        if p is None:
            return ActionResult(ok=False, error=f"no such post: {post_id}")
        if p.state not in _POSTABLE:
            return ActionResult(
                ok=False, error=f"post {post_id} is {p.state.value} — only an unpublished post can be marked posted"
            )
        link = post_link(p.platform, url)
        if link is None:
            return ActionResult(
                ok=False,
                error=f"Not a link to a post on {p.platform.value}. Open it in a browser and copy the address.",
            )
        known = [
            (q.account, found)
            for q in led.posts.values()
            if q.id != post_id and q.platform is p.platform and (found := post_link(q.platform, q.public_url))
        ]
        if any(found["id"] == link["id"] for _, found in known):
            return ActionResult(ok=False, error="This link is recorded with another post already.")
        # The name a platform knows the account by, which need not be our handle: its earlier links say it.
        names = {found["name"].lower() for account, found in known if account == p.account and found["name"]}
        if link["name"] and names and link["name"].lower() not in names:
            return ActionResult(ok=False, error=f"This post is on @{link['name']}, not on the account of {p.account}.")
        record_published(cfg, led, post_id, link[0], media_id=link["id"] if p.platform is Platform.youtube else None)
    get_logger(cfg)("publish", post_id, "by_hand", account=p.account, platform=p.platform.value, url=link[0])
    write_audit(cfg, "mark_published", [post_id], reason="studio_mark_published", url=link[0])
    return ActionResult(ok=True, detail={"post_id": post_id, "url": link[0]})


def _studio_publish_guard(cfg: Config, post=None) -> str | None:
    """Studio publish actions say when publishing is off — and must not submit into a DEAD backend. T10: once the
    per-post provider is resolved, exercise that provider's REAL health (Zernio auth can lapse while the host answers)
    and FAIL FAST with an ops pointer BEFORE the poster runs, instead of submitting-then-parking the post in
    needs_reconcile. FAIL CLOSED: an unhealthy probe / failed auth blocks. The probe never echoes a key.
    The operator pause refuses first, naming its marker: a paused click probes, shrinks and sends nothing."""
    from fanops.pipeline_run import _paused_path, paused

    if paused(cfg):
        return f"Publishing is paused ({_paused_path(cfg)}) — resume to send."
    if not cfg.is_live:
        return "Publishing is off — nothing is sent until you go live."
    if post is not None:
        from fanops.accounts import Accounts, youtube_connect_note

        accts = Accounts.load(cfg)
        if post.platform is Platform.youtube and not accts.channel_provider_if_ready(post.account, post.platform):
            return youtube_connect_note(post.account)
        prov = accts.effective_provider(post.account, post.platform)
        if prov is None:
            return f"{post.account} on {post.platform.value} is not mapped — connect the channel in Go Live."
        if prov == "zernio":
            from fanops.errors import ZernioAuthError
            from fanops.post import zernio as _zernio  # module ref so a test monkeypatch on the symbol applies

            try:
                if not _zernio.zernio_check_auth(cfg):
                    return (
                        "Zernio unreachable — publishing now would submit then park. Check ZERNIO_API_KEY / the "
                        "Zernio API; see docs/design/zernio-switchover.md."
                    )
            except ZernioAuthError as exc:
                return str(exc)
    return None


def preflight_publish_media(cfg: Config, post, led=None) -> str | None:
    """Return an error string when local media exceeds backend caps (fail BEFORE network). Shrinks when possible."""
    from fanops.post.compress import (
        fits_cap,
        media_path_for_post,
        publish_backend_for_post,
        upload_cap_bytes,
    )

    led = led if led is not None else Ledger.load(cfg)
    backend = publish_backend_for_post(cfg, post)
    cap = upload_cap_bytes(cfg, post, backend)
    if cap is None:
        return None
    if fits_cap(cfg, led, post, backend=backend):
        return None
    path = media_path_for_post(cfg, led, post)
    size = path.stat().st_size if path else 0
    return f"oversize: {size} bytes > {cap} — re-render shorter"


def reconcile_inflight(cfg: Config) -> ActionResult:
    """Poll backends for permalinks on in-flight posts (Studio reconcile strip)."""
    if not cfg.is_live:
        return ActionResult(ok=False, error="Publishing is off — turn on Go Live before checking for links.")
    from fanops.reconcile import reconcile_due

    try:
        summary = reconcile_due(cfg)
    except (*LEDGER_ERRORS, *ZERNIO_ERRORS, NoStatusBackendError) as exc:
        get_logger(cfg)("reconcile", "-", "reconcile_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"reconcile failed: {str(exc)[:160]}")
    detail = {"outcome": "reconciled", **summary}
    if refused := summary["auth_refused"]:
        return ActionResult(ok=False, error="; ".join(refused.values()), detail=detail)
    return ActionResult(ok=True, detail=detail)


def publish_now(cfg: Config, post_id: str, *, confirmed: bool = True) -> ActionResult:
    """Ship ONE reviewed post IMMEDIATELY from the Studio (milestone 5: publish in the UI) via the
    SAME poster path the pipeline uses (post.run.publish_post) — IGNORING the post's (future) schedule,
    so the occasional-batch operator can review then ship without waiting for the schedule or touching
    the CLI. Same live-publish confirm + naming of a refused login as run_advance; queued-only; scoped to
    THIS post (other scheduled posts are untouched). Distinct from mark_published (Track B: 'I posted by
    hand') — this actually drives the poster."""
    from fanops.post.run import publish_post

    if cfg.is_live and not confirmed:
        return ActionResult(
            ok=False,
            error=f"LIVE backend ({cfg.effective_publish_mode()}): this "
            "PUBLISHES the post to a real account — tick the confirm box, then click again.",
        )
    # Short lock-free guard read for a friendly message; publish_post's own CLAIM transaction is the
    # authoritative queued-only gate (a state change in the gap is re-validated there -> a clean no-op).
    led = Ledger.load(cfg)
    if post_id not in led.posts:
        return ActionResult(ok=False, error=f"no such post: {post_id}")
    post = led.posts[post_id]
    st = post.state
    if st is not PostState.queued:
        return ActionResult(ok=False, error=f"post {post_id} is {st.value} — only a queued post can be published")
    if err := _studio_publish_guard(cfg, post):
        return ActionResult(ok=False, error=err)
    # U3: the same decision the claim makes — a post `send_hold` holds is not sent.
    from fanops.caption_compose import send_hold

    if (held := send_hold(cfg, led, post)) is not None:
        return ActionResult(ok=False, error=f"post {post_id} is held — {held}")
    if pf := preflight_publish_media(cfg, post, led=led):
        try:
            with Ledger.transaction(cfg) as led:
                p = led.posts.get(post_id)
                if p is not None:
                    led.set_post_state(post_id, PostState.failed, error_kind=ErrorKind.bad_payload, error_reason=pf)
        except LEDGER_ERRORS as exc:  # the post stays queued; the operator still learns why it was not sent
            get_logger(cfg)("publish", post_id, "preflight_not_saved", level="warning", err=str(exc)[:160])
        return ActionResult(ok=False, error=pf)
    try:
        # network runs OUTSIDE the ledger lock (per-post claim->network->finalize) — the Studio no longer
        # holds the flock across the publish round-trip, so a concurrent daemon pass isn't starved.
        state = publish_post(cfg, post_id)
    except (*LEDGER_ERRORS, PosterConfigError, ValueError) as exc:
        # A non-auth failure (media upload RuntimeError, corrupt clip.path, etc.) must NOT escape to
        # Flask as a 500 — the cockpit surfaces it cleanly (mirrors run_advance's broad catch).
        get_logger(cfg)("publish", post_id, "publish_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"publish failed: {str(exc)[:160]}")
    if isinstance(state, AuthError):
        return ActionResult(ok=False, error=f"not sent, the post stays queued: {state}")
    # ONLY 'published' is success: _publish_one advances submitted -> published on a clean poster return,
    # so any other terminal state means the post did NOT fully ship. A None return means the CLAIM gate
    # found it no longer queued (e.g. a concurrent daemon pass just claimed it between the guard read and
    # the claim) — tell the operator to retry rather than print a confusing "post is None".
    if state in ("published", "needs_reconcile", "submitted"):
        pub = Ledger.load(cfg).posts.get(post_id)
        outcome = "live_shipped" if state == "published" else "inflight_submitted"
        write_audit(cfg, "publish_now", [post_id], reason="studio_publish_now", backend=cfg.effective_publish_mode())
        return ActionResult(
            ok=True,
            detail={
                "post_id": post_id,
                "state": state,
                "outcome": outcome,
                "submission_id": getattr(pub, "submission_id", None),
                "public_url": getattr(pub, "public_url", None),
                "backend": cfg.effective_publish_mode(),
            },
        )
    if state is None:
        return ActionResult(
            ok=False, error="post was not claimable (it may be publishing already) — refresh and try again"
        )
    return ActionResult(ok=False, error=f"publish did not complete (post is {state}) — see the run log")
