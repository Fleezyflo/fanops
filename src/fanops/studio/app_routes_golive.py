"""The Go Live page and its buttons. Every button draws the page's panel again."""

from __future__ import annotations

from flask import Flask, render_template, request

from fanops.config import Config
from fanops.health import Severity, deps_from_snapshot, system_health, worst_first
from fanops.studio import golive, views_golive
from fanops.studio.actions_common import ActionResult
from fanops.studio.app_request import acted


def register_golive_routes(app: Flask, cfg: Config) -> None:
    def _panel(result: ActionResult, discovered: ActionResult | None = None) -> str:
        found = ((discovered and discovered.detail) or {}).get("channels", ())
        return render_template(
            "_golive_panel.html", status=views_golive.golive_status(cfg, found), result=acted(result)
        )

    @app.get("/golive")
    def golive_view() -> str:
        return render_template("golive.html", status=views_golive.golive_status(cfg), result=None, tab="golive")

    @app.post("/golive/discover")
    def do_golive_discover() -> str:
        discovered = golive.discover_channels(cfg)
        return _panel(discovered, discovered)

    @app.post("/golive/adopt")
    def do_golive_adopt() -> str:
        """Zernio is asked again afterwards, so that the other channels it holds stay on the page."""
        adopted = golive.adopt_channel(cfg, request.form, confirmed=request.form.get("confirm") == "1")
        return _panel(adopted, golive.discover_channels(cfg))

    @app.post("/golive/account/promote")
    def do_golive_account_promote() -> str:
        return _panel(golive.promote_account(cfg, request.form.get("handle", "")))

    @app.post("/golive/account/demote")
    def do_golive_account_demote() -> str:
        return _panel(golive.demote_account(cfg, request.form.get("handle", "")))

    @app.post("/golive/live")
    def do_golive_live() -> str:
        """The only route that turns publishing on. `golive.go_live` checks everything itself, the confirmation too."""
        return _panel(golive.go_live(cfg, confirmed=request.form.get("confirm") == "1"))

    @app.post("/golive/pause")
    def do_golive_pause() -> str:
        return _panel(golive.set_pipeline_paused(cfg, request.form.get("on") == "1"))

    @app.post("/golive/zernio-config")
    def do_golive_zernio_config() -> str:
        return _panel(golive.set_zernio_config(cfg, request.form.get("key", "")))

    @app.post("/golive/learn-amplify")
    def do_golive_learn_amplify() -> str:
        return _panel(golive.set_learn_amplify(cfg, request.form.get("on") == "1"))

    @app.get("/golive/health")
    def do_golive_health() -> str:
        compact = request.args.get("compact")
        live = request.args.get("refresh") == "1" and not compact
        health = system_health(cfg) if live else deps_from_snapshot(cfg)
        # Not knowing is not the same as down, and shows no "Dependency down" banner.
        deps_unknown = next((d.detail for d in health if d.severity is Severity.UNKNOWN), None)
        blocking_deps = [] if deps_unknown else [d for d in health if not d.ok]
        if compact:
            return render_template("_health_pills.html", health=health, deps_unknown=deps_unknown)
        return render_template(
            "_golive_health.html", health=health, blocking_deps=blocking_deps, deps_unknown=deps_unknown
        )

    @app.get("/golive/readiness")
    def golive_readiness() -> str:
        report = views_golive.golive_readiness(cfg)
        return render_template("_golive_readiness.html", rows=worst_first(report), notes=report.notes)
