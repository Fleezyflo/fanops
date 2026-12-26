"""The Go Live page and its buttons. Every button draws the page's panel again."""

from __future__ import annotations

from flask import render_template, request

from fanops.config import Config
from fanops.health import Severity, deps_from_snapshot, system_health, worst_first
from fanops.studio import golive, views_golive
from fanops.studio.actions_common import ActionResult
from fanops.studio.app_request import Routes, acted


def _panel(cfg: Config, result: ActionResult, discovered: ActionResult | None = None) -> str:
    found = discovered.detail.get("channels", ()) if discovered else ()
    return render_template("_golive_panel.html", status=views_golive.golive_status(cfg, found), result=acted(result))


def golive_view(cfg: Config) -> str:
    return render_template("golive.html", status=views_golive.golive_status(cfg), result=None, tab="golive")


def do_golive_discover(cfg: Config) -> str:
    discovered = golive.discover_channels(cfg)
    return _panel(cfg, discovered, discovered)


def do_golive_adopt(cfg: Config) -> str:
    """Zernio is asked again afterwards, so that the other channels it holds stay on the page."""
    adopted = golive.adopt_channel(cfg, request.form, confirmed=request.form.get("confirm") == "1")
    return _panel(cfg, adopted, golive.discover_channels(cfg))


def do_golive_account_promote(cfg: Config) -> str:
    return _panel(cfg, golive.promote_account(cfg, request.form.get("handle", "")))


def do_golive_account_demote(cfg: Config) -> str:
    return _panel(cfg, golive.demote_account(cfg, request.form.get("handle", "")))


def do_golive_live(cfg: Config) -> str:
    """The only route that turns publishing on. `golive.go_live` checks everything itself, the confirmation too."""
    return _panel(cfg, golive.go_live(cfg, confirmed=request.form.get("confirm") == "1"))


def do_golive_pause(cfg: Config) -> str:
    return _panel(cfg, golive.set_pipeline_paused(cfg, request.form.get("on") == "1"))


def do_golive_zernio_config(cfg: Config) -> str:
    return _panel(cfg, golive.set_zernio_config(cfg, request.form.get("key", "")))


def do_golive_health(cfg: Config) -> str:
    compact = request.args.get("compact")
    live = request.args.get("refresh") == "1" and not compact
    health = system_health(cfg) if live else deps_from_snapshot(cfg)
    # Not knowing is not the same as down, and shows no "Dependency down" banner.
    deps_unknown = next((d.detail for d in health if d.severity is Severity.UNKNOWN), None)
    blocking_deps = [] if deps_unknown else [d for d in health if not d.ok]
    if compact:
        return render_template("_health_pills.html", health=health, deps_unknown=deps_unknown)
    return render_template("_golive_health.html", health=health, blocking_deps=blocking_deps, deps_unknown=deps_unknown)


def golive_readiness(cfg: Config) -> str:
    report = views_golive.golive_readiness(cfg)
    return render_template("_golive_readiness.html", rows=worst_first(report), notes=report.notes)


ROUTES: Routes = (
    ("GET", "/golive", golive_view),
    ("POST", "/golive/discover", do_golive_discover),
    ("POST", "/golive/adopt", do_golive_adopt),
    ("POST", "/golive/account/promote", do_golive_account_promote),
    ("POST", "/golive/account/demote", do_golive_account_demote),
    ("POST", "/golive/live", do_golive_live),
    ("POST", "/golive/pause", do_golive_pause),
    ("POST", "/golive/zernio-config", do_golive_zernio_config),
    ("GET", "/golive/health", do_golive_health),
    ("GET", "/golive/readiness", golive_readiness),
)
