"""The Home page.

register_home_routes(app, cfg) registers them under their ORIGINAL endpoint names
(url_for byte-identical); create_app calls it."""

from __future__ import annotations

from flask import Flask, render_template

from fanops.config import Config
from fanops.studio import views, views_home


def register_home_routes(app: Flask, cfg: Config) -> None:
    @app.get("/")
    def index() -> str:
        return render_template(
            "home.html",
            status=views_home.home_status(cfg),
            accounts_panel=views_home.home_accounts_panel(cfg),
            calendar=views_home.home_week_calendar(cfg),
            zero_post_clips=views_home.zero_post_clips(cfg),
            tab="home",
        )

    @app.get("/home/daemon-health")
    def home_daemon_health() -> str:
        return render_template("_daemon_health.html", **views.pump_banner(cfg))
