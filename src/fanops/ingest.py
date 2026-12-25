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
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fanops.config import Config
from fanops.errors import DownloadError, ToolchainMissingError
from fanops.host import Host
from fanops.ids import make_id
from fanops.ingest_shard import SHARD_MIN_S, _stem_is_shard_part, shard_file, shard_points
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
# output from any manual drop, so ingest_drops(inbox=stage) catalogues ONLY the pull (ING-6/12)


@dataclass
class IngestCounts:
    """This-pass tally (ING-2/ING-5): the delta the operator actually sees, never the cumulative library size."""

    added: int = 0  # newly catalogued THIS pass (the delta)
    deduped: int = 0  # archived because already known (a re-drop)
    refused: int = 0  # a private paper by its name, a picture, or no video in it: moved to 01_inbox/refused
    copying: int = 0  # still being written: left in the inbox
    skipped: int = 0  # copy-failed / unverifiable: left in the inbox
    retired_dedup: list = None  # source ids whose sha256 matched a RETIRED row (re-upload dead-end)

    def __post_init__(self):
        if self.retired_dedup is None:
            self.retired_dedup = []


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
    batch_id: str | None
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


def _pull_stage(cfg: Config) -> Path:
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


def _stage_candidate(cfg: Config, f: Path, *, origin: str, batch_id: str | None) -> StagedCandidate | None:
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
        batch_id=batch_id,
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
        if prior is not None and c.batch_id and prior.batch_id != c.batch_id:
            get_logger(cfg)("ingest", prior.id, "batch_conflict", want=c.batch_id, have=prior.batch_id)
        if prior is not None and prior.source_origin != c.origin:
            get_logger(cfg)("ingest", prior.id, "origin_path_conflict", want=c.origin, have=prior.source_origin)
        return True
    birth = SourceState.pending if cfg.queue_gate else SourceState.catalogued
    eff_batch = c.batch_id if (c.batch_id or not cfg.queue_gate) else None
    led.add_source(
        Source(
            id=c.sid,
            state=birth,
            source_path=str(c.dest),
            source_origin=c.origin,
            sha256=c.digest,
            width=c.width,
            height=c.height,
            duration=c.duration,
            created_at=now_iso,
            degraded_reason=c.degraded_reason,
            batch_id=eff_batch,
            meta={"bytes": c.bytes},
        )
    )
    return True


def _archive_staged(cfg: Config, staged: StagedInbox) -> None:
    """ING-1 + M05: move disposed inbox files to .ingested/ ONLY after a successful txn commit."""
    for f in staged.archive_paths:
        _archive_inbox_file(_archive_dir(staged.inbox), f, cfg)


def stage_inbox_candidates(
    cfg: Config,
    *,
    origin: str = "drop",
    inbox: Path | None = None,
    batch_id: str | None = None,
    origin_paths: set[Path] | None = None,
) -> StagedInbox:
    """Lock-free ingest staging: scan inbox, hash+copy+probe each candidate — NO ledger flock held.
    Skips this box's `.ingested` archive, the refused files and a child `.pull` URL stage. The pull scanner passes
    `inbox=.pull` and is the only catalogue of that tree."""
    cfg.sources.mkdir(parents=True, exist_ok=True)
    box = inbox or cfg.inbox
    box.mkdir(parents=True, exist_ok=True)
    _sweep_partials(box, cfg)
    log, counts = get_logger(cfg), IngestCounts()
    refused = cfg.inbox / _REFUSED
    # Native rglob matches dot dirs. `.pull` is the URL stage (peer of `.ingested`), not a drop.
    # When box IS that stage, this path is a nested `box/.pull` and the pull's own files still match.
    done = {p.resolve() for p in (_archive_dir(box), box / _PULL_STAGE, refused)}
    candidates: list[StagedCandidate] = []
    archive_paths: list[Path] = []
    for f in sorted(box.rglob("*")):
        if f.is_symlink() or not f.is_file() or f.name == ".gitkeep" or f.suffix.lower() not in MEDIA_EXT:
            continue
        if not done.isdisjoint(f.resolve().parents):
            continue
        if _still_written(cfg.host, box, f):
            counts.copying += 1
            log("ingest", f.name, "copying", bytes=f.stat().st_size)
            continue
        if is_excluded(f.name):
            why = "the name of a private paper"
        elif f.suffix.lower() in _STILL_EXT:
            why = "a picture"
        else:
            probe = has_video_stream(cfg.host, f)
            if probe is None:
                counts.skipped += 1
                log("ingest", f.name, "skipped", why="probe_unavailable")
                continue
            why = None if probe else "no video in it"
        if why is not None:
            counts.refused += 1
            log("ingest", f.name, "refused", level="warning", reason=why)
            _archive_inbox_file(refused, f, cfg)
            continue
        file_origin = origin if (origin_paths is None or f.resolve() in origin_paths) else "drop"
        degraded_override: str | None = None
        _pw, _ph, dur = probe_dimensions(cfg.host, f)
        if dur > SHARD_MIN_S and not _stem_is_shard_part(f.stem):
            parts = shard_file(cfg, f, shard_points(cfg.host, f, dur))
            if parts:
                for part in parts:
                    c = _stage_candidate(cfg, part, origin=file_origin, batch_id=batch_id)
                    if c is None:
                        counts.skipped += 1
                        continue
                    candidates.append(c)
                    archive_paths.append(part)
                archive_paths.append(f)
                continue
            degraded_override = "shard_failed"
        digest = sha256_of(f)
        sid = make_id("src", digest)
        snap = Ledger.load(cfg)
        if snap.already_seen(sha256=digest):
            # The same bytes as a known source. When a live source's working copy is gone from sources/, this drop
            # IS the file every render reads: put it back at the path the ledger names before archiving the drop.
            # A retired source renders nothing, so its re-drop stays the retired-dedup dead end.
            prior = next(s for s in snap.sources.values() if s.sha256 == digest)
            if prior.state is not SourceState.retired and prior.source_path and not Path(prior.source_path).is_file():
                if not _copy_in(cfg, f, Path(prior.source_path)):
                    counts.skipped += 1
                    continue
                log("ingest", prior.id, "source_restored", path=prior.source_path)
            candidates.append(
                StagedCandidate(
                    inbox_path=f,
                    digest=digest,
                    sid=sid,
                    dest=cfg.sources / f"{sid}{f.suffix.lower()}",
                    width=0,
                    height=0,
                    duration=None,
                    degraded_reason=None,
                    origin=file_origin,
                    batch_id=batch_id,
                    bytes=f.stat().st_size,
                    dedup_only=True,
                )
            )
            archive_paths.append(f)
            continue
        c = _stage_candidate(cfg, f, origin=file_origin, batch_id=batch_id)
        if c is None:
            counts.skipped += 1
            continue
        if degraded_override and c.degraded_reason is None:
            c = dataclasses.replace(c, degraded_reason=degraded_override)
        candidates.append(c)
        archive_paths.append(f)
    return StagedInbox(inbox=box, candidates=candidates, archive_paths=archive_paths, counts=counts)


def ingest_staged(
    led: Ledger, cfg: Config, staged: StagedInbox, *, batch_id: str | None = None
) -> tuple[Ledger, IngestCounts]:
    """In-lock half of ingest: mint pre-staged candidates (hash/copy/probe already done lock-free)."""
    _reprobe_degraded(led, cfg)
    now_iso = iso_z(datetime.now(UTC))
    counts = staged.counts
    _auto_batch_id: str | None = None
    for c in staged.candidates:
        eff = c.batch_id or batch_id
        if eff is None and not c.dedup_only and not cfg.queue_gate:
            if _auto_batch_id is None:
                from fanops.batches import resolve_or_mint_drop_batch

                _auto_batch_id = resolve_or_mint_drop_batch(led).id
            eff = _auto_batch_id
        mint_c = (
            c
            if eff == c.batch_id
            else StagedCandidate(
                inbox_path=c.inbox_path,
                digest=c.digest,
                sid=c.sid,
                dest=c.dest,
                width=c.width,
                height=c.height,
                duration=c.duration,
                degraded_reason=c.degraded_reason,
                origin=c.origin,
                batch_id=eff,
                bytes=c.bytes,
                dedup_only=c.dedup_only,
            )
        )
        n_before = len(led.sources)
        _mint_candidate(led, cfg, mint_c, now_iso=now_iso, counts=counts)
        if mint_c.dedup_only or len(led.sources) <= n_before:
            counts.deduped += 1
        else:
            counts.added += 1
    return led, counts


def _inbox_media(inbox: Path) -> set[Path]:
    """Resolved paths of the media files currently in `inbox` — the snapshot domain for per-file origin
    correlation (audit c0-f1). Mirrors ingest_drops' own symlink/MEDIA_EXT filter so a before/after delta
    is apples-to-apples; deliberately skips the has_video_stream probe (a subprocess) — the delta only needs
    to identify which paths are NEW, and a non-video new file is dropped at ingest anyway."""
    if not inbox.exists():
        return set()
    return {
        f.resolve() for f in inbox.rglob("*") if not f.is_symlink() and f.is_file() and f.suffix.lower() in MEDIA_EXT
    }


def ingest_drops(
    led: Ledger,
    cfg: Config,
    *,
    origin: str = "drop",
    inbox: Path | None = None,
    batch_id: str | None = None,
    origin_paths: set[Path] | None = None,
    staged: StagedInbox | None = None,
) -> tuple[Ledger, IngestCounts]:
    """Mint staged inbox candidates. When `staged` is omitted (tests/convenience), stages lock-free,
    mints, and archives in one call. Production hot paths pass pre-staged rows and archive after commit."""
    owned = staged is None
    if owned:
        staged = stage_inbox_candidates(cfg, origin=origin, inbox=inbox, batch_id=batch_id, origin_paths=origin_paths)
    led, counts = ingest_staged(led, cfg, staged, batch_id=batch_id)
    if owned:
        _archive_staged(cfg, staged)
    return led, counts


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
    produced set into ingest_drops(origin="url", inbox=stage, origin_paths=...). Snapshot-diff is deliberate
    over parsing yt-dlp stdout — version-independent and robust to the merge/post-process rename.
    rc 0 with an empty stage delta raises DownloadError (not success / empty set)."""
    stage = _pull_stage(cfg)
    before = _inbox_media(stage)
    try:
        r = subprocess.run(
            ["yt-dlp", "-o", str(stage / "%(title).80s.%(ext)s"), "--no-playlist", "--merge-output-format", "mp4", url],
            check=False,
            capture_output=True,
            text=True,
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


def scan_local(roots: list[Path]) -> list[str]:
    out: list[str] = []
    for root in roots:
        for f in Path(root).rglob("*"):
            if f.is_symlink():  # ECC fix #9: don't surface links that escape the scanned root
                continue
            if f.is_file() and f.suffix.lower() in MEDIA_EXT and not is_excluded(f.name):
                out.append(str(f))
    return sorted(out)
