"""Hashtags route group: each video's names and their numbers. GET is network-inert. Read-only."""

from __future__ import annotations

from flask import render_template

from fanops.config import Config
from fanops.studio import views, views_hashtags
from fanops.studio.app_request import Routes


def hashtags_view(cfg: Config) -> str:
    page = views_hashtags.hashtags_page(cfg, led=views.led_for_request(cfg))
    return render_template("hashtags.html", page=page, tab="hashtags")


ROUTES: Routes = (("GET", "/hashtags", hashtags_view),)
