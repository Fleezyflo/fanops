"""Hashtags route group: each video's names and their numbers. GET is network-inert. Read-only."""

from __future__ import annotations

from flask import render_template

from fanops.studio import views, views_hashtags


def register_hashtags_routes(app, cfg):
    @app.get("/hashtags")
    def hashtags_view():
        page = views_hashtags.hashtags_page(cfg, led=views.led_for_request(cfg))
        return render_template("hashtags.html", page=page, tab="hashtags")
