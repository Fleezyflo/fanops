"""The Make page (uploads, a link, Make clips) and the Library. An upload over the size limit re-renders the Make page
with status 200, because htmx 2.x drops the body of any other answer."""

from __future__ import annotations

from flask import abort, render_template, request
from werkzeug.exceptions import RequestEntityTooLarge

from fanops.config import Config
from fanops.studio import actions_run, views_home, views_library, views_run
from fanops.studio.actions_common import ActionResult
from fanops.studio.app_request import Routes, acted, offset_arg


def _run_handoff(cfg: Config, result: ActionResult | None = None) -> views_home.Handoff:
    h = views_home.review_handoff(cfg)
    if result and result.ok and (bid := result.detail.get("batch_id")):
        h["batch"] = bid
    return h


def run_panel(cfg: Config) -> str:
    # The pipeline DRIVER: ingest/pull/advance from the browser so the operator never needs the
    # terminal. Read-only status; the actions below go through the same lock-safe paths as the CLI.
    return render_template(
        "run.html", status=views_run.pipeline_status(cfg), review_handoff=_run_handoff(cfg), tab="run"
    )


def run_status(cfg: Config) -> str:
    """The counts at the top of the Make page, asked for every five seconds."""
    return render_template("_run_status.html", status=views_run.run_status(cfg))


def _run_panel(cfg: Config, result: ActionResult) -> str:
    # Re-render the panel partial with FRESH status after an action (htmx swaps #run-panel), so the
    # counts update in place — drop files, click ingest, watch sources tick up, no page reload.
    return render_template(
        "_run_panel.html",
        status=views_run.pipeline_status(cfg),
        result=acted(result),
        review_handoff=_run_handoff(cfg, result),
        tab="run",
    )


def do_run_pull(cfg: Config) -> str:
    return _run_panel(cfg, actions_run.run_pull(cfg, request.form.get("url", "")))


def do_run_upload(cfg: Config) -> str:
    request.max_content_length = cfg.settings.FANOPS_UPLOAD_MAX_MB * 2**20
    return _run_panel(cfg, actions_run.save_uploads_and_ingest(cfg, request.files.getlist("files")))


def do_run_prepare(cfg: Config) -> str:
    # Auto-prepare: answer the gates (via the responder) + advance until stable, so the operator
    # never hand-writes a caption. Same live-publish confirm checkbox as advance.
    return _run_panel(
        cfg,
        actions_run.run_prepare(
            cfg,
            confirmed=bool(request.form.get("confirm")),
            source_ids=request.form.getlist("source_ids"),
            batch_name=request.form.get("batch_name", ""),
            target_accounts=request.form.getlist("target_accounts"),
        ),
    )


def do_release_reopens(cfg: Config) -> str:
    return _run_panel(
        cfg,
        actions_run.release_reopens(
            cfg, source_ids=request.form.getlist("source_ids"), confirmed=bool(request.form.get("confirm"))
        ),
    )


def library(cfg: Config) -> str:
    return render_template("library.html", catalog=views_library.library_catalog(cfg), tab="library")


def library_source(cfg: Config, source_id: str) -> str:
    detail = views_library.source_pipeline_map(cfg, source_id, offset=offset_arg())
    if detail is None:
        abort(404)
    return render_template("library_source.html", detail=detail, tab="library")


def library_source_live(cfg: Config, source_id: str) -> str:
    detail = views_library.source_pipeline_map(cfg, source_id, offset=offset_arg())
    if detail is None:
        abort(404)
    return render_template("_library_source_live.html", detail=detail, tab="library")


def _library_panel(cfg: Config, result: ActionResult) -> str:
    return render_template(
        "_library_panel.html", catalog=views_library.library_catalog(cfg), result=acted(result), tab="library"
    )


def do_library_resume(cfg: Config) -> str:
    res = actions_run.resume_source_studio(
        cfg,
        request.form.get("source_id", ""),
        from_stage=request.form.get("from_stage") or "auto",
        force=bool(request.form.get("force")),
    )
    return _library_panel(cfg, res)


def do_library_cut_again(cfg: Config) -> str:
    return _library_panel(cfg, actions_run.cut_again_studio(cfg, request.form.get("source_id", "")))


def too_large(cfg: Config, _e: RequestEntityTooLarge) -> str:
    # Of `do_run_upload`: Werkzeug stopped reading the body. The panel says so with a 200, because htmx shows no other.
    cap = cfg.settings.FANOPS_UPLOAD_MAX_MB
    error = f"file too large — the upload cap is {cap} MB. Copy the file into 01_inbox in Finder instead."
    return _run_panel(cfg, ActionResult(ok=False, error=error))


ROUTES: Routes = (
    ("GET", "/run", run_panel),
    ("GET", "/run/status", run_status),
    ("POST", "/run/pull", do_run_pull),
    ("POST", "/run/upload", do_run_upload),
    ("POST", "/run/prepare", do_run_prepare),
    ("POST", "/run/release-reopens", do_release_reopens),
    ("GET", "/library", library),
    ("GET", "/library/<source_id>", library_source),
    ("GET", "/library/<source_id>/live", library_source_live),
    ("POST", "/library/resume", do_library_resume),
    ("POST", "/library/cut-again", do_library_cut_again),
)
