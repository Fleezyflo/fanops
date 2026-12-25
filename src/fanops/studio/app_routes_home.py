"""The Home page.

register_home_routes(app, cfg) registers them under their ORIGINAL endpoint names
(url_for byte-identical); create_app calls it."""

from __future__ import annotations

from flask import render_template

from fanops.studio import views, views_home


def register_home_routes(app, cfg):
    @app.get("/")
    def index():
        return render_template(
            "home.html",
            status=views_home.home_status(cfg),
            accounts_panel=views_home.home_accounts_panel(cfg),
            calendar=views_home.home_week_calendar(cfg),
            zero_post_clips=views_home.zero_post_clips(cfg),
            tab="home",
        )

    @app.get("/home/daemon-health")
    def home_daemon_health():
        # WS-D1 Phase 2: the launchd PIPELINE-DRIVER liveness banner, htmx-loaded on Home (mirrors
        # /golive/health) so a dead/stale driver surfaces where the operator looks instead of rotting
        # exit-127 unseen. Fail-open: daemon_health_strip is None when the snapshot is missing -> empty partial.
        return render_template("_daemon_health.html", daemon=views.daemon_health_strip(cfg))
