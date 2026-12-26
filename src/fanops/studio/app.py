"""The Studio as a Flask app. Reads take the ledger as it is, without its lock; a write is one `Ledger.transaction` in
`studio.actions_*`."""

from __future__ import annotations

import logging
import os
from functools import partial
from pathlib import Path

from flask import Flask, Response, current_app, g, jsonify, render_template, request
from werkzeug.exceptions import InternalServerError, RequestEntityTooLarge

from fanops.audit import write_audit
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.log import configure, get_logger, init_sentry, scrubber
from fanops.shapes import Object
from fanops.studio import (
    app_routes_golive,
    app_routes_hashtags,
    app_routes_home,
    app_routes_media,
    app_routes_personas,
    app_routes_publish,
    app_routes_review,
    app_routes_run,
    app_routes_schedule,
    views,
    views_common,
    views_home,
    views_posted,
    views_run,
    views_schedule,
)
from fanops.studio.actions_common import ActionResult
from fanops.studio.app_request import Routes, account_arg, acted, source_arg
from fanops.timeutil import to_local_display, to_local_display_hybrid, to_local_input

logger = logging.getLogger(__name__)


# The pages that show the way from Make to Posted, each with its own place on it. Home shows the way and no place.
_SPINE_HERE: dict[str | None, str | None] = {
    "index": None,
    "run_panel": "make",
    "review": "review",
    "schedule": "schedule",
    "posted": "posted",
}
_INFLIGHT_SURFACES = set(_SPINE_HERE) | {"publish_panel"}
_SLOW_S = 1.0  # a request that takes longer is named in the log

_HERE = Path(__file__).resolve().parent
_PID = os.getpid()


def fingerprint(cfg: Config) -> Response:
    """Which code this process runs, for the keeper, which restarts it when the code on disk is newer."""
    return jsonify(
        {
            "sha": cfg.host.running_code,
            "generation": cfg.settings.FANOPS_STUDIO_GENERATION,
            "pid": _PID,
            "start_time": current_app.config["FANOPS_STARTED"],
            "label": cfg.root.name,
        }
    )


ROUTES: Routes = (
    ("GET", "/_fingerprint", fingerprint),
    *app_routes_home.ROUTES,
    *app_routes_review.ROUTES,
    *app_routes_schedule.ROUTES,
    *app_routes_run.ROUTES,
    *app_routes_media.ROUTES,
    *app_routes_publish.ROUTES,
    *app_routes_personas.ROUTES,
    *app_routes_golive.ROUTES,
    *app_routes_hashtags.ROUTES,
)


# Stored times are UTC; a page shows them in the operator's zone. Each filter gives "" for no time, so a cell can say
# `{{ t | localdt or '—' }}`.


def localdt(cfg: Config, ts: str | None) -> str:
    return to_local_display(ts, cfg.settings.FANOPS_OPERATOR_TZ)


def localdt_hybrid(cfg: Config, ts: str | None) -> str:
    return to_local_display_hybrid(ts, cfg.settings.FANOPS_OPERATOR_TZ, now=cfg.host.now())


def localinput(cfg: Config, ts: str | None) -> str:
    """What an <input type=datetime-local> edits. `app_request.time_arg` reads it back."""
    return to_local_input(ts, cfg.settings.FANOPS_OPERATOR_TZ)


def _system_strip(cfg: Config) -> views.SystemStrip:
    """The strip of this request, for `base.html` and the workflow bar. A partial has neither, so it asks for nothing."""
    if "system_strip" not in g:
        g.system_strip = views.build_system_strip(cfg)
    return g.system_strip


def _navigation(cfg: Config) -> Object:
    """The filters every link of the navigation keeps, and the Config, which a page asks whether publishing is on."""
    return {"nav_account": account_arg(), "active_source": source_arg(), "cfg": cfg}


def _account_session(cfg: Config) -> Object:
    account = account_arg()
    if not account:
        return {}
    work: views_home.Work = {"awaiting": 0, "scheduled": 0, "failed": 0, "inflight": 0}
    if request.endpoint in _INFLIGHT_SURFACES:
        work = views_home.account_work_counts(cfg).get(account, work)
    return {"account_session": {"handle": account, **work}}


def _inflight_watch(cfg: Config) -> Object:
    if request.endpoint not in _INFLIGHT_SURFACES:
        return {}
    try:
        return {"inflight_watch": views_schedule.inflight_watch(views.led_for_request(cfg), cfg, account=account_arg())}
    except (ControlFileError, OSError) as exc:
        logger.warning("inflight_watch inject failed (empty watch): %s", exc)
        return {"inflight_watch": []}


def _spine(cfg: Config) -> Object:
    """The way from Make to Posted with the one next thing to do, on the pages that show it. The error page is drawn through
    here too, so a ledger that cannot be read must not raise again."""
    if request.endpoint not in _SPINE_HERE:
        return {}
    try:
        status = views_home.home_status(cfg)
    except ControlFileError:
        return {}
    counts = status.counts
    then: dict[str, str] = {}
    if counts.get("awaiting", 0) > 0:
        then = views_home.review_nav_params(cfg, account_arg())
    elif counts.get("failed", 0) > 0:
        then = {"delivery": "failed"}
    elif counts.get("inflight", 0) > 0:
        then = {"delivery": "inflight"}
    return {
        "spine": views_home.build_spine(
            counts=counts,
            has_accounts=bool(status.accounts),
            here=_SPINE_HERE[request.endpoint],
            inflight=counts.get("inflight", 0),
            blocked_gates=_system_strip(cfg)["questions"],
            next_params=then,
        )
    }


def _look_at_the_clock(cfg: Config) -> None:
    g.began = cfg.host.monotonic()


def _name_a_slow_one(cfg: Config, response: Response) -> Response:
    if (took := cfg.host.monotonic() - g.began) > _SLOW_S:
        route = request.url_rule.rule if request.url_rule else request.path
        get_logger(cfg)("studio", route, "slow", level="warning", method=request.method, seconds=round(took, 1))
    return response


def _leave_a_line(cfg: Config, response: Response) -> Response:
    """Every button leaves one line in the audit log, a refused one with the reason. A route keeps what its action
    answered with `acted`."""
    if request.method == "POST" and request.url_rule is not None:
        result: ActionResult = g.result
        write_audit(cfg, request.path, result.ids, ok=result.ok, reason=result.error or "", detail=result.detail)
    return response


# Both handlers draw the standalone error.html: it must not ask for the ledger or the accounts, since loading them may be
# what failed. htmx 2.x drops an answer that is no 2xx, so a panel gets a 200 for the operator to see it.


def _control_file_error(cfg: Config, e: ControlFileError) -> tuple[str, int]:
    """A file under 00_control or a setting that cannot be read, on any page. A setting is read again here, so that a reload
    finds it mended."""
    cfg.read_env_file()
    acted(ActionResult(ok=False, error=str(e)))
    return render_template(
        "error.html",
        title="Control file unreadable",
        message=str(e),
        hint="A file under 00_control/, or a setting in .env, could not be read, so the cockpit can't load. Fix it and "
        "reload this page — nothing was changed.",
    ), 200


def _request_failed(cfg: Config, e: InternalServerError) -> tuple[str, int]:
    """The boundary an unexpected failure in a request stops at."""
    exc = e.original_exception or e
    err = scrubber(cfg)(f"{type(exc).__name__}: {exc}")[:200]
    get_logger(cfg)("studio", request.path, "request_failed", level="error", method=request.method, err=err)
    acted(ActionResult(ok=False, error=err))
    return render_template(
        "error.html",
        title="This request failed",
        message=err,
        hint="The Studio hit an error it does not handle. It is in run.log and studio.err. Reload the page, and check "
        "what the last action changed before you repeat it.",
    ), 200 if request.headers.get("HX-Request") else 500


def create_app(cfg: Config) -> Flask:
    configure(cfg)
    init_sentry(cfg, flask=True)
    app = Flask(__name__, template_folder=str(_HERE / "templates"), static_folder=str(_HERE / "static"))
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.config["FANOPS_CFG"] = cfg
    app.config["FANOPS_STARTED"] = cfg.host.now().isoformat()
    for method, path, view in ROUTES:
        app.add_url_rule(path, view.__name__, methods=[method])
        app.endpoint(view.__name__)(partial(view, cfg))
    app.add_template_filter(partial(localdt, cfg), "localdt")
    app.add_template_filter(partial(localdt_hybrid, cfg), "localdt_hybrid")
    app.add_template_filter(partial(localinput, cfg), "localinput")
    app.add_template_filter(views_posted.operator_error)
    app.add_template_filter(views_posted.failure_label)
    app.add_template_global(views_run.run_next_step)
    app.add_template_global(views_posted.bar_pct)
    app.add_template_global(views_common.term_def)
    app.add_template_global(partial(_system_strip, cfg), "read_system_strip")
    app.context_processor(partial(_navigation, cfg))
    app.context_processor(partial(_account_session, cfg))
    app.context_processor(partial(_inflight_watch, cfg))
    app.context_processor(partial(_spine, cfg))
    app.before_request(partial(_look_at_the_clock, cfg))
    app.after_request(partial(_name_a_slow_one, cfg))
    app.after_request(partial(_leave_a_line, cfg))
    app.register_error_handler(RequestEntityTooLarge, partial(app_routes_run.too_large, cfg))
    app.register_error_handler(ControlFileError, partial(_control_file_error, cfg))
    app.register_error_handler(InternalServerError, partial(_request_failed, cfg))
    return app
