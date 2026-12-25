# src/fanops/ledger.py
"""The one record of the videos (`sources`), moments, clips, posts and batches: `00_control/ledger.sqlite`, five maps from
id to unit.
Writes are ATOMIC (one BEGIN IMMEDIATE txn over the rows that changed) so the 're-run advance()'
model cannot corrupt or lose updates. A file that is gone, or that another version of the code wrote, is refused;
`Ledger.migrate` alone moves one to this version, and the keeper runs it (`python -m fanops.ledger migrate`).
Provides reconcile (upsert+cascade) and retire."""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from fanops.config import Config
from fanops.controlio import control_file_txn, load_raw_list, write_json_atomic
from fanops.errors import ControlFileError, LockBusyError, StageBusyError, ToolchainMissingError
from fanops.errors import reason as _reason
from fanops.ledger_sqlite import LAYOUT_VERSION, Counts, SqliteLedgerStore, behind, too_old
from fanops.log import get_logger
from fanops.models import (
    # MOL-802: the post-side state sets are DEFINED beside PostState. Aliased on
    # import so the class attributes below can re-export them under their own
    # names without shadowing, and without minting a `fanops` package edge.
    _LIVE_POST_STATES as _MODELS_LIVE_POST_STATES,
)
from fanops.models import (
    _POST_TERMINAL_REQUIRES_URL,
    Batch,
    Clip,
    ClipState,
    Moment,
    MomentState,
    Post,
    PostState,
    Source,
    SourceErrorKind,
    SourceState,
)
from fanops.models import (
    _PROTECTED_POST_STATES as _MODELS_PROTECTED_POST_STATES,
)
from fanops.text import safe_public_url
from fanops.timeutil import operator_local_day

_UNSET = object()  # MOL-779: omit optional kwargs from set_*_state model_copy update
_HELD_LONG = 2.0  # seconds: a transaction that keeps the lock longer is named in the log


def _migrate_v13_unapproved_posts_have_no_time(raw: dict) -> dict:
    """v12->v13: an unapproved post loses its time. Until now each was given one when it was made, weeks before anybody
    approved it; from here on it has one only if the operator sets it."""
    posts = {
        pid: {**p, "scheduled_time": None} if isinstance(p, dict) and p.get("state") == "awaiting_approval" else p
        for pid, p in raw.get("posts", {}).items()
    }
    return {**raw, "posts": posts}


def _migrate_v15_a_failed_question_parks_no_captioned_clip(raw: dict) -> dict:
    """v14->v15: a clip parked because a caption question failed goes on with the sentences it has, and the caption stage
    asks for the ones it lacks."""
    goes_on = {"held": False, "held_reason": None, "state": "captioned"}
    clips = {
        cid: {**c, **goes_on} if isinstance(c, dict) and c.get("held_reason") == "caption_missing_language" else c
        for cid, c in raw.get("clips", {}).items()
    }
    return {**raw, "clips": clips}


def _migrate_v16_dropped_clips_come_back(raw: dict) -> dict:
    """v15->v16: a new pick used to retire moments whose clips were approved or sent. Those that still have their clip are in
    use again. A post retired with one waits for approval, without its old time; every other post stays as it is."""
    sources, moments, clips, posts = (raw.get(name, {}) for name in ("sources", "moments", "clips", "posts"))

    def back(clip) -> bool:
        moment = moments.get(clip.get("parent_id")) if isinstance(clip, dict) else None
        if not isinstance(moment, dict) or moment.get("state") != "retired":
            return False
        return (sources.get(moment.get("parent_id")) or {}).get("state") != "retired"

    in_use = {cid: {**c, "state": "queued"} for cid, c in clips.items() if back(c)}
    waits = {"state": "awaiting_approval", "scheduled_time": None, "error_reason": None, "error_kind": None}
    return {
        **raw,
        "moments": {
            **moments,
            **{c["parent_id"]: {**moments[c["parent_id"]], "state": "clipped"} for c in in_use.values()},
        },
        "clips": {**clips, **in_use},
        "posts": {
            pid: {**p, **waits}
            if isinstance(p, dict) and p.get("state") == "retired" and p.get("parent_id") in in_use
            else p
            for pid, p in posts.items()
        },
    }


def _migrate_v17_only_states_in_use(raw: dict) -> dict:
    """v16->v17: a clip is `queued` for good once its posts are made; `published` and `analyzed` are states of a post. A
    video that was `discovered` waits for Make clips like any other: `pending`. The fields that nobody reads go with this
    step: a row is written as the models have it."""
    new = {"clips": {"published": "queued", "analyzed": "queued"}, "sources": {"discovered": "pending"}}
    changed = {
        name: {
            i: {**row, "state": states.get(row.get("state"), row.get("state"))} for i, row in raw.get(name, {}).items()
        }
        for name, states in new.items()
    }
    return {**raw, **changed}


def _migrate_v18_what_is_over_goes(raw: dict) -> dict:
    """v17->v18: a failed question used to leave its reason on the video for good. What questions lack is worked out from now
    on (`agentstep.failed_questions`), so only what is wrong with the file itself stays. And a post that waits to go out
    forgets the id it had at Postiz: that one failed it, and a post with an id is never sent again."""
    sources = {
        sid: s if s.get("degraded_reason") in ("probe_failed", "shard_failed") else {**s, "degraded_reason": None}
        for sid, s in raw.get("sources", {}).items()
    }
    posts = {
        pid: {**p, "submission_id": None}
        if p.get("state") == "queued" and re.fullmatch(r"c[a-z0-9]{24}", p.get("submission_id") or "")
        else p
        for pid, p in raw.get("posts", {}).items()
    }
    return {**raw, "sources": sources, "posts": posts}


def _migrate_v19_why_a_video_failed(raw: dict) -> dict:
    """v18->v19: a video in `error` has the kind of its error, which used to be read out of the text in every pass."""

    def kind(text: str) -> str:
        for word, found in (("timed out", "timeout"), ("toolchain", "toolchain"), ("agent gate", "refused")):
            if word in text.lower():
                return found
        return "refused" if "picks invalid" in text else "bad_file"

    sources = {
        sid: {**s, "error_kind": s.get("error_kind") or kind(s.get("error_reason") or "")}
        if s.get("state") == "error"
        else s
        for sid, s in raw.get("sources", {}).items()
    }
    return {**raw, "sources": sources}


def _migrate_v20_a_caption_is_its_sentence(raw: dict) -> dict:
    """v19->v20: a clip keeps one sentence for each channel. The tags, hooks and reasons beside it answered questions that
    nobody asks any more. The tags on a post were such answers too: that field goes with this step."""
    clips = {
        cid: {
            **c,
            "meta_captions": {on: {"caption": said["caption"]} for on, said in (c.get("meta_captions") or {}).items()},
        }
        for cid, c in raw.get("clips", {}).items()
    }
    return {**raw, "clips": clips}


def _migrate_v21_one_way_to_cut(raw: dict) -> dict:
    """v20->v21: a clip of one range has a start and an end, and no list with that one range in it. A clip that was cut without
    its hook used to be repaired beside the normal cutting: it is an error now, and its moment is cut like any other. And each
    moment says how many of the video's peaks its clip shows."""
    sources, clips = raw.get("sources", {}), raw.get("clips", {})
    hookless = {c["parent_id"] for c in clips.values() if c.get("hook_burn_failed")}

    def shown(m: dict) -> list:
        return m.get("segments") or [(m["start"], m["end"])]

    def peaks(m: dict) -> int:
        found = (sources.get(m["parent_id"]) or {}).get("signal_peaks") or []
        return sum(any(start <= peak["t"] <= end for start, end in shown(m)) for peak in found)

    moments = {
        mid: {
            **m,
            "segments": m["segments"] if len(m.get("segments") or []) > 1 else [],
            "peaks_in_window": peaks(m),
            **({"state": "decided"} if mid in hookless and m["state"] == "clipped" else {}),
        }
        for mid, m in raw.get("moments", {}).items()
    }
    missing = {"state": "error", "error_reason": "hook_not_burned"}
    clips = {
        cid: {
            **{k: v for k, v in c.items() if k != "hook_burn_failed"},
            **(missing if c.get("hook_burn_failed") else {}),
        }
        for cid, c in clips.items()
    }
    return {**raw, "moments": moments, "clips": clips}


def _migrate_v22_a_score_is_worked_out(raw: dict) -> dict:
    """v21->v22: a post's score comes from its numbers whenever it is asked for (`track.standings`), so none is stored. And a
    video no longer keeps a request for more clips, or counts them: what viewers wanted says that (`adjust.offers`)."""

    def without(row: dict, *names: str) -> dict:
        return {k: v for k, v in row.items() if k not in names}

    score = ("lift_score", "lift_degraded", "lift_missing_keys")
    posts = {
        pid: {
            **p,
            "metrics": without(p.get("metrics") or {}, *score),
            "metrics_series": [without(row, *score) for row in p.get("metrics_series") or []],
        }
        for pid, p in raw.get("posts", {}).items()
    }
    sources = {
        sid: {**s, "meta": without(s.get("meta") or {}, "amplify_count", "pending_reopen")}
        for sid, s in raw.get("sources", {}).items()
    }
    return {**raw, "posts": posts, "sources": sources}


def _last_followers(cfg: Config) -> list[tuple[str, str, int]]:
    """(account, day, count) from `account_stats.json`, which held the last count of each account before the ledger did."""
    path = cfg.control / "account_stats.json"
    said = json.loads(path.read_text()) if path.exists() else {}
    days = {handle: operator_local_day(row["fetched_at"], cfg) for handle, row in said.items()}
    return [(handle, day, said[handle]["followers"]) for handle, day in days.items() if day]


def _drop_postiz_routes(cfg: Config) -> None:
    """accounts.json gave channels to Postiz, which FanOps left in December 2026. Nothing publishes such a channel, so it is
    not connected: its route goes, with the id that it had there."""
    with control_file_txn(cfg, cfg.accounts_lock_path):
        raw, rows = load_raw_list(cfg.accounts_path, "accounts")
        gone = [
            (row, platform)
            for row in rows
            if isinstance(row, dict) and isinstance(row.get("backends"), dict)
            for platform, name in row["backends"].items()
            if str(name).strip().lower() == "postiz"
        ]
        for row, platform in gone:
            del row["backends"][platform]
            (row.get("integrations") or {}).pop(platform, None)
        if gone:
            write_json_atomic(cfg.accounts_path, raw)


# The shape of a stored row. A changed field is a step below, never a silent drop: version N <- a function of version N-1.
# The first twelve steps are gone. A copy from before them is restored with the fanops that wrote it.
SCHEMA_VERSION = 22
_MIGRATIONS = {
    13: _migrate_v13_unapproved_posts_have_no_time,
    14: lambda raw: raw,  # a moment counts the passes that failed to cut its clip: `render_attempts`, 0 on older rows
    15: _migrate_v15_a_failed_question_parks_no_captioned_clip,
    16: _migrate_v16_dropped_clips_come_back,
    17: _migrate_v17_only_states_in_use,
    # What speech recognition finds out: `attempts`, `vocals`, `model`, `error_kind`. Of the older videos nobody knows.
    18: _migrate_v18_what_is_over_goes,
    19: _migrate_v19_why_a_video_failed,
    20: _migrate_v20_a_caption_is_its_sentence,
    21: _migrate_v21_one_way_to_cut,
    22: _migrate_v22_a_score_is_worked_out,
}


class _NewerSchema(ControlFileError):
    """A ledger written by a NEWER fanops than this code understands. A ControlFileError subtype so
    cli.main exits 2 cleanly, but raised as its own type inside load() so the generic 'invalid'
    rewrap doesn't reword it — the operator must see 'upgrade fanops', not 'invalid: ...'."""

    def __init__(self, on_disk: int):
        super().__init__(
            f"ledger.sqlite is schema v{on_disk} but this fanops understands only "
            f"v{SCHEMA_VERSION} — upgrade fanops (refusing to load a newer ledger and "
            f"silently drop its fields on save)"
        )


def _migrate(raw: dict, from_version: int) -> dict:
    """Bring the rows of an older ledger to SCHEMA_VERSION, one step after the other."""
    if from_version + 1 < min(_MIGRATIONS):
        raise too_old(f"a ledger of schema v{from_version}")
    for version in range(from_version + 1, SCHEMA_VERSION + 1):
        raw = _MIGRATIONS[version](raw)
    return raw


@contextmanager
def _file_lock(cfg: Config, lock_path: Path):
    """Mutual exclusion for ledger writes via fcntl.flock — chosen over an O_EXCL sentinel
    because the kernel RELEASES an flock when the holding process dies (H6). So a writer killed
    -9 mid-write leaves no held lock: the leftover file is inert and the next process acquires
    immediately. This SELF-HEALS the orphaned-lock outage (the old sentinel wedged every command
    for the timeout, then crashed, until a human rm'd the file). The only remaining wait is
    GENUINE contention — a second LIVE process (overlapping cron) — which we bound by `cfg.lock_wait_s`
    and surface as a typed LockBusyError the CLI catches, never an uncaught traceback."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    start = cfg.host.monotonic()
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as err:  # held by another LIVE process
                if cfg.host.monotonic() - start > cfg.lock_wait_s:
                    raise LockBusyError(
                        f"ledger lock busy > {cfg.lock_wait_s}s (another fanops process is writing): {lock_path}"
                    ) from err
                cfg.host.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _snapshot_dest(cfg: Config, now: datetime) -> Path:
    """Where a snapshot goes. The name starts with its UTC second, so names sort by time, and ends with a random token,
    so two snapshots of one second never share a file."""
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    token = secrets.token_hex(4)  # 8 hex chars: unique per call, keeps the name short
    return cfg.control / f"ledger.snapshot.{stamp}.{token}.sqlite"


def snapshot_is_restorable(cfg: Config, snapshot: Path) -> bool:
    """Whether a snapshot reads back as a ledger. Asked before anything is retired on the strength of it."""
    try:
        conn = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
        try:
            return conn.execute("SELECT value FROM ledger_meta WHERE key='schema_version'").fetchone() is not None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        get_logger(cfg)("ledger", "-", "snapshot_unrestorable", level="error", err=f"{type(exc).__name__}: {exc}"[:160])
        return False


def _snapshot_sidecar_path(sqlite_dest: Path, kind: str) -> Path:
    """Sibling path for a control-file sidecar: ledger.snapshot.T.sqlite -> ledger.snapshot.T.accounts.json."""
    name = sqlite_dest.name
    if not name.endswith(".sqlite"):
        return sqlite_dest.parent / f"{name}.{kind}.json"
    return sqlite_dest.with_name(name[:-7] + f".{kind}.json")


def _snapshot_copy_control_files(cfg: Config, sqlite_dest: Path) -> None:
    """Fail-open: copy present routing-truth control files into the snapshot bundle."""
    for kind, src in (("accounts", cfg.accounts_path), ("personas", cfg.personas_path)):
        if not src.exists():
            continue
        dest = _snapshot_sidecar_path(sqlite_dest, kind)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise


def _snapshot_restore_control_files(cfg: Config, sqlite_src: Path) -> None:
    """Fail-open: restore control-file sidecars when present; absent sidecars are not an error."""
    for kind, dst in (("accounts", cfg.accounts_path), ("personas", cfg.personas_path)):
        sidecar = _snapshot_sidecar_path(sqlite_src, kind)
        if not sidecar.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        try:
            shutil.copy2(sidecar, tmp)
            os.replace(tmp, dst)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise


class Ledger:
    def __init__(self, cfg: Config, *, store: SqliteLedgerStore | None = None):
        self.cfg = cfg
        self._store = store or SqliteLedgerStore(cfg)
        self.sources: dict[str, Source] = {}
        self.moments: dict[str, Moment] = {}
        self.clips: dict[str, Clip] = {}
        self.posts: dict[str, Post] = {}
        self.batches: dict[str, Batch] = {}  # named groups of videos, each for some of the accounts
        self._deferred_unlinks: list[str] = []  # M22: cascade clip paths unlinked only after commit

    @classmethod
    def load(cls, cfg: Config, *, store: SqliteLedgerStore | None = None) -> Ledger:
        led = cls(cfg, store=store)
        try:
            raw = led._store.read_raw()
        except (sqlite3.Error, OSError, LookupError, TypeError, ValueError) as e:
            raise ControlFileError(f"{cfg.ledger_path.name} invalid: {_reason(e)}") from e
        if raw is not None:
            if (on_disk := raw["schema_version"]) < SCHEMA_VERSION:
                raise behind(f"rows of schema v{on_disk}", f"v{SCHEMA_VERSION}")
            led._fill(raw)
        return led

    @classmethod
    def counts(cls, cfg: Config) -> Counts:
        """How much the ledger holds. Its file counts, so a page that asks every few seconds loads no row for it."""
        try:
            return SqliteLedgerStore(cfg).counts()
        except sqlite3.Error as e:
            raise ControlFileError(f"{cfg.ledger_path.name} invalid: {_reason(e)}") from e

    @classmethod
    def followers(cls, cfg: Config) -> dict[str, dict[str, int]]:
        """How many followers each account had, by day, the oldest first."""
        found: dict[str, dict[str, int]] = {}
        try:
            for account, day, count in SqliteLedgerStore(cfg).followers():
                found.setdefault(account, {})[day] = count
        except sqlite3.Error as e:
            raise ControlFileError(f"{cfg.ledger_path.name} invalid: {_reason(e)}") from e
        return found

    @classmethod
    def record_followers(cls, cfg: Config, day: str, counts: dict[str, int]) -> None:
        store = SqliteLedgerStore(cfg)
        with store.lock():
            store.add_followers((account, day, n) for account, n in counts.items())

    def _fill(self, raw: dict) -> None:
        """Take over the rows of `raw`, brought to this schema first. One of the wrong shape refuses the ledger, in one line."""
        try:
            on_disk = raw["schema_version"]
            if on_disk > SCHEMA_VERSION:
                # A ledger written by a NEWER fanops. Loading then saving would silently DROP its
                # future fields (pydantic extra="ignore"), corrupting a forward-version state store
                # on downgrade. A ControlFileError passes the except below, so it isn't reworded.
                raise _NewerSchema(on_disk)
            raw = _migrate(raw, on_disk)
            self.sources = {k: Source(**v) for k, v in raw.get("sources", {}).items()}
            self.moments = {k: Moment(**v) for k, v in raw.get("moments", {}).items()}
            self.clips = {k: Clip(**v) for k, v in raw.get("clips", {}).items()}
            # A published or analysed row without an https url fails the R1 invariant at Post(): it cannot load, and
            # _save_unlocked refuses it so it cannot rest.
            self.posts = {k: Post(**v) for k, v in raw.get("posts", {}).items()}
            self.batches = {k: Batch(**v) for k, v in raw.get("batches", {}).items()}
        except (AttributeError, LookupError, TypeError, ValueError) as e:
            raise ControlFileError(f"{self.cfg.ledger_path.name} invalid: {_reason(e)}") from e

    @classmethod
    def migrate(cls, cfg: Config) -> None:
        """Bring the file to this code's version: a snapshot, then every step in one transaction under the lock. Every row
        must fit this code's models before anything is written. Nothing happens to a file that is current, or that holds
        no ledger yet. No other function migrates; the keeper calls this one, in a process that runs the deployed code."""
        store = SqliteLedgerStore(cfg)
        done_with = ((LAYOUT_VERSION, 0), need := (LAYOUT_VERSION, SCHEMA_VERSION))
        if not store.exists() or store.version() in done_with:
            return

        def upgrade(raw: dict) -> dict:
            led = cls(cfg, store=store)
            led._fill(raw)
            _snapshot_copy_control_files(cfg, copy)
            _drop_postiz_routes(cfg)  # before the rows are written: the version they carry says that this is done too
            store.add_followers(_last_followers(cfg))
            return led._to_doc()

        copy = _snapshot_dest(cfg, cfg.host.now())
        with store.lock(migrating=True):
            if (have := store.version()) in done_with:
                return  # another process did it while this one waited for the lock
            done = store.migrate(upgrade, copy)
        (cfg.control / "account_stats.json").unlink(missing_ok=True)  # its counts are in the file now
        old, new = ("{}.{}".format(*v) for v in (have, need))
        get_logger(cfg)("ledger", "-", "migrated", from_version=old, to_version=new, **done)

    @classmethod
    @contextmanager
    def transaction(cls, cfg: Config):
        """Hold the ledger lock across the WHOLE load-mutate-save cycle (AUDIT B4). Acquiring the
        lock here — BEFORE load — closes the lost-update window that the save()-only lock left open
        (two overlapping passes both loaded a stale snapshot, last save() won, the other's updates
        vanished — silently dropping/duplicating real posts under cron). On exit the ledger is saved
        ONCE under the still-held lock. A second live process is excluded for the duration and gets a
        typed LockBusyError (bounded by `cfg.lock_wait_s`), never a silent overwrite.

        The save runs only on a CLEAN exit: if the with-block raises, the lock is still released
        (the store lock contextmanager's finally), but we do NOT save partial in-memory state — the
        on-disk ledger keeps the last committed snapshot. Callers wanting to persist progress despite
        a per-unit failure must catch+continue inside the block (mirroring advance()'s per-unit
        quarantine), exactly as they do today; an UNCAUGHT raise rolls back to the prior save.

        Nobody else can save meanwhile, so a block that takes longer than `_HELD_LONG` says so, with the name of the
        function that opened it."""
        opened_by = sys._getframe(2).f_code.co_qualname  # 0 is this generator, 1 the context manager around it
        store = SqliteLedgerStore(cfg)
        since = None
        try:
            with store.lock():
                since = cfg.host.monotonic()
                led = cls.load(cfg, store=store)
                yield led
                led._save_unlocked()
                led._drain_deferred_unlinks()
        finally:
            if since is not None and (held := cfg.host.monotonic() - since) > _HELD_LONG:
                get_logger(cfg)("ledger", opened_by, "held", level="warning", seconds=round(held, 1))

    def _to_doc(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,  # stamp the on-disk shape (Phase 4a)
            "sources": {k: v.model_dump() for k, v in self.sources.items()},
            "moments": {k: v.model_dump() for k, v in self.moments.items()},
            "clips": {k: v.model_dump() for k, v in self.clips.items()},
            "posts": {k: v.model_dump() for k, v in self.posts.items()},
            "batches": {k: v.model_dump() for k, v in self.batches.items()},
        }

    def _save_unlocked(self) -> None:
        """The write half of save(), WITHOUT re-acquiring the lock (BEGIN IMMEDIATE txn held by transaction())."""
        # In-place `post.public_url = …` does not re-run Post's model_validator; refuse a
        # published/analyzed + non-https row here so it cannot rest on disk.
        for p in self.posts.values():
            if p.state in _POST_TERMINAL_REQUIRES_URL and not safe_public_url(p.public_url):
                raise ControlFileError(
                    f"{self.cfg.ledger_path.name} invalid: post {p.id} state={p.state.value} "
                    f"requires a https public_url"
                )
        self._store.write_raw(self._to_doc())

    def save(self) -> None:
        """Standalone save (responder, snapshot, tests); production hot paths use
        `Ledger.transaction()`. Acquires the lock, then delegates the write to _save_unlocked. A caller
        already inside Ledger.transaction() must NOT call this (it would self-deadlock/LockBusyError) —
        it gets the single exit-save instead."""
        with self._store.lock():
            self._save_unlocked()
            self._drain_deferred_unlinks()

    def _drain_deferred_unlinks(self) -> None:
        for path in self._deferred_unlinks:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError as exc:
                    get_logger(self.cfg)(
                        "ledger", "-", "cascade_unlink_failed", level="warning", path=path, err=str(exc)[:160]
                    )
        self._deferred_unlinks.clear()

    # ---- snapshot and rollback ---------------------------------
    # A snapshot is a SQLite .backup() of ledger.sqlite, named with a UTC timestamp under 00_control
    # (any snapshot in 00_control stays LOADABLE).
    @classmethod
    def snapshot(cls, cfg: Config, *, now: datetime | None = None) -> Path:
        """Write a timestamped SQLite backup of the live ledger to 00_control and RETURN its path. Taken
        under the ledger lock. A missing ledger.sqlite first materializes an empty ledger so the snapshot
        is always loadable."""
        now = now or cfg.host.now()
        store = SqliteLedgerStore(cfg)
        if store.read_raw() is None:
            cls.load(cfg, store=store).save()  # materialize an empty (but valid) ledger to snapshot
        dest = _snapshot_dest(cfg, now)  # MOL-75: structurally-unique dest (timestamp + token)
        with store.lock():
            store.snapshot(dest)
        _snapshot_copy_control_files(cfg, dest)
        return dest

    @classmethod
    def restore_snapshot(cls, cfg: Config, snapshot_path: Path | str) -> None:
        """Restore ledger.sqlite FROM a snapshot. RC-5: the normal path writes the snapshot's rows IN
        PLACE under the SAME ledger lock Ledger.transaction takes (store.lock() -> BEGIN IMMEDIATE), so a
        restore can NEVER swap the db file out from under an open transaction — the race that let a
        just-committed write vanish with no error (and that the old test asserted was correct). The
        whole-file replace (store.restore -> os.replace) is retained ONLY for a live file that this code cannot
        write into: lost, corrupt, or of another layout. A file that holds no ledger is refused. Rows of an older
        schema are migrated. Also restores accounts.json / personas.json sidecars when present."""
        store = SqliteLedgerStore(cfg)
        src = Path(snapshot_path)
        doc = store.read_raw_from(src)
        if doc is None:
            raise ControlFileError(f"{src} is no snapshot: it holds no ledger. Nothing was changed")
        try:
            in_place = store.read_raw() is not None
        except (ControlFileError, sqlite3.Error):
            in_place = False
        if in_place:
            with store.lock():  # serialize with Ledger.transaction (RC-5)
                store.write_raw(doc)
        else:
            with _file_lock(
                cfg, cfg.lock_path
            ):  # INV-07: fcntl domain shared — writers nest _file_lock inside store.lock()
                store.restore(src)
        _snapshot_restore_control_files(cfg, src)
        cls.migrate(cfg)

    # ---- a new row: a video or a post that is there already stays as it is; a moment or a clip is made anew ----
    def add_source(self, s: Source) -> None:
        self.sources.setdefault(s.id, s)

    def add_moment(self, m: Moment) -> None:
        self.moments[m.id] = m

    def add_clip(self, c: Clip) -> None:
        self.clips[c.id] = c

    def add_post(self, p: Post) -> None:
        self.posts.setdefault(p.id, p)

    # ---- typed state setters (FIX F65 — no cross-unit scan) ----
    # ECC fix #10: immutable update (model_copy + dict reassignment) instead of in-place `.state =`.
    # Aligns with the project's immutable-data rule and is safe if a model is ever frozen; the dict
    # reassignment makes the new object the one every later reader (and serialization) sees.
    # MOL-779: optional error_reason= writes a state and its reason in one step. Kw-only + _UNSET so a bare set_*_state(id, st) leaves error_reason untouched; pass
    # error_reason=None to clear. MOL-781: set_post_state also carries error_kind=, and a reason written without one clears it.
    def set_source_state(self, uid: str, st: SourceState, *, error_reason=_UNSET, error_kind=None) -> None:
        upd: dict = {"state": st}
        if error_reason is not _UNSET:
            upd["error_reason"] = error_reason
            upd["error_kind"] = error_kind  # a kind belongs to the reason it came with
        self.sources[uid] = self.sources[uid].model_copy(update=upd)

    def stop_source(self, cfg: Config, uid: str, kind: SourceErrorKind, reason: str) -> None:
        """The work on a video stopped, and why. The next pass goes on with it if `Source.resumes` says so; any other is
        given up until somebody presses Try again in the Library."""
        s = self.sources[uid]
        passes = kind in (SourceErrorKind.busy, SourceErrorKind.timeout)
        self.sources[uid] = s = s.model_copy(update={"attempts": s.attempts + passes})
        self.set_source_state(uid, SourceState.error, error_reason=reason[:300], error_kind=kind)
        log, why = get_logger(cfg), reason[:200]
        if self.sources[uid].resumes:
            log("source", uid, "stopped", level="warning", kind=kind, attempt=s.attempts, reason=why)
        else:
            log("source", uid, "given_up", level="error", kind=kind, attempt=s.attempts, reason=why)

    def source_failed(self, cfg: Config, uid: str, exc: Exception) -> None:
        """An error stopped the work on a video."""
        if isinstance(exc, (StageBusyError, LockBusyError)):
            kind = SourceErrorKind.busy
        elif isinstance(exc, subprocess.TimeoutExpired):
            kind = SourceErrorKind.timeout
        elif isinstance(exc, (ToolchainMissingError, OSError)):
            kind = SourceErrorKind.toolchain
        else:
            kind = SourceErrorKind.bad_file
        self.stop_source(cfg, uid, kind, f"{type(exc).__name__}: {exc}")

    def set_moment_state(self, uid: str, st: MomentState, *, error_reason=_UNSET) -> None:
        upd: dict = {"state": st}
        if error_reason is not _UNSET:
            upd["error_reason"] = error_reason
        self.moments[uid] = self.moments[uid].model_copy(update=upd)

    def set_clip_state(self, uid: str, st: ClipState, *, error_reason=_UNSET) -> None:
        upd: dict = {"state": st}
        if error_reason is not _UNSET:
            upd["error_reason"] = error_reason
        self.clips[uid] = self.clips[uid].model_copy(update=upd)

    def set_post_state(self, uid: str, st: PostState, *, error_reason=_UNSET, error_kind=_UNSET) -> None:
        upd: dict = {"state": st}
        if st in (PostState.published, PostState.analyzed):
            upd["error_reason"] = None  # terminal success: failure latches must not survive (MOL-781)
            upd["error_kind"] = None
        else:
            if error_reason is not _UNSET:
                upd["error_reason"] = error_reason
                upd["error_kind"] = None  # a kind belongs to the reason it came with
            if error_kind is not _UNSET:
                upd["error_kind"] = error_kind
        self.posts[uid] = self.posts[uid].model_copy(update=upd)

    # ---- post-approval gate (caller holds the transaction; in-lock guard => contended/wrong-state is a clean no-op) ----
    def approve_post(self, uid: str) -> None:
        """awaiting_approval -> queued. The post has its time by then, a slot of `fanops.schedule` or the operator's own:
        a queued post without one never goes out."""
        p = self.posts.get(uid)
        if p is None or p.state is not PostState.awaiting_approval:
            return  # only an unapproved post promotes
        if not p.scheduled_time:
            raise ValueError(f"{uid} has no time to go out at")
        self.posts[uid] = p.model_copy(update={"state": PostState.queued})

    def reject_post(self, uid: str) -> None:
        p = self.posts.get(uid)
        if p is not None and p.state is PostState.awaiting_approval:  # only discard an unapproved post
            self.posts[uid] = p.model_copy(update={"state": PostState.rejected})

    def unapprove_post(self, uid: str) -> None:
        p = self.posts.get(uid)
        if p is not None and p.state is PostState.queued:  # send an approved-but-unsent post back to review
            # Without its slot, so that a time on an unapproved post is always one the operator set.
            self.posts[uid] = p.model_copy(update={"state": PostState.awaiting_approval, "scheduled_time": None})

    def unapprove_queued_for_account(self, handle: str) -> int:
        n = 0
        for p in self.posts.values():
            if p.state is PostState.queued and p.account == handle:
                self.unapprove_post(p.id)
                n += 1
        return n

    # ---- queries ----
    def already_seen(self, *, sha256: str | None = None) -> bool:
        return any(s.sha256 == sha256 for s in self.sources.values()) if sha256 else False

    def sources_in_state(self, st: SourceState) -> list[Source]:
        return [s for s in self.sources.values() if s.state is st]

    def moments_in_state(self, st: MomentState) -> list[Moment]:
        return [m for m in self.moments.values() if m.state is st]

    def clips_in_state(self, st: ClipState) -> list[Clip]:
        return [c for c in self.clips.values() if c.state is st]

    def posts_in_state(self, st: PostState) -> list[Post]:
        return [p for p in self.posts.values() if p.state is st]

    def moments_of(self, source_id: str) -> list[Moment]:
        return [m for m in self.moments.values() if m.parent_id == source_id]

    def clips_of(self, moment_id: str) -> list[Clip]:
        return [c for c in self.clips.values() if c.parent_id == moment_id]

    def posts_of(self, clip_id: str) -> list[Post]:
        return [p for p in self.posts.values() if p.parent_id == clip_id]

    def review_posts(self) -> list[Post]:
        """The ONE definition of "needs the operator": an awaiting_approval post whose lineage is still live
        (`can_promote`). No other condition. Every operator-facing surface consumes this — a raw
        `state is awaiting_approval` tally answers a DIFFERENT question (a state census, not a worklist) and
        counts posts stranded under a retired moment. Pure, lock-free."""
        return [p for p in self.posts.values() if p.state is PostState.awaiting_approval and self.can_promote(p)]

    def attention_counts(self) -> dict[str, int]:
        """The operator worklist sized two ways over that ONE predicate: `posts` = actionable posts, `moments`
        = distinct non-held parent CLIPS. A clip fans out to many per-account surface posts, so counting posts
        overstates the worklist (the 'Home 57 vs Review 17' bug) — the worklist is clips. Pure, lock-free."""
        posts = self.review_posts()
        clips = {p.parent_id: self.clips[p.parent_id] for p in posts}  # can_promote fails CLOSED, so each parent exists
        return {"posts": len(posts), "moments": sum(1 for c in clips.values() if not c.held)}

    def state_histogram(self, *, account: str | None = None) -> dict[PostState, int]:
        """Raw per-`PostState` census over `self.posts` — zeros filled for every enum member. Optional `account`
        filters to that handle. A state census, not a worklist (`review_posts` / `attention_counts` answer that).
        Pure, lock-free."""
        counts = dict.fromkeys(PostState, 0)
        for p in self.posts.values():
            if account is not None and p.account != account:
                continue
            counts[p.state] += 1
        return counts

    # ---- reconcile (FIX F08/F32): upsert keep-set, cascade-delete the rest for this source ----
    def reconcile_moments(self, source_id: str, keep: dict[str, Moment]) -> dict[str, int]:
        """Put a new pick in place of the old one. Returns how many moments are `new`, `kept` and `dropped`, and how many
        `waiting` posts left Review with the dropped ones."""
        existing = {m.id: m.state is MomentState.retired for m in self.moments_of(source_id)}
        left_out = {mid: self._delete_moment_cascade(mid) for mid in existing if mid not in keep}
        gone = {mid: waiting for mid, waiting in left_out.items() if waiting is not None and not existing[mid]}
        for mid, m in keep.items():
            prior = self.moments.get(mid)
            if prior is not None and prior.state is MomentState.retired:
                # AUDIT M1: never resurrect a retired moment, which was
                # deliberately suppressed from future work; a fresh `decided` copy from a later
                # decision would otherwise overwrite that, re-rendering + re-posting a retired
                # lineage. Skip the upsert — the retirement stands. (A NON-retired prior is still
                # upserted in place, so legitimate re-decision keeps working.)
                continue
            self.add_moment(m)
        return {
            "new": len(set(keep) - set(existing)),
            "kept": sum(not retired for retired in existing.values()) - len(gone),
            "dropped": len(gone),
            "waiting": sum(gone.values()),
        }

    # A post that reached a platform, or may have, is never deleted with its moment: it carries the record of what was sent.
    # Both sets are defined beside PostState (models.py), which says why each state is in them.
    _LIVE_POST_STATES = _MODELS_LIVE_POST_STATES
    _PROTECTED_POST_STATES = _MODELS_PROTECTED_POST_STATES
    # The protected posts that have NEVER touched a platform: no remote object, no lift record, nothing for the
    # preserve rule to protect. They are protected from DELETION (the operator's un-reviewed work is not thrown
    # away) but they must not stay ACTIONABLE under a moment the pipeline has retired. Preserve-and-retire carries
    # DOWN to these; the live/ambiguous states in _LIVE_POST_STATES keep their state, because that record is the
    # whole reason preserve exists.
    _UNSHIPPED_POST_STATES = (PostState.awaiting_approval, PostState.queued)

    def _delete_moment_cascade(self, moment_id: str) -> int | None:
        """Drop a moment that a new pick left out, and return how many posts leave Review with it. A moment with an approved
        or sent post is not dropped (None). A post that waits, or was retired, keeps its row, its clip and its state: the
        moment retires over it, and `is_suppressed` derives the rest. Everything else is deleted, and a clip's file goes
        with its row, because no later sweep finds a file without one."""
        clips = self.clips_of(moment_id)
        posts = [p for c in clips for p in self.posts_of(c.id)]
        if any(p.state in self._LIVE_POST_STATES or p.state is PostState.queued for p in posts):
            return None
        stay = {p.parent_id for p in posts if p.state in self._PROTECTED_POST_STATES}
        for p in posts:
            if p.state not in self._PROTECTED_POST_STATES:
                self.posts.pop(p.id)
        for c in clips:
            if c.id not in stay:
                if c.path and os.path.exists(c.path):
                    self._deferred_unlinks.append(c.path)
                self.clips.pop(c.id)
        if not stay:
            self.moments.pop(moment_id, None)
        elif moment_id in self.moments:
            self.moments[moment_id] = self.moments[moment_id].model_copy(update={"state": MomentState.retired})
        return sum(p.state is PostState.awaiting_approval for p in posts)

    def preview_retire_cascade(self, source_id: str) -> dict:
        """Read-only tally of what retire_source will destroy vs suppress — powers an honest Studio confirm."""
        delete_moments = delete_clips = retire_moments = 0
        for mid in {m.id for m in self.moments_of(source_id)}:
            survived = False
            clips_deleted = 0
            for c in self.clips_of(mid):
                if any(p.state in self._PROTECTED_POST_STATES for p in self.posts_of(c.id)):
                    survived = True
                else:
                    clips_deleted += 1
            if survived:
                retire_moments += 1
            else:
                delete_moments += 1
                delete_clips += clips_deleted
        return {"delete_moments": delete_moments, "delete_clips": delete_clips, "retire_moments": retire_moments}

    # ---- M1 (structural-hooks): asset memory — retire-with-cascade + disk<->ledger rebuild ----
    def retire_source(self, source_id: str) -> None:
        """Whole-source lifecycle retirement via empty keep-set cascade (MOL-809 KEEP BOTH).

        Cascade-drops this source's moments/clips via `reconcile_moments(source_id, {})`. A live or
        protected descendant (`_PROTECTED_POST_STATES`) is preserved, NEVER
        deleted — the performance record survives. Then marks the source `retired`, which takes every
        clip that is left out of use with it (`is_suppressed`). The source
        FILE is LEFT on disk (a live post's media_url may point at it). Unprotected clip media still rides
        `_deferred_unlinks`.

        Runs inside the caller's open transaction. Preview, snapshot, confirmation and audit are the caller's
        (`commands.sources.cmd_retire_source`).
        """
        self.reconcile_moments(source_id, {})
        if source_id in self.sources:
            self.sources[source_id] = self.sources[source_id].model_copy(
                update={"state": SourceState.retired}
            )  # ECC fix #10

    def is_retired_source(self, source_id: str) -> bool:
        s = self.sources.get(source_id)
        return bool(s and s.state is SourceState.retired)

    # ---- derived disposition: the SINGLE owner of "is this lineage still live?" ----
    def is_suppressed(self, entity) -> bool:
        """Is this row's lineage DEAD? Walks post -> clip -> moment -> source over the already-loaded id-keyed maps
        (three dict gets, O(1)). Fails CLOSED: a MISSING clip or moment row is suppressed, NEVER live — an answer of
        "not retired" for a missing row is what once let a stranded post read as live work. Only
        `retired` suppresses; `rejected`/`failed` are workflow states this predicate does not read. Derived on every
        read, NEVER stored — no caller writes a label from this answer."""
        if isinstance(entity, Moment):
            return entity.state is MomentState.retired or self.is_retired_source(entity.parent_id)
        if isinstance(entity, Clip):
            if entity.state is ClipState.retired:
                return True
            m = self.moments.get(entity.parent_id)
            return True if m is None else self.is_suppressed(m)
        if isinstance(entity, Post):
            if entity.state is PostState.retired:
                return True
            c = self.clips.get(entity.parent_id)
            return True if c is None else self.is_suppressed(c)
        raise TypeError(f"is_suppressed: unsupported entity {type(entity).__name__}")

    def can_seed(self, clip) -> bool:
        """May this clip mint NEW posts / renders? A brand-risk HOLD is not seedable, nor is suppressed lineage."""
        return not clip.held and not self.is_suppressed(clip)

    def can_promote(self, post) -> bool:
        """May this post move FORWARD — approve -> queued, re-arm -> queued/awaiting_approval, or ship to a
        platform? ONE rule for all three (they ask the same question of the same row). A BACKWARD move
        (reject / discard / retire) is never gated by this."""
        return not self.is_suppressed(post)

    # ---- Account-First Studio: batch ops (named, account-targeted ingest groups; caller holds the transaction) ----
    def add_batch(self, b: Batch) -> None:
        self.batches.setdefault(b.id, b)  # idempotent by content-addressed id (re-submit dedup)

    def get_batch(self, bid: str) -> Batch | None:
        return self.batches.get(bid)


def main(argv: list[str]) -> int:
    """`python -m fanops.ledger migrate`: how the keeper has the deployed code migrate the ledger while it still has the
    previous code in memory itself."""
    if argv != ["migrate"]:
        raise SystemExit("usage: python -m fanops.ledger migrate")
    Ledger.migrate(Config(os.environ["FANOPS_ROOT"], env=os.environ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
