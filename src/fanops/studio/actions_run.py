"""What the Studio does with a video, without Flask: take in uploads and links, Make clips (one named batch, cut and
captioned in the same request), try a failed video again, and let a held clip go. Each opens one Ledger.transaction."""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import Sequence
from pathlib import Path

from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

from fanops.audit import write_audit
from fanops.caption import release_clip
from fanops.config import Config
from fanops.errors import (
    CONTROL_FILE_ERRORS,
    LEDGER_ERRORS,
    RENDER_ERRORS,
    DownloadError,
    ToolchainMissingError,
)
from fanops.ledger import Ledger
from fanops.llm_errors import LlmError
from fanops.media_probe import MEDIA_EXT
from fanops.models import MomentState
from fanops.studio.actions_common import ActionResult, _now
from fanops.timeutil import iso_z

_VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}  # the has_video_stream subset of MEDIA_EXT
if not (_VIDEO_EXT <= MEDIA_EXT):
    raise ValueError(
        "_VIDEO_EXT drifted out of media_probe.MEDIA_EXT"
    )  # import-time drift guard (not assert — survives -O)


def catalogue_inbox(cfg: Config) -> ActionResult:
    """Take in what lies in the inbox. A new video waits for Make clips."""
    from fanops.ingest import _archive_staged, ingest_staged, stage_inbox_candidates

    n = added = 0
    counts = None
    try:
        staged = stage_inbox_candidates(cfg)
        with Ledger.transaction(cfg) as led:
            led, counts = ingest_staged(led, cfg, staged)
            added = counts.added
            n = len(led.sources)
        _archive_staged(cfg, staged)
    except (*LEDGER_ERRORS, *RENDER_ERRORS) as exc:
        from fanops.log import get_logger

        get_logger(cfg)("run", "-", "catalogue_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"ingest failed: {str(exc)[:160]}")
    detail = {"sources": n, "added": added}
    for left in ("refused", "copying", "skipped"):  # what did not come in, so that "Done" does not hide it
        if n_left := getattr(counts, left):
            detail[left] = n_left
    if counts is not None and counts.retired_dedup:
        detail["retired_dedup"] = counts.retired_dedup
    return ActionResult(ok=True, detail=detail)


def bind_queue(cfg: Config, *, source_ids, batch_name: str = "", target_accounts=()) -> ActionResult:
    """Stamp unbound pending sources onto a new Batch (one transaction). Repeatable → multiple queue lines."""
    from fanops.accounts import Accounts
    from fanops.batches import create_batch
    from fanops.models import SourceState
    from fanops.models import batch_id as _batch_id

    name = (batch_name or "").strip()
    ids = [s for s in (source_ids or []) if s]
    if not ids:
        return ActionResult(ok=False, error="select at least one pending source")
    try:
        with Ledger.transaction(cfg) as led:
            now_iso = iso_z(_now(None))
            if not name:
                name = f"queue-{now_iso}"
            stamp = [
                sid for sid in ids if (s := led.sources.get(sid)) and s.state is SourceState.pending and not s.batch_id
            ]
            if not stamp:
                return ActionResult(ok=False, error="no unbound pending sources in selection")
            bid = _batch_id(name, now_iso)
            for sid in stamp:
                led.sources[sid] = led.sources[sid].model_copy(update={"batch_id": bid})
            active = {a.handle for a in Accounts.load(cfg).active()}
            batch = create_batch(
                led,
                name=name,
                target_accounts=list(target_accounts),
                now_iso=now_iso,
                active_handles=active,
            )
    except (*LEDGER_ERRORS, ValueError) as exc:
        from fanops.log import get_logger

        get_logger(cfg)("run", "-", "bind_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"bind failed: {str(exc)[:160]}")
    detail = {
        "batch": batch.name,
        "batch_id": batch.id,
        "sources": len(stamp),
        "target_accounts": batch.target_accounts,
    }
    if batch.error_reason:
        detail["warnings"] = [batch.error_reason]
    return ActionResult(ok=True, detail=detail)


def release_reopens(cfg: Config, *, source_ids: Sequence[str], confirmed: bool = True) -> ActionResult:
    """T2.3 — release the machine-origin moment re-opens that request_moments' admission guard parked.
    ONE transaction: pop each source's `meta["pending_reopen"]` and replay the request it was holding,
    carrying the PARKED origin (relabelling it `operator` would destroy the provenance the park exists
    to record) plus `operator_release=True` — the key that stops the replay from re-entering the same
    guard and re-parking itself. Idempotent: a source with nothing parked is skipped, so a second call
    releases 0."""
    from fanops.accounts import Accounts
    from fanops.moments import request_moments

    if cfg.is_live and not confirmed:
        return ActionResult(
            ok=False,
            error=f"LIVE backend ({cfg.effective_publish_mode()}): releasing "
            "starts clip production — tick the confirm box, then run again.",
        )
    released = 0
    try:
        with Ledger.transaction(cfg) as led:
            accts = Accounts.load(cfg)
            for sid in source_ids:
                src = led.sources.get(sid)
                if src is None:
                    continue
                parked = src.meta.pop("pending_reopen", None)
                if not parked:
                    continue
                led = request_moments(
                    led,
                    cfg,
                    sid,
                    accounts=accts,
                    guidance=parked.get("guidance") or "",
                    origin=parked.get("origin") or "amplify",
                    operator_release=True,
                )
                released += 1
    except (*LEDGER_ERRORS, *RENDER_ERRORS) as exc:
        from fanops.log import get_logger

        get_logger(cfg)("run", "-", "release_reopens_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"release failed: {str(exc)[:160]}")
    if not released:
        return ActionResult(ok=True, detail={"released": 0})
    prep = run_prepare(cfg, confirmed=confirmed, release_held=False)
    return ActionResult(ok=prep.ok, detail={**(prep.detail or {}), "released": released}, error=prep.error)


def run_pull(cfg: Config, url: str) -> ActionResult:
    """Drive `fanops pull <url>`: yt-dlp the URL (network, NO lock) then ingest under a transaction.
    Rejects a non-http(s) URL up front (mirrors the CLI's _http_url validator)."""
    from fanops.ingest import _archive_staged, _pull_stage, download_url, ingest_staged, stage_inbox_candidates

    if not (url or "").strip().startswith(("http://", "https://")):
        return ActionResult(ok=False, error=f"url must be http(s):// — got {url!r}")
    n = added = 0
    try:
        produced = download_url(cfg, url.strip())
        staged = stage_inbox_candidates(cfg, origin="url", inbox=_pull_stage(cfg), origin_paths=produced)
        with Ledger.transaction(cfg) as led:
            # per-file origin (audit c0-f1 / ING-6): the pull catalogues ONLY its isolated .pull stage, so a
            # manual drop sitting in the inbox is never re-scanned or mislabeled — same as the CLI's cmd_pull.
            led, counts = ingest_staged(led, cfg, staged)
            n = len(led.sources)
            added = counts.added
        _archive_staged(cfg, staged)
    except (*LEDGER_ERRORS, *RENDER_ERRORS, DownloadError) as exc:
        from fanops.log import get_logger

        get_logger(cfg)("run", "-", "pull_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"pull failed: {str(exc)[:160]}")
    return ActionResult(ok=True, detail={"sources": n, "added": added})


def _resolve_upload_dest(inbox: Path, raw: str) -> tuple[str, Path, Path] | tuple[None, str]:
    """Path-safety triad for one upload: secure_filename + traversal reject + inbox-bound resolve. Returns
    (name, dest, tmp) on success or (None, skip_reason) on rejection."""
    name = secure_filename(raw)  # strips path, .., unsafe chars; "" if hostile
    if (
        not name or "/" in raw or "\\" in raw or ".." in raw
    ):  # reject traversal on the RAW name (mirror approve_candidate)
        return None, "unsafe name"
    if Path(name).suffix.lower() not in _VIDEO_EXT:
        return None, "unsupported type"
    suffix = Path(name).suffix
    name = Path(name).stem[: 255 - len(suffix) - len(".uploadpart")] + suffix  # keep name + temp-suffix ≤ NAME_MAX
    dest = (inbox / name).resolve()
    if not dest.is_relative_to(inbox):  # belt-and-braces: final path MUST stay in the inbox
        return None, "escapes inbox"
    if dest.exists():  # ING-4: a truncated/sanitized collision must NOT os.replace over a DIFFERENT video
        stem = Path(name).stem[: 255 - len(suffix) - len(".uploadpart") - 9]  # leave room for a -xxxxxxxx discriminator
        name = f"{stem}-{uuid.uuid4().hex[:8]}{suffix}"
        dest = (inbox / name).resolve()  # sha identity is downstream; the inbox name is pure staging
    tmp = (
        inbox / f"{name}.uploadpart"
    )  # same-dir temp → os.replace is atomic; suffix ∉ MEDIA_EXT so a leaked temp is never ingested
    return name, dest, tmp


def save_uploads(
    cfg: Config,
    files: Sequence[FileStorage],
    *,
    probe: bool = True,
) -> ActionResult:
    """Stream operator-uploaded raw video into cfg.inbox, where the intake finds it — the browser
    replacement for a Finder drag. Each file is validated (video ext, traversal-safe name), streamed to
    a `.uploadpart` temp in the inbox, then os.replace'd into place (so a half-upload never appears to
    ingest). Untrusted input crossing a boundary: the raw-name traversal triad + secure_filename + an
    inbox-bound resolve are the path-safety gates; Flask's MAX_CONTENT_LENGTH (set in create_app) refuses
    an oversize body BEFORE this runs. Never 500s — every fallible step yields a skip reason. ok is True
    iff at least one file landed (all-rejected is a failure, not a green no-op)."""
    files = [f for f in (files or []) if getattr(f, "filename", "")]  # drop empty (no-file-chosen) parts
    if not files:
        return ActionResult(ok=False, error="no files selected — choose a video to upload")
    saved, skipped = [], []
    cfg.inbox.mkdir(parents=True, exist_ok=True)
    inbox = cfg.inbox.resolve()  # the bound everything below is kept within
    for f in files:
        raw = f.filename or ""
        resolved = _resolve_upload_dest(inbox, raw)
        if resolved[0] is None:
            skipped.append((raw, resolved[1]))
            continue
        name, dest, tmp = resolved
        try:
            f.save(str(tmp))  # FileStorage.save streams in chunks (no full-buffer)
            if probe:
                from fanops.media_probe import has_video_stream  # local import so a test's mocker.patch is seen

                try:
                    has_video = has_video_stream(cfg.host, tmp)
                    if has_video is None:
                        skipped.append((raw, "probe unavailable — retry"))
                        continue
                    if not has_video:
                        tmp.unlink(missing_ok=True)
                        skipped.append((raw, "no video stream"))
                        continue
                except ToolchainMissingError:
                    tmp.unlink(
                        missing_ok=True
                    )  # ING-9: an unverifiable upload would later ABORT the whole native ingest pass
                    skipped.append((raw, "cannot verify video — install ffmpeg"))
                    continue  # reject, don't keep-then-abort
            os.replace(tmp, dest)  # atomic swap-in; a crash mid-stream leaves only the .uploadpart temp
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp.unlink()  # best-effort cleanup of the partial temp
            skipped.append((raw, exc.strerror or "write failed"))
            continue  # strerror omits the fs path (no path disclosure in the reason)
        saved.append(name)
    if not saved:  # every file was rejected → a real failure, not a green "0 saved"
        return ActionResult(
            ok=False,
            error=f"nothing saved — {len(skipped)} file(s) rejected (wrong type, unsafe name, or unreadable)",
            detail={"saved": saved, "skipped": skipped},
        )
    return ActionResult(ok=True, detail={"saved": saved, "skipped": skipped})


def save_uploads_and_ingest(cfg: Config, files: Sequence[FileStorage]) -> ActionResult:
    """Save the uploads and take them in. When the second half fails nothing is lost: they lie in the inbox, and the
    next pass takes them in."""
    up = save_uploads(cfg, files)
    if not up.ok:
        return up
    ing = catalogue_inbox(cfg)
    detail = {**(up.detail or {}), **(ing.detail or {})}
    if ing.ok:
        return ActionResult(ok=True, detail=detail)
    n = len(detail.get("saved", []))
    return ActionResult(
        ok=False,
        detail=detail,
        error=f"uploaded {n} file(s); the next pass takes them in, this one could not: {ing.error}",
    )


def _not_done(summary: dict) -> str:
    """What a pass left undone, for the operator: each step with its reason, then each refused login."""
    return "; ".join(
        [*(f"{step}: {why}" for step, why in summary["undone"].items()), *summary["auth_refused"].values()]
    )


def run_prepare(
    cfg: Config,
    *,
    confirmed: bool = True,
    source_ids=(),
    batch_name: str = "",
    target_accounts=(),
    release_held: bool = True,
) -> ActionResult:
    """The Make-clips click: answer every pending question with the model, then advance, looped until no question
    remains, so finished clips land in Review. It also sends what is due, so it asks to be confirmed while publishing
    is on. Mirrors cmd_run's loop.

    It carries queued footage the WHOLE way: every held source with a batch (`pending`) is released to `catalogued`
    first, then respond+advance cuts it.
    `detail["released"]` reports how many it took. Passing `source_ids` binds those unbound pending
    sources first (default line name `queue-{iso}`) so intake is one POST: tick accounts, Make clips.
    `release_held=False` leaves the queued videos alone (`release_reopens` lets out only what it names).
    `ok` is False whenever the summary reports source errors>0 — a source in error is not a green prepare — or something
    the pass could not do (`_not_done`)."""
    from fanops.accounts import Accounts
    from fanops.pipeline import advance
    from fanops.responder import get_responder

    if cfg.is_live and not confirmed:
        # UI-LIE-FIX: per-channel truth, not the legacy global.
        return ActionResult(
            ok=False,
            error=f"LIVE backend ({cfg.effective_publish_mode()}): a prepare "
            "pass PUBLISHES due posts to real accounts — tick the confirm box, then run again.",
        )
    try:
        problems = Accounts.load(cfg).validate()  # malformed/empty-id accounts -> clean error, not 500
    except CONTROL_FILE_ERRORS as exc:
        from fanops.log import get_logger

        get_logger(cfg)("run", "-", "prepare_accounts_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"accounts.json: {str(exc)[:160]}")
    if problems:
        return ActionResult(ok=False, error="accounts.json: " + "; ".join(problems))
    bind_detail: dict = {}
    ids = [s for s in (source_ids or []) if s]
    if ids:
        bound = bind_queue(cfg, source_ids=ids, batch_name=batch_name, target_accounts=target_accounts)
        if not bound.ok:
            return bound
        bind_detail = bound.detail or {}
    responder = get_responder(cfg)
    summary = None
    done = False
    released = 0
    try:
        from fanops.errors import RunBusyError
        from fanops.models import SourceState
        from fanops.pipeline_run import run_lease

        with run_lease(cfg):
            # MAKE-CLIPS CONTRACT: new footage is born at SourceState.pending and advance()
            # enters at `catalogued`, so held sources are INVISIBLE to the loop below — prepare used to run
            # to a clean green summary while every queued source sat untouched (operator clicks Make clips,
            # nothing moves, nothing says why). Prepare IS that click and has already cleared the SAME
            # live-publish confirm, so it releases every BOUND held source first.
            # Unbound (no batch_id) stays held on purpose: no batch means no target accounts, so there is
            # nothing to cut it for. Released INSIDE the lease so the release and the advance that consumes
            # it are one owned window — no daemon tick can interleave between them.
            if release_held:
                with Ledger.transaction(cfg) as led:
                    for sid, s in list(led.sources.items()):
                        if s.state is SourceState.pending and s.batch_id:
                            led.set_source_state(sid, SourceState.catalogued)
                            released += 1
            refused: set[str] = set()
            for _ in range(10):  # respond -> advance until stable (no gate left)
                try:
                    responder.answer_pending(cfg)  # the LLM responder answers the gates
                    summary = advance(cfg, refused)
                except (*LEDGER_ERRORS, LlmError) as exc:
                    from fanops.log import get_logger

                    get_logger(cfg)("run", "-", "prepare_failed", err=str(exc)[:160])
                    return ActionResult(ok=False, error=f"prepare failed: {str(exc)[:160]}")
                if "make" in summary["undone"]:  # another round would fail the same way
                    return ActionResult(ok=False, detail=summary, error=f"prepare failed: {_not_done(summary)}")
                if not any(summary["awaiting"].values()):
                    done = True
                    break
    except RunBusyError:
        return ActionResult(ok=False, error="pipeline busy — a run is driving")
    # The LLM responder is SUPPOSED to drain the gates; hitting the 10-pass cap with gates still pending
    # means it isn't converging (malformed answers / gates regenerating) — surface that ALWAYS (gates are
    # answered only by the LLM, so there is no "manual mode" where remaining gates are expected) instead of
    # a green "prepared" the operator would wrongly trust (ecc audit: code+python MEDIUM).
    # `released` rides in the detail on BOTH exits: it is the only proof the click moved held footage, and
    # its absence is exactly what made the old silent no-op look like success.
    extra = {k: v for k, v in bind_detail.items() if k != "sources"}
    if bind_detail:
        extra["bound"] = bind_detail.get("sources")
    detail = {**(summary or {}), "released": released, **extra}
    if not done:
        return ActionResult(
            ok=False,
            detail=detail,
            error="auto-prepare did not finish — gates still pending after 10 passes "
            "(is the LLM CLI working?); press Make clips again",
        )
    if int(detail.get("errors") or 0) > 0:
        return ActionResult(ok=False, detail=detail, error="prepare completed with source errors")
    if error := _not_done(detail):
        return ActionResult(ok=False, detail=detail, error=error)
    return ActionResult(ok=True, detail=detail)


def resume_source_studio(cfg: Config, source_id: str, *, from_stage: str = "auto", force: bool = False) -> ActionResult:
    """The Resume and Reset buttons of a video, through the pipeline's own `resume_source`: Resume goes on where the video
    stopped, Reset (`from_stage="catalogued"`, `force`) starts it over."""
    from fanops.pipeline import resume_source

    with Ledger.transaction(cfg) as led:
        if source_id not in led.sources:
            return ActionResult(ok=False, error=f"no such source: {source_id}")
        if not resume_source(led, source_id, from_stage=from_stage, force=force, cfg=cfg):
            return ActionResult(
                ok=False, error=f"source {source_id} is not recoverable (state={led.sources[source_id].state.value})"
            )
    write_audit(cfg, "resume_source", [source_id], reason="studio_resume", from_stage=from_stage, force=force)
    return ActionResult(ok=True, detail={"source_id": source_id})


def cut_again_studio(cfg: Config, source_id: str) -> ActionResult:
    """The clips of this video that were given up (`pipeline._stage_render`) are due again, with three new tries."""
    with Ledger.transaction(cfg) as led:
        given_up = [m for m in led.moments_in_state(MomentState.error) if m.parent_id == source_id]
        for m in given_up:
            led.moments[m.id] = m.model_copy(update={"render_attempts": 0})
            led.set_moment_state(m.id, MomentState.decided, error_reason=None)
    if not given_up:
        return ActionResult(ok=False, error="no clip of this video was given up")
    write_audit(cfg, "cut_again", [m.id for m in given_up], reason="studio_cut_again")
    return ActionResult(ok=True, detail={"source_id": source_id, "clips": len(given_up)})


def release_held_clip(cfg: Config, clip_id: str) -> ActionResult:
    """Let a held clip go, like `fanops unhold`."""
    with Ledger.transaction(cfg) as led:
        error = release_clip(led, clip_id)
    return ActionResult(ok=error is None, error=error, detail={"clip_id": clip_id})
