"""The Review page: one account's posts that wait for a decision. Approve the ticked ones, approve one with changes, or
reject; a clip on hold is let go."""

from __future__ import annotations

from flask import Flask, abort, render_template, request

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Post
from fanops.shapes import Object
from fanops.studio import actions_approve, actions_run, views, views_review
from fanops.studio.actions_common import ActionResult
from fanops.studio.app_request import account_arg, acted, batch_arg, offset_arg, source_arg
from fanops.studio.views_common import REVIEW_FEED_SLICE, paginate


def register_review_routes(app: Flask, cfg: Config) -> None:
    def _feed(account: str | None, waiting: dict[str, list[Post]]) -> Object:
        """One page of the account's cards, for the page itself and for what loads while the operator scrolls."""
        page = paginate(waiting.get(account or "", []), offset_arg(), page_size=REVIEW_FEED_SLICE)
        led = views.led_for_request(cfg)
        return {
            "feed": views_review.cards(cfg, led, page.items, now=cfg.host.now()),
            "feed_page": page,
            "feed_account": account,
            "active_batch": batch_arg(),
            "active_source": source_arg(),
        }

    def _waits(account: str | None, waiting: dict[str, list[Post]]) -> int:
        return sum(len(posts) for handle, posts in waiting.items() if account in (None, handle))

    def _context(result: ActionResult | None = None) -> Object:
        """The account asked for, or the only one with something to decide. With several, the page asks which."""
        led = views.led_for_request(cfg)
        waiting = views_review.waiting(led, batch=batch_arg(), source=source_arg())
        accounts = Accounts.load(cfg)
        held = views_review.held_clips(cfg, led, [a.handle for a in accounts.active()], source=source_arg())
        handles = sorted({*waiting, *held})
        account = account_arg() or (handles[0] if len(handles) == 1 else None)
        rows = [(handle, accounts.non_active_row(handle)) for handle in handles]
        return {
            **_feed(account, waiting),
            "waiting": {handle: len(waiting.get(handle, [])) for handle in handles},
            "on_hold": {handle: len(clips) for handle, clips in held.items()},
            "waits": _waits(account, waiting),
            "shown": _waits(account, waiting),
            "resting": {handle: row.status.value for handle, row in rows if row is not None},
            "held": held.get(account, []) if account else [],
            "result": result,
            "tab": "review",
        }

    def _panel(result: ActionResult) -> str:
        return render_template("_review_body.html", **_context(acted(result)))

    @app.get("/review")
    def review() -> str:
        return render_template("review.html", **_context())

    @app.get("/review/feed-slice")
    def review_feed_slice() -> str:
        account = account_arg()
        if account is None:
            abort(404)
        led = views.led_for_request(cfg)
        waiting = views_review.waiting(led, batch=batch_arg(), source=source_arg())
        return render_template("_review_feed_slice.html", **_feed(account, waiting))

    @app.get("/review/live")
    def review_live() -> str:
        """What waits now, beside what waited when the page was drawn (`shown`). Asked for every 30 seconds, so the ledger's
        file counts."""
        account, batch, source = account_arg(), batch_arg(), source_arg()
        waits = sum(
            account in (None, post.account) and batch in (None, post.batch) and source in (None, post.video)
            for post in Ledger.counts(cfg).waiting
        )
        return render_template(
            "_review_live.html",
            waits=waits,
            shown=request.args.get("shown", 0, type=int),
            feed_account=account,
            active_batch=batch,
            active_source=source,
        )

    @app.post("/posts/approve")
    def do_approve_posts() -> str:
        ids = request.form.getlist("ids")
        return _panel(actions_approve.approve_posts(cfg, ids, confirmed=bool(request.form.get("batch_confirm"))))

    @app.post("/posts/approve-with-edits/<post_id>")
    def do_approve_with_edits(post_id: str) -> str:
        caption, hook = request.form.get("caption", ""), request.form.get("hook")
        return _panel(actions_approve.approve_with_edits(cfg, post_id, caption=caption, hook=hook))

    @app.post("/posts/reject")
    def do_reject_posts() -> str:
        return _panel(actions_approve.reject_posts(cfg, request.form.getlist("ids")))

    @app.post("/unhold/<clip_id>")
    def do_unhold(clip_id: str) -> str:
        return _panel(actions_run.release_held_clip(cfg, clip_id))
