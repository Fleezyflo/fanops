# src/fanops/ingest.py
"""Ingest Moh's OWN videos: drop (01_inbox), url (yt-dlp), local scan. Identity is the
CONTENT sha256 (FIX F35). Probe width/height/duration at ingest for safe reframe (FIX F68).
Exclude PII/legal/financial by name — necessary but NOT sufficient (FIX F46): a private file
misnamed slips through; a human still reviews held/odd clips before posting.
A file that is still being written waits, a file that is taken goes to `01_inbox/.ingested`, and one that is refused to
`01_inbox/refused`. None is deleted."""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from fanops.config import Config
from fanops.errors import DownloadError, ToolchainMissingError
from fanops.host import Host
from fanops.ids import make_id
from fanops.ingest_shard import SHARD_MIN_S, shard_file, shard_points, stem_is_shard_part
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.media_probe import MEDIA_EXT, has_video_stream, is_excluded, probe_dimensions, sha256_of
from fanops.models import Source, SourceState
from fanops.timeutil import iso_z

_STILL_EXT = {".jpg", ".jpeg", ".png", ".heic"}  # native ingest staging only — stills skipped before catalogue

_ARCHIVE_NAME = (
    ".ingested"  # per-inbox archive subdir: a DISPOSED drop moves here so steady-state inbox is empty (ING-1)
)
_REFUSED = "refused"  # what is no video for the pipeline, in the inbox itself so that it is seen; run.log says why
_PARTIAL_EXT = {".uploadpart", ".part"}  # stream temps (Studio upload / yt-dlp / a video being split)
_PARTIAL_KEEP_S = 86400.0
_FINDER_COPIES = 443779200  # 24 Jan 1984: the creation date Finder gives what it has not finished copying
_PULL_STAGE = ".pull"  # per-pull download staging (peer of .ingested under the inbox): isolates a pull's yt-dlp
# output from any manual drop, so that ONLY the pull is catalogued (ING-6/12)


@dataclass
class IngestCounts:
    """This-pass tally (ING-2/ING-5): the delta the operator actually sees, never the cumulative library size."""

    added: int = 0  # newly catalogued THIS pass (the delta)
    deduped: int = 0  # archived because already known (a re-drop)
    refused: int = 0  # a private paper by its name, a picture, or no video in it: moved to 01_inbox/refused
    copying: int = 0  # still being written: left in the inbox
    skipped: int = 0  # copy-failed / unverifiable: left in the inbox
    retired_dedup: list[str] = field(
        default_factory=list
    )  # source ids whose sha256 matched a RETIRED row (re-upload dead-end)


@dataclass
class StagedCandidate:
    """Lock-free ingest staging: hash + copy + probe done; mint under the flock is cheap."""

    inbox_path: Path
    digest: str
    sid: str
    dest: Path
    width: int
    height: int
    duration: float | None
    degraded_reason: str | None
    origin: str
    bytes: int
    dedup_only: bool = False  # True when bytes already known — archive inbox, no new Source row


@dataclass
class StagedInbox:
    """Output of stage_inbox_candidates: candidates to mint + inbox files to archive after commit."""

    inbox: Path
    candidates: list[StagedCandidate]
    archive_paths: list[Path]  # taken, or known already — archived ONLY after txn commit
    counts: IngestCounts


def _archive_dir(inbox: Path) -> Path:
    return inbox / _ARCHIVE_NAME


def pull_stage(cfg: Config) -> Path:
    d = cfg.inbox / _PULL_STAGE
    d.mkdir(parents=True, exist_ok=True)
    return d


def _archive_inbox_file(into: Path, f: Path, cfg: Config) -> None:
    """Move an inbox file that is dealt with into `into`, out of the scan domain, so the next pass re-hashes nothing
    already handled (ING-1 root). Same-fs os.replace -> atomic; a name collision (a re-drop of an old name) is
    disambiguated by an mtime-ns suffix so a second drop never clobbers the first copy. Fail-open: a file that can't move
    (perms) stays in place + a breadcrumb — worst case is a re-hash next pass, never a lost original."""
    into.mkdir(parents=True, exist_ok=True)
    dest = into / f.name
    if dest.exists():
        dest = into / f"{f.stem}.{int(f.stat().st_mtime_ns)}{f.suffix}"  # never clobber an earlier original
    try:
        os.replace(f, dest)
    except OSError as e:
        get_logger(cfg)("ingest", f.name, "archive_failed", why=str(e)[:120])  # left in inbox; re-tried next pass


def _still_written(host: Host, box: Path, f: Path) -> bool:
    """Is somebody still writing this file? Finder marks what was dropped, the file or its folder, until the copy is
    complete, and its copies show in no list of open files. Every other program has the file open for writing."""
    dropped = [f, *(folder for folder in f.parents if box in folder.parents)]
    if any(getattr(p.stat(), "st_birthtime", None) == _FINDER_COPIES for p in dropped):
        return True
    try:
        listed = host.run(["lsof", "-F", "a", "--", f], timeout=60)
    except subprocess.TimeoutExpired:  # nobody can say while a network drive does not answer, so the file waits
        return True
    return not {"aw", "au"}.isdisjoint(listed.stdout.split())


def _sweep_partials(inbox: Path, cfg: Config) -> None:
    """Delete the *.uploadpart / *.part temps that a crashed upload or a killed yt-dlp left (ING-10). They are not in
    MEDIA_EXT, so they are never ingested, but they accumulate. A younger one may still be on its way. A temp that won't
    unlink (perms/race) is a labeled breadcrumb, never a swallowed error or a pass abort."""
    for f in inbox.glob("*"):
        if not f.is_file() or f.is_symlink() or f.suffix.lower() not in _PARTIAL_EXT:
            continue
        if cfg.host.now().timestamp() - f.stat().st_mtime > _PARTIAL_KEEP_S:
            try:
                f.unlink()
            except OSError as e:
                get_logger(cfg)("ingest", f.name, "sweep_failed", why=str(e)[:120])


def _reprobe_degraded(led: Ledger, cfg: Config) -> None:
    """Re-probe sources catalogued with degraded_reason='probe_failed' (a transient ffprobe timeout / stuck
    mount at first ingest left them 0×0). sha-dedup never revisits a known source, so without this they stay
    frozen forever (ING-7). Cheap + bounded: only the degraded rows, only if their file still exists; a probe
    that now succeeds fills real dimensions + clears the flag, a still-failing probe leaves it for a later pass."""
    for sid, s in list(led.sources.items()):
        if s.degraded_reason != "probe_failed":
            continue
        p = Path(s.source_path)
        if not p.exists():
            continue
        w, h, dur = probe_dimensions(cfg.host, p)
        if w and h:  # the probe recovered
            led.sources[sid] = s.model_copy(
                update={"width": w, "height": h, "duration": dur or None, "degraded_reason": None}
            )
            get_logger(cfg)("ingest", sid, "reprobe_ok", width=w, height=h)


# yt-dlp is a full network download (NO lock held — see download_url) but `fanops pull` still must
# not hang forever on a dead CDN.
_YTDLP_TIMEOUT = 600.0


def _copy_in(cfg: Config, f: Path, dest: Path) -> bool:
    """Atomic copy of an inbox file to a source's working-copy path (same-dir tmp + os.replace). False, logged,
    on failure: the file stays in the inbox and the next scan tries again."""
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        shutil.copy2(f, tmp)
        os.replace(tmp, dest)
    except OSError as e:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError as ue:
                get_logger(cfg)("ingest", f.name, "tmp_cleanup_failed", why=str(ue)[:120])
        get_logger(cfg)("ingest", f.name, "copy_failed", why=str(e)[:120])
        return False
    return True


def _stage_candidate(cfg: Config, f: Path, *, origin: str) -> StagedCandidate | None:
    """Lock-free half of catalogue: sha256 + atomic copy to sources/ + ffprobe. Returns None on copy failure."""
    digest = sha256_of(f)
    sid = make_id("src", digest)
    dest = cfg.sources / f"{sid}{f.suffix.lower()}"
    if not dest.exists() and not _copy_in(cfg, f, dest):
        return None
    w, h, dur = probe_dimensions(cfg.host, dest)
    degraded = "probe_failed" if (w == 0 or h == 0) else None
    return StagedCandidate(
        inbox_path=f,
        digest=digest,
        sid=sid,
        dest=dest,
        width=w,
        height=h,
        duration=dur or None,
        degraded_reason=degraded,
        origin=origin,
        bytes=f.stat().st_size,
    )


def _mint_candidate(
    led: Ledger, cfg: Config, c: StagedCandidate, *, now_iso: str, counts: IngestCounts | None = None
) -> bool:
    """In-lock half of catalogue: dedup check + Source row mint. Returns True if disposed (archive-safe)."""
    if c.dedup_only or led.already_seen(sha256=c.digest):
        prior = next((s for s in led.sources.values() if s.sha256 == c.digest), None)
        if prior is not None and prior.state is SourceState.retired:
            get_logger(cfg)("ingest", prior.id, "retired_dedup")
            if counts is not None and prior.id not in counts.retired_dedup:
                counts.retired_dedup.append(prior.id)
        if prior is not None and prior.source_origin != c.origin:
            get_logger(cfg)("ingest", prior.id, "origin_path_conflict", want=c.origin, have=prior.source_origin)
        return True
    led.add_source(
        Source(
            id=c.sid,
            state=SourceState.pending,  # until Make clips (`studio.actions_run.run_prepare`)
            source_path=str(c.dest),
            source_origin=c.origin,
            sha256=c.digest,
            width=c.width,
            height=c.height,
            duration=c.duration,
            created_at=now_iso,
            degraded_reason=c.degraded_reason,
            meta={"bytes": c.bytes},
        )
    )
    return True


def archive_staged(cfg: Config, staged: StagedInbox) -> None:
    """ING-1 + M05: move disposed inbox files to .ingested/ ONLY after a successful txn commit."""
    for f in staged.archive_paths:
        _archive_inbox_file(_archive_dir(staged.inbox), f, cfg)


def _waiting_files(box: Path, refused: Path) -> list[Path]:
    """The media files in the box that nobody has dealt with yet. `.pull` holds what a link downloads; it is a box of its
    own, scanned by its own pass."""
    done = {p.resolve() for p in (_archive_dir(box), box / _PULL_STAGE, refused)}
    return [
        f
        for f in sorted(box.rglob("*"))
        if not f.is_symlink()
        and f.is_file()
        and f.name != ".gitkeep"
        and f.suffix.lower() in MEDIA_EXT
        and done.isdisjoint(f.resolve().parents)
    ]


def _is_ours(cfg: Config, staged: StagedInbox, f: Path, refused: Path) -> bool:
    """Whether this file is a video to take. One that is still being written, or that nobody could look into, waits for the
    next pass; what is no video for the pipeline goes to `01_inbox/refused`."""
    log = get_logger(cfg)
    if _still_written(cfg.host, staged.inbox, f):
        staged.counts.copying += 1
        log("ingest", f.name, "copying", bytes=f.stat().st_size)
        return False
    if is_excluded(f.name):
        why = "the name of a private paper"
    elif f.suffix.lower() in _STILL_EXT:
        why = "a picture"
    else:
        has_video = has_video_stream(cfg.host, f)
        if has_video is None:
            staged.counts.skipped += 1
            log("ingest", f.name, "skipped", why="probe_unavailable")
            return False
        why = None if has_video else "no video in it"
    if why is None:
        return True
    staged.counts.refused += 1
    log("ingest", f.name, "refused", level="warning", reason=why)
    _archive_inbox_file(refused, f, cfg)
    return False


def _stage_parts(cfg: Config, staged: StagedInbox, f: Path, *, duration: float, origin: str) -> bool:
    """Split a long video and stage its parts in its place. False when it could not be split."""
    parts = shard_file(cfg, f, shard_points(cfg.host, f, duration)) or []
    for part in parts:
        candidate = _stage_candidate(cfg, part, origin=origin)
        if candidate is None:
            staged.counts.skipped += 1
            continue
        staged.candidates.append(candidate)
        staged.archive_paths.append(part)
    if parts:
        staged.archive_paths.append(f)
    return bool(parts)


def _stage_known(cfg: Config, staged: StagedInbox, f: Path, digest: str, prior: Source, *, origin: str) -> None:
    """The same bytes as a source we have. When its working copy is gone, this file is the one every render reads: it goes
    back to the path the ledger names. A retired source renders nothing, so its copy stays away."""
    if prior.state is not SourceState.retired and prior.source_path and not Path(prior.source_path).is_file():
        if not _copy_in(cfg, f, Path(prior.source_path)):
            staged.counts.skipped += 1
            return
        get_logger(cfg)("ingest", prior.id, "source_restored", path=prior.source_path)
    sid = make_id("src", digest)
    staged.candidates.append(
        StagedCandidate(
            inbox_path=f,
            digest=digest,
            sid=sid,
            dest=cfg.sources / f"{sid}{f.suffix.lower()}",
            width=0,
            height=0,
            duration=None,
            degraded_reason=None,
            origin=origin,
            bytes=f.stat().st_size,
            dedup_only=True,
        )
    )
    staged.archive_paths.append(f)


def _stage_file(cfg: Config, staged: StagedInbox, f: Path, *, origin: str) -> None:
    _w, _h, duration = probe_dimensions(cfg.host, f)
    long = duration > SHARD_MIN_S and not stem_is_shard_part(f.stem)
    if long and _stage_parts(cfg, staged, f, duration=duration, origin=origin):
        return
    digest = sha256_of(f)
    if (prior := next((s for s in Ledger.load(cfg).sources.values() if s.sha256 == digest), None)) is not None:
        _stage_known(cfg, staged, f, digest, prior, origin=origin)
        return
    candidate = _stage_candidate(cfg, f, origin=origin)
    if candidate is None:
        staged.counts.skipped += 1
        return
    if long and candidate.degraded_reason is None:
        candidate = dataclasses.replace(candidate, degraded_reason="shard_failed")
    staged.candidates.append(candidate)
    staged.archive_paths.append(f)


def stage_inbox_candidates(
    cfg: Config,
    *,
    origin: str = "drop",
    inbox: Path | None = None,
    origin_paths: set[Path] | None = None,
) -> StagedInbox:
    """Hash, copy and probe what waits in the inbox, without the ledger's lock. The pull scanner passes `inbox=.pull` and is
    the only one that catalogues that folder."""
    cfg.sources.mkdir(parents=True, exist_ok=True)
    box, refused = inbox or cfg.inbox, cfg.inbox / _REFUSED
    box.mkdir(parents=True, exist_ok=True)
    _sweep_partials(box, cfg)
    staged = StagedInbox(inbox=box, candidates=[], archive_paths=[], counts=IngestCounts())
    for f in _waiting_files(box, refused):
        if _is_ours(cfg, staged, f, refused):
            named = origin_paths is None or f.resolve() in origin_paths
            _stage_file(cfg, staged, f, origin=origin if named else "drop")
    return staged


def ingest_staged(led: Ledger, cfg: Config, staged: StagedInbox) -> tuple[Ledger, IngestCounts]:
    """In-lock half of ingest: mint pre-staged candidates (hash/copy/probe already done lock-free)."""
    _reprobe_degraded(led, cfg)
    now_iso = iso_z(cfg.host.now())
    counts = staged.counts
    for c in staged.candidates:
        n_before = len(led.sources)
        _mint_candidate(led, cfg, c, now_iso=now_iso, counts=counts)
        if len(led.sources) > n_before:
            counts.added += 1
        else:
            counts.deduped += 1
    return led, counts


def _inbox_media(inbox: Path) -> set[Path]:
    """Resolved paths of the media files currently in `inbox` — the snapshot domain for per-file origin
    correlation (audit c0-f1). Mirrors stage_inbox_candidates' own symlink/MEDIA_EXT filter so a before/after delta
    is apples-to-apples; deliberately skips the has_video_stream probe (a subprocess) — the delta only needs
    to identify which paths are NEW, and a non-video new file is dropped at ingest anyway."""
    if not inbox.exists():
        return set()
    return {
        f.resolve() for f in inbox.rglob("*") if not f.is_symlink() and f.is_file() and f.suffix.lower() in MEDIA_EXT
    }


def download_url(cfg: Config, url: str) -> set[Path]:
    """Network-only half of a URL pull: shell yt-dlp to drop the media into the inbox. Holds NO
    ledger lock — the slow download must run OUTSIDE the ledger transaction (cmd_pull then ingests
    what landed inside a tight transaction), so a download never serializes behind the ledger flock
    (the Phase-B-followup lost-update + no-network-under-lock rule). yt-dlp ABSENT from PATH:
    subprocess.run raises before the process starts (check=False covers only a nonzero RETURNCODE) —
    surface the typed, cli-catchable ToolchainMissingError (-> clean exit 2 + 'install yt-dlp').
    A HUNG download is killed at _YTDLP_TIMEOUT; the TimeoutExpired propagates BY DESIGN to
    cli.main's guard (one clean stderr line + exit 2). yt-dlp's partial *.part file is ignored by
    ingest (not in MEDIA_EXT), so a killed download never catalogues a truncated source.

    RETURNS the resolved media paths THIS download produced (a before/after snapshot of an ISOLATED per-pull
    staging dir — cfg.inbox/.pull, NOT the shared inbox — audit c0-f1 / ING-6 / ING-12): a concurrent manual
    drop in the inbox is never in the stage, so it can never be conflated with this pull. cmd_pull threads the
    produced set into stage_inbox_candidates(origin="url", inbox=stage, origin_paths=...). Snapshot-diff is deliberate
    over parsing yt-dlp stdout — version-independent and robust to the merge/post-process rename.
    rc 0 with an empty stage delta raises DownloadError (not success / empty set)."""
    stage = pull_stage(cfg)
    before = _inbox_media(stage)
    try:
        r = cfg.host.run(
            ["yt-dlp", "-o", str(stage / "%(title).80s.%(ext)s"), "--no-playlist", "--merge-output-format", "mp4", url],
            timeout=_YTDLP_TIMEOUT,
        )
    except (FileNotFoundError, OSError) as e:
        raise ToolchainMissingError(
            f"yt-dlp not found on PATH — install yt-dlp to pull from a URL ({type(e).__name__})"
        ) from e
    if r.returncode != 0:
        # yt-dlp RAN but failed (dead/geoblocked URL, format gone). check=False only covers the
        # binary-absent case above; without this the rc+stderr were discarded and `pull` silently
        # ingested nothing, printing "pulled -> 0 sources" as success (audit silent-failure). Surface
        # the typed DownloadError with the stderr tail -> cli.main: one clean line + exit 2.
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        why = tail[-1][:200] if tail else f"exit {r.returncode}"
        raise DownloadError(f"yt-dlp failed (exit {r.returncode}): {why}")
    produced = _inbox_media(stage) - before  # the media files THIS pull produced, in its isolated stage
    if not produced:
        # rc 0 with an empty stage delta is not success: yt-dlp wrote nothing ingestable.
        # Returning set() lets cmd_pull print "pulled -> 0 sources" as if it succeeded.
        raise DownloadError("yt-dlp exited 0 but wrote no media")
    return produced
