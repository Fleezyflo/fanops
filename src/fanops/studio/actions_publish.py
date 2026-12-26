"""What the Studio does with a post that goes out, without Flask: send it now, look what became of it, or note that it
was posted by hand."""

from __future__ import annotations

from fanops.accounts import Accounts, effective_publish_mode, not_connected_note
from fanops.caption_compose import send_hold
from fanops.config import Config
from fanops.errors import LEDGER_ERRORS, AuthError, ErrorKind, NoStatusBackendError, PosterConfigError, ZernioAuthError
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Platform, Post, PostState
from fanops.pipeline_run import paused, paused_path
from fanops.post.compress import fits_cap, media_path_for_post, publish_backend_for_post, upload_cap_bytes
from fanops.post.run import publish_post
from fanops.post.zernio import ZERNIO_ERRORS, zernio_check_auth
from fanops.reconcile import reconcile_due, record_published
from fanops.studio.actions_common import ActionResult
from fanops.text import post_link

# What the operator may have posted by hand: all that is not out yet.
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
    return ActionResult(ok=True, ids=(post_id,), detail={"post_id": post_id, "url": link[0]})


def _studio_publish_guard(cfg: Config, post: Post | None = None) -> str | None:
    """Why a post cannot be sent now, or None. The operator's pause comes first, and nothing is asked or sent then. For
    a post its provider's login is tried, so that a refused one says so here."""
    if paused(cfg):
        return f"Publishing is paused ({paused_path(cfg)}) — resume to send."
    if not cfg.settings.FANOPS_LIVE:
        return "Publishing is off — nothing is sent until you go live."
    if post is not None:
        accts = Accounts.load(cfg)
        prov = accts.effective_provider(post.account, post.platform)
        if prov is None or (
            post.platform is Platform.youtube and not accts.channel_provider_if_ready(post.account, post.platform)
        ):
            return f"{post.account}/{post.platform.value} {not_connected_note(post.account, post.platform)}"
        if prov == "zernio":
            try:
                if not zernio_check_auth(cfg):
                    return (
                        "Zernio unreachable — publishing now would submit then park. Check ZERNIO_API_KEY / the "
                        "Zernio API; see docs/design/zernio-switchover.md."
                    )
            except ZernioAuthError as exc:
                return str(exc)
    return None


def preflight_publish_media(cfg: Config, post: Post, led: Ledger | None = None) -> str | None:
    """Why the clip's file is too large for the provider, or None. It is made smaller first when that is possible."""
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
    """Ask the providers what became of the posts on their way."""
    if not cfg.settings.FANOPS_LIVE:
        return ActionResult(ok=False, error="Publishing is off — turn on Go Live before checking for links.")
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
    """Send one approved post now, whatever its time, by the same way as a pass (`post.run.publish_post`). While
    publishing is on it asks to be confirmed. `mark_published` is for one that was posted by hand."""
    if cfg.settings.FANOPS_LIVE and not confirmed:
        return ActionResult(
            ok=False,
            error=f"LIVE backend ({effective_publish_mode(cfg)}): this "
            "PUBLISHES the post to a real account — tick the confirm box, then click again.",
        )
    # Only for the message. `publish_post` asks again when it claims the post.
    led = Ledger.load(cfg)
    if post_id not in led.posts:
        return ActionResult(ok=False, error=f"no such post: {post_id}")
    post = led.posts[post_id]
    st = post.state
    if st is not PostState.queued:
        return ActionResult(ok=False, error=f"post {post_id} is {st.value} — only a queued post can be published")
    if err := _studio_publish_guard(cfg, post):
        return ActionResult(ok=False, error=err)
    if (held := send_hold(cfg, led, post)) is not None:
        return ActionResult(ok=False, error=f"post {post_id} is held — {held}")
    if pf := preflight_publish_media(cfg, post, led=led):
        try:
            with Ledger.transaction(cfg) as led:
                p = led.posts.get(post_id)
                if p is not None:
                    led.set_post_state(post_id, PostState.failed, error_kind=ErrorKind.bad_payload, error_reason=pf)
        except LEDGER_ERRORS as exc:
            get_logger(cfg)("publish", post_id, "preflight_not_saved", level="warning", err=str(exc)[:160])
        return ActionResult(ok=False, error=pf)
    try:
        state = publish_post(cfg, post_id)
    except (*LEDGER_ERRORS, PosterConfigError, ValueError) as exc:
        get_logger(cfg)("publish", post_id, "publish_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"publish failed: {str(exc)[:160]}")
    if isinstance(state, AuthError):
        return ActionResult(ok=False, error=f"not sent, the post stays queued: {state}")
    # None: it was no longer approved when `publish_post` claimed it, because a pass was faster.
    if state in ("published", "needs_reconcile", "submitted"):
        pub = Ledger.load(cfg).posts.get(post_id)
        outcome = "live_shipped" if state == "published" else "inflight_submitted"
        return ActionResult(
            ok=True,
            ids=(post_id,),
            detail={
                "post_id": post_id,
                "state": state,
                "outcome": outcome,
                "submission_id": getattr(pub, "submission_id", None),
                "public_url": getattr(pub, "public_url", None),
                "backend": effective_publish_mode(cfg),
            },
        )
    if state is None:
        return ActionResult(
            ok=False, error="post was not claimable (it may be publishing already) — refresh and try again"
        )
    return ActionResult(ok=False, error=f"publish did not complete (post is {state}) — see the run log")
