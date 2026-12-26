"""Take in the operator's videos: what lies in `01_inbox`, and what a link downloads. A video is known by the hash of
its bytes, so the same one never comes in twice.

Private papers are refused by their name (`media_probe.is_excluded`). One with a harmless name gets through, and the
operator sees every clip before it is posted.

A file that is still being written waits, a file that is taken goes to `01_inbox/.ingested`, and one that is refused
to `01_inbox/refused`. None is deleted."""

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

_STILL_EXT = {".jpg", ".jpeg", ".png", ".heic"}  # pictures, which are refused

_ARCHIVE_NAME = ".ingested"
_REFUSED = "refused"  # what is no video for the pipeline, in the inbox itself so that it is seen; run.log says why
_PARTIAL_EXT = {".uploadpart", ".part"}  # stream temps (Studio upload / yt-dlp / a video being split)
_PARTIAL_KEEP_S = 86400.0
_FINDER_COPIES = 443779200  # 24 Jan 1984: the creation date Finder gives what it has not finished copying
_PULL_STAGE = ".pull"  # what a link downloads, apart from what the operator drops meanwhile


@dataclass
class IngestCounts:
    """What this pass did with the files, not how large the library is."""

    added: int = 0  # new videos
    deduped: int = 0  # known already, put away
    refused: int = 0  # a private paper by its name, a picture, or no video in it: moved to 01_inbox/refused
    copying: int = 0  # still being written: left in the inbox
    skipped: int = 0  # could not be copied or read: left in the inbox
    # Known, but taken out of use: the ids of those videos.
    retired_dedup: list[str] = field(default_factory=list)


@dataclass
class StagedCandidate:
    """A file that is hashed, copied and measured, and whose row is not written yet."""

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
    dedup_only: bool = False  # its bytes are known: it is only put away


@dataclass
class StagedInbox:
    """What `stage_inbox_candidates` found."""

    inbox: Path
    candidates: list[StagedCandidate]
    archive_paths: list[Path]  # to put away once the rows are saved
    counts: IngestCounts


def _archive_dir(inbox: Path) -> Path:
    return inbox / _ARCHIVE_NAME


def pull_stage(cfg: Config) -> Path:
    d = cfg.inbox / _PULL_STAGE
    d.mkdir(parents=True, exist_ok=True)
    return d


def _archive_inbox_file(into: Path, f: Path, cfg: Config) -> None:
    """Put a file that is dealt with into `into`, so that no later pass looks at it again. A name that is taken there
    gets the file's time. One that cannot be moved stays where it is, and the next pass tries again."""
    into.mkdir(parents=True, exist_ok=True)
    dest = into / f.name
    if dest.exists():
        dest = into / f"{f.stem}.{int(f.stat().st_mtime_ns)}{f.suffix}"
    try:
        os.replace(f, dest)
    except OSError as e:
        get_logger(cfg)("ingest", f.name, "archive_failed", why=str(e)[:120])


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
    """Delete what a broken upload or download left behind. Not at once: a younger one may still be on its way."""
    for f in inbox.glob("*"):
        if not f.is_file() or f.is_symlink() or f.suffix.lower() not in _PARTIAL_EXT:
            continue
        if cfg.host.now().timestamp() - f.stat().st_mtime > _PARTIAL_KEEP_S:
            try:
                f.unlink()
            except OSError as e:
                get_logger(cfg)("ingest", f.name, "sweep_failed", why=str(e)[:120])


def _reprobe_degraded(led: Ledger, cfg: Config) -> None:
    """Measure the videos again whose size could not be read when they came in. Nobody else looks again at a video that
    is known. One that still cannot be read waits for the next pass."""
    for sid, s in list(led.sources.items()):
        if s.degraded_reason != "probe_failed":
            continue
        p = Path(s.source_path)
        if not p.exists():
            continue
        w, h, dur = probe_dimensions(cfg.host, p)
        if w and h:
            led.sources[sid] = s.model_copy(
                update={"width": w, "height": h, "duration": dur or None, "degraded_reason": None}
            )
            get_logger(cfg)("ingest", sid, "reprobe_ok", width=w, height=h)


# Seconds. A download that hangs is ended.
_YTDLP_TIMEOUT = 600.0


def _copy_in(cfg: Config, f: Path, dest: Path) -> bool:
    """Copy a file in, whole or not at all. False when that fails, which is logged: the file stays in the inbox for the
    next pass."""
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
    """Hash, copy and measure one file, without the ledger's lock. None when it could not be copied."""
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
    """Write the row of a file, in the caller's transaction, unless the video is known. True when the file may be put
    away."""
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
    """Put the files away. Only after the ledger has saved their rows."""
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
    """Write the rows of the files, in the caller's transaction."""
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
    """The media files that lie in `inbox` now. Two such lists tell which files a download brought."""
    if not inbox.exists():
        return set()
    return {
        f.resolve() for f in inbox.rglob("*") if not f.is_symlink() and f.is_file() and f.suffix.lower() in MEDIA_EXT
    }


def download_url(cfg: Config, url: str) -> set[Path]:
    """Download a link with yt-dlp, and return the files it brought. They land in `01_inbox/.pull`, so that nothing the
    operator drops meanwhile is taken for them. It runs without the ledger's lock.

    Raises ToolchainMissingError without yt-dlp, DownloadError when yt-dlp fails or brings nothing, and
    TimeoutExpired after `_YTDLP_TIMEOUT`. The part of a file that is left then never comes in: it is no media file
    by its name."""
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
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        why = tail[-1][:200] if tail else f"exit {r.returncode}"
        raise DownloadError(f"yt-dlp failed (exit {r.returncode}): {why}")
    produced = _inbox_media(stage) - before
    if not produced:
        raise DownloadError("yt-dlp exited 0 but wrote no media")
    return produced
