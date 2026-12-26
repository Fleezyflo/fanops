"""The Studio as a Flask app. Reads take the ledger as it is, without its lock; a write is one `Ledger.transaction` in
`studio.actions_*`."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from flask import Flask, Response, g, jsonify, render_template, request
from werkzeug.exceptions import InternalServerError

from fanops.audit import write_audit
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.log import configure, get_logger, init_sentry, scrubber
from fanops.shapes import Object
from fanops.studio import (
    actions_publish,
    views,
    views_common,
    views_home,
    views_posted,
    views_run,
    views_schedule,
)
from fanops.studio.actions_common import ActionResult
from fanops.studio.app_request import account_arg, acted, offset_arg, row_chips, source_arg
from fanops.studio.app_routes_golive import register_golive_routes
from fanops.studio.app_routes_hashtags import register_hashtags_routes
from fanops.studio.app_routes_home import register_home_routes
from fanops.studio.app_routes_media import register_media_routes
from fanops.studio.app_routes_personas import register_personas_routes
from fanops.studio.app_routes_review import register_review_routes
from fanops.studio.app_routes_run import register_run_routes
from fanops.studio.app_routes_schedule import register_schedule_routes
from fanops.timeutil import (
    to_local_display,
    to_local_display_hybrid,
    to_local_input,
)  # local-time rendering at the web boundary

logger = logging.getLogger(__name__)


# Slice 1: which endpoints carry the workflow spine, mapping each to its stage key ('here'). `index` shows the
# stepper with no active stage (None). Everything else (Setup/Insights/htmx partials/404) has none.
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


def create_app(cfg: Config) -> Flask:
    configure(cfg)
    init_sentry(cfg, flask=True)
    started = cfg.host.now().isoformat()
    app = Flask(__name__, template_folder=str(_HERE / "templates"), static_folder=str(_HERE / "static"))
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.config["FANOPS_CFG"] = cfg

    # Stored times are canonical UTC; render them in the operator's local tz. `localdt` -> friendly display,
    # `localinput` -> the naive-local value an <input type=datetime-local> edits. (Inverse: time_arg in app_request.)
    # Both return "" on None/absent/garbage, so a display cell reads `{{ t | localdt or '—' }}` (filter binds
    # tighter than `or` in Jinja, so the dash is the fallback for an empty/missing time).
    @app.template_filter()
    def localdt(ts: str | None) -> str:
        return to_local_display(ts, cfg.settings.FANOPS_OPERATOR_TZ)

    @app.template_filter()
    def localdt_hybrid(ts: str | None) -> str:
        return to_local_display_hybrid(ts, cfg.settings.FANOPS_OPERATOR_TZ, now=cfg.host.now())

    @app.template_filter()
    def localinput(ts: str | None) -> str:
        return to_local_input(ts, cfg.settings.FANOPS_OPERATOR_TZ)

    # S3: the Make tab's "do this next" projection (pipeline_status counts -> {key,label,hint}). A Jinja GLOBAL so
    # _run_next.html reads it off the `status` BOTH render paths already pass — no handler change. Pure + fail-open.
    app.add_template_global(views_run.run_next_step)
    # S6: proportional micro-bar width (value vs the column peak from metric_peaks). Jinja GLOBAL so the
    # Posted/Results tables read it directly off the `peaks` dict the routes pass. Pure + fail-safe.
    app.add_template_global(views_posted.bar_pct)
    # S9: the plain-language glossary lookup. A Jinja GLOBAL (not a context processor) so the _term.html macro —
    # which is imported context-isolated via {% from %} — can resolve term_def() inside itself. Pure, fail-soft.
    app.add_template_global(views_common.term_def)
    app.add_template_filter(views_posted.operator_error)
    app.add_template_filter(views_posted.failure_label)

    @app.context_processor
    def _inject_nav_account() -> Object:
        # Face 4 SPINE: the active ?account= filter, injected GLOBALLY so base.html's nav links carry it
        # across tabs (cross-tab persistence — pick @a on Review, it stays @a when you click Schedule) and the
        # header shows a clearable "Filtering @x" indicator. Nav-level propagation, NOT a chip-row relocation:
        # the per-surface chip rows + their R1 htmx-swap scope preservation + live counts are untouched. None
        # (no filter / a partial swap with no request args) -> url_for drops the param -> byte-identical nav.
        # `cfg`: a page asks the settings themselves whether publishing is on.
        return {
            "nav_account": account_arg(),
            "active_source": source_arg(),
            "cfg": cfg,
        }

    def _system_strip() -> views.SystemStrip:
        """The strip of this request, for `base.html` and the workflow bar. A partial has neither, so it asks for nothing."""
        if "system_strip" not in g:
            g.system_strip = views.build_system_strip(cfg)
        return g.system_strip

    app.add_template_global(_system_strip, "read_system_strip")

    @app.context_processor
    def _inject_account_session() -> Object:
        acct = account_arg()
        if not acct:
            return {}
        empty: views_home.Work = {"awaiting": 0, "scheduled": 0, "failed": 0, "inflight": 0}
        if request.endpoint not in _INFLIGHT_SURFACES:
            return {"account_session": {"handle": acct, **empty}}
        wc = views_home.account_work_counts(cfg).get(acct, empty)
        return {"account_session": {"handle": acct, **wc}}

    @app.context_processor
    def _inject_inflight_watch() -> Object:
        if request.endpoint not in _INFLIGHT_SURFACES:
            return {}
        try:
            led = views.led_for_request(cfg)
            acct = account_arg()
            return {"inflight_watch": views_schedule.inflight_watch(led, cfg, account=acct)}
        except (ControlFileError, OSError) as exc:
            logger.warning("inflight_watch inject failed (empty watch): %s", exc)
            return {"inflight_watch": []}

    @app.context_processor
    def _inject_spine() -> Object:
        # Slice 1: the workflow stepper (Make→Review→Schedule→Posted + one next-action CTA). Injected ONLY on the
        # workflow surfaces (Home + Make/Review/Schedule/Posted); every other endpoint returns {} so `spine` is
        # undefined and base.html renders nothing — no ledger read on Setup/Insights pages or htmx partial swaps.
        # `index` maps to None (the spine shows the path but highlights no stage). The error page is rendered through here too, so a
        # ledger that cannot be read must not raise again.
        if request.endpoint not in _SPINE_HERE:
            return {}
        try:
            st = views_home.home_status(cfg)
        except ControlFileError:
            return {}
        np: dict[str, str] = {}
        if st.counts.get("awaiting", 0) > 0:
            np = views_home.review_nav_params(cfg, account_arg())
        elif st.counts.get("failed", 0) > 0:
            np = {"delivery": "failed"}
        elif st.counts.get("inflight", 0) > 0:
            np = {"delivery": "inflight"}
        return {
            "spine": views_home.build_spine(
                counts=st.counts,
                has_accounts=bool(st.accounts),
                here=_SPINE_HERE[request.endpoint],
                inflight=st.counts.get("inflight", 0),
                blocked_gates=_system_strip()["questions"],
                next_params=np,
            )
        }

    @app.get("/_fingerprint")
    def fingerprint() -> Response:
        """MOL-728: deployment freshness fingerprint. The managed-service lifecycle
        uses this to verify the resident was successfully cycled onto current code."""
        return jsonify(
            {
                "sha": cfg.host.running_code,
                "generation": cfg.settings.FANOPS_STUDIO_GENERATION,
                "pid": _PID,
                "start_time": started,
                "label": cfg.root.name,
            }
        )

    @app.before_request
    def _look_at_the_clock() -> None:
        g.began = cfg.host.monotonic()

    @app.after_request
    def _name_a_slow_one(response: Response) -> Response:
        if (took := cfg.host.monotonic() - g.began) > _SLOW_S:
            route = request.url_rule.rule if request.url_rule else request.path
            get_logger(cfg)("studio", route, "slow", level="warning", method=request.method, seconds=round(took, 1))
        return response

    @app.after_request
    def _leave_a_line(response: Response) -> Response:
        """Every button leaves one line in the audit log, a refused one with the reason. A route keeps what its action
        answered with `acted`."""
        if request.method == "POST" and request.url_rule is not None:
            result: ActionResult = g.result
            write_audit(cfg, request.path, result.ids, ok=result.ok, reason=result.error or "", detail=result.detail)
        return response

    register_home_routes(app, cfg)

    register_review_routes(app, cfg)

    register_schedule_routes(app, cfg)

    register_run_routes(app, cfg)

    register_media_routes(app, cfg)

    @app.get("/publish")
    def publish_panel() -> str:
        # Track B: the manual / no-service worklist — queued posts to post by hand, with the clip to
        # download (/media/<post_id>) + the caption to copy + a "Mark posted" button. Capped to a page
        # (the 164-<video>-at-once perf problem); the total stays visible with a show-more link.
        account = account_arg()
        now = cfg.host.now()
        rows_full = views_run.publish_queue(cfg, now=now)  # universe for chips
        rows = rows_full if account is None else views_run.publish_queue(cfg, now=now, account=account)
        page = views_common.paginate(rows, offset_arg())
        return render_template(
            "publish.html",
            rows=page.items,
            page=page,
            tab="publish",
            **row_chips([r["account"] for r in rows_full], "publish_panel", account),
        )

    @app.post("/publish/posted/<post_id>")
    def do_mark_posted(post_id: str) -> str:
        result = acted(actions_publish.mark_published(cfg, post_id, request.form.get("url") or None))
        return render_template("_result.html", result=result)

    @app.post("/publish/now/<post_id>")
    def do_publish_now(post_id: str) -> str:
        # Milestone 5 (publish in the UI): ship ONE reviewed post immediately via the same poster path
        # the pipeline uses (same confirm checkbox as the Run actions). Ignores the post's future schedule (the operator clicked ship).
        return render_template(
            "_publish_outcome.html",
            result=acted(actions_publish.publish_now(cfg, post_id, confirmed=bool(request.form.get("confirm")))),
        )

    @app.get("/reconcile-strip")
    def reconcile_strip_partial() -> str:
        led = views.led_for_request(cfg)
        acct = account_arg()
        return render_template(
            "_reconcile_strip.html",
            inflight_watch=views_schedule.inflight_watch(led, cfg, account=acct),
            nav_account=acct,
            tab=request.args.get("tab", ""),
        )

    # ── A2: the Personas page — personas become editable/addable/connectable in the browser ───────────
    register_personas_routes(app, cfg)

    register_golive_routes(app, cfg)

    # U11: the Hashtags observatory (corpora/store/budget/rotation + the global ban lane). Registered AFTER
    # personas so the corpora rows' "edit →" link (url_for('personas_view')) resolves.
    register_hashtags_routes(app, cfg)

    # Both handlers render the STANDALONE error.html: it must not touch ledger or accounts context, since loading that
    # may be what failed. htmx 2.x drops a non-2xx answer, so a panel swap must get a 200 for the operator to see it.
    @app.errorhandler(ControlFileError)
    def _control_file_error(e: ControlFileError) -> tuple[str, int]:
        # One malformed accounts.json, ledger file or setting, read by any tab. A setting is read again here, so that a
        # reload finds it mended.
        cfg.read_env_file()
        acted(ActionResult(ok=False, error=str(e)))
        return render_template(
            "error.html",
            title="Control file unreadable",
            message=str(e),
            hint="A file under 00_control/, or a setting in .env, could not be read, so the cockpit can't load. Fix it and "
            "reload this page — nothing was changed.",
        ), 200

    @app.errorhandler(InternalServerError)
    def _request_failed(e: InternalServerError) -> tuple[str, int]:
        # The boundary an unexpected failure in a request stops at.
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

    return app
