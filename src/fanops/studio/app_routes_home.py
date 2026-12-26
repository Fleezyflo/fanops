"""The Home page."""

from __future__ import annotations

from flask import render_template

from fanops.config import Config
from fanops.studio import views, views_home
from fanops.studio.app_request import Routes


def index(cfg: Config) -> str:
    return render_template(
        "home.html",
        status=views_home.home_status(cfg),
        accounts_panel=views_home.home_accounts_panel(cfg),
        calendar=views_home.home_week_calendar(cfg),
        zero_post_clips=views_home.zero_post_clips(cfg),
        tab="home",
    )


def home_daemon_health(cfg: Config) -> str:
    return render_template("_daemon_health.html", **views.pump_banner(cfg))


ROUTES: Routes = (
    ("GET", "/", index),
    ("GET", "/home/daemon-health", home_daemon_health),
)
