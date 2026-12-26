"""The Manual publish page: approved posts to put up by hand, or to send now."""

from __future__ import annotations

from flask import render_template, request

from fanops.config import Config
from fanops.studio import actions_publish, views_run
from fanops.studio.app_request import Routes, account_arg, acted, offset_arg, row_chips
from fanops.studio.views_common import paginate


def publish_panel(cfg: Config) -> str:
    """A page of the posts that wait to be posted by hand, each with its clip to download, its caption to copy and a "Mark
    posted" button. The total stays visible."""
    account = account_arg()
    now = cfg.host.now()
    rows_full = views_run.publish_queue(cfg, now=now)  # the chips count every account
    rows = rows_full if account is None else views_run.publish_queue(cfg, now=now, account=account)
    page = paginate(rows, offset_arg())
    chips = row_chips([r["account"] for r in rows_full], "publish_panel", account)
    return render_template("publish.html", rows=page.items, page=page, tab="publish", **chips)


def do_mark_posted(cfg: Config, post_id: str) -> str:
    result = acted(actions_publish.mark_published(cfg, post_id, request.form.get("url") or None))
    return render_template("_result.html", result=result)


def do_publish_now(cfg: Config, post_id: str) -> str:
    """Send one reviewed post at once, whatever its time, the way the pump sends it."""
    result = acted(actions_publish.publish_now(cfg, post_id, confirmed=bool(request.form.get("confirm"))))
    return render_template("_publish_outcome.html", result=result)


ROUTES: Routes = (
    ("GET", "/publish", publish_panel),
    ("POST", "/publish/posted/<post_id>", do_mark_posted),
    ("POST", "/publish/now/<post_id>", do_publish_now),
)
