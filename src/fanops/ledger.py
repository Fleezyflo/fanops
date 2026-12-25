# src/fanops/ledger.py
"""Single source of truth: SQLite/WAL ledger at 00_control/ledger.sqlite (SCHEMA_VERSION-stamped), git-versioned.
Persists 6 id->unit (model) maps — sources, moments, clips, posts, batches, imported_media — plus 2 non-unit scalar/plain-dict maps: tag_log
("account|clip_id" -> ISO tag time) and variant_streaks ("account|platform" -> streak dict). Keep this
inventory in sync with _to_doc() / _save_unlocked (the serialization truth) whenever a map is added/removed.
Writes are ATOMIC (one BEGIN IMMEDIATE txn over the rows that changed) so the 're-run advance()'
model cannot corrupt or lose updates. A file that is gone, or that another version of the code wrote, is refused;
`Ledger.migrate` alone moves one to this version, and the keeper runs it (`python -m fanops.ledger migrate`).
Provides reconcile (upsert+cascade) and retire."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import secrets
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from fanops.config import Config
from fanops.errors import ControlFileError, LockBusyError
from fanops.errors import reason as _reason
from fanops.ids import child_id
from fanops.ledger_sqlite import LAYOUT_VERSION, SqliteLedgerStore, behind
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
    ImportedMedia,
    Moment,
    MomentState,
    Post,
    PostState,
    Source,
    SourceState,
    validate_account_handle,
)
from fanops.models import (
    _PROTECTED_POST_STATES as _MODELS_PROTECTED_POST_STATES,
)
from fanops.text import safe_public_url

_UNSET = object()  # MOL-779: omit optional kwargs from set_*_state model_copy update
_DEFAULT_LOCK_TIMEOUT = 30.0
_HELD_LONG = 2.0  # seconds: a transaction that keeps the lock longer is named in the log


# On-disk ledger shape version. BUMP when a model field changes shape (rename/retype/required) and
# add a _MIGRATIONS[N] step transforming v(N-1) raw -> vN BEFORE unit construction. A pre-versioning
# ledger (no schema_version key) reads as v0; v0->v1 is the no-op baseline stamp (the shape was
# already stable). The point is forward safety: a future field change becomes a migration step, not
# a silent field-drop (pydantic extra="ignore") or a load crash.
def _migrate_v3_created_at(raw: dict) -> dict:
    """v2->v3 backfill (content-lifecycle): stamp created_at on Source + Post rows lacking it. Source <- file
    mtime (true ingest day) when source_path exists, else a single migration-time stamp; Post <- scheduled_time
    when tz-aware parseable, else the stamp. Pure on the RAW dict (runs before unit construction); NEVER raises
    (any OSError/parse/type error -> the stamp). Idempotent: an existing created_at is kept. Does NOT touch
    published_at (a pre-existing published row has no true publish time; the grouper falls back to
    scheduled_time)."""
    from fanops.timeutil import iso_z, parse_iso  # local: cycle-safe (timeutil imports only stdlib)

    stamp = iso_z(datetime.now(UTC))
    out = dict(raw)
    srcs = dict(out.get("sources", {}))
    for sid, s in list(srcs.items()):
        if not isinstance(s, dict) or s.get("created_at"):
            continue
        ts = stamp
        sp = s.get("source_path")
        if sp and isinstance(sp, str):
            try:
                ts = iso_z(datetime.fromtimestamp(os.path.getmtime(sp), tz=UTC))
            except (OSError, ValueError, OverflowError, TypeError):
                ts = stamp
        srcs[sid] = {**s, "created_at": ts}
    out["sources"] = srcs
    posts = dict(out.get("posts", {}))
    for pid, p in list(posts.items()):
        if not isinstance(p, dict) or p.get("created_at"):
            continue
        ts = stamp
        st = p.get("scheduled_time")
        if st and isinstance(st, str):
            try:
                dt = parse_iso(st)
                ts = iso_z(dt) if dt.tzinfo is not None else stamp  # naive on-disk time -> stamp, never a local guess
            except (ValueError, TypeError, AttributeError):
                ts = stamp
        posts[pid] = {**p, "created_at": ts}
    out["posts"] = posts
    return out


def _migrate_v4_metrics_series(raw: dict) -> dict:
    """v3->v4 (P3): back-fill a single 'legacy'-tagged metrics_series row for every Post that already
    carries metrics but has no series yet, so a pre-P3 analyzed post keeps its one data point as the
    series' first entry. Pure on the RAW dict (runs before unit construction); NEVER raises (a non-dict
    post row is skipped, mirroring _migrate_v3_created_at); idempotent (a post with a non-empty
    metrics_series is untouched). A post with empty/absent metrics gets no row (the model default [] —
    we never fabricate a point from nothing). 'legacy' is deliberately NOT a CADENCE_OFFSETS member, so
    it never blocks a real future poll (due_offset only consults cadence offsets) and stays
    distinguishable downstream. Does NOT touch Post.metrics (the LATEST snapshot) — purely additive."""
    from fanops.timeutil import iso_z  # local: cycle-safe (timeutil imports only stdlib)

    stamp = iso_z(datetime.now(UTC))
    out = dict(raw)
    posts = dict(out.get("posts", {}))
    for pid, p in list(posts.items()):
        if not isinstance(p, dict) or p.get("metrics_series"):
            continue  # torn row / already migrated
        metrics = p.get("metrics")
        if isinstance(metrics, dict) and metrics:
            posts[pid] = {**p, "metrics_series": [{**metrics, "offset": "legacy", "captured_at": stamp}]}
    out["posts"] = posts
    return out


_ACCTSEL_METHOD_RANK = {"operator": 5, "llm": 4, "migrated": 3, "heuristic": 2, "fan_all_default": 1, "pending": 0}


def _account_selection_id(source_id: str, account: str) -> str:
    """Historical v8->v9 migration only — content-addressed one-per-(source, account) id."""
    return child_id("acctsel", source_id, account)


def _pick_account_selection(rows: list[dict]) -> dict:
    """Choose the surviving row for a duplicate (source_id, account) group — prefer chosen methods over
    fan_all_default, then more moment_ids, then newer created_at."""

    def _key(s: dict):
        method = s.get("method") or "fan_all_default"
        return (_ACCTSEL_METHOD_RANK.get(method, 0), len(s.get("moment_ids") or []), s.get("created_at") or "")

    return max(rows, key=_key)


def _ledger_canon_handle(h: str) -> str:
    """Best-effort canonical account handle for on-disk ledger rows (legacy '@' prefixes)."""
    try:
        return validate_account_handle(h)
    except ValueError:
        return (h or "").strip()


def _canonicalize_ledger_account_refs(raw: dict) -> dict:
    """MOL-164: rewrite legacy non-canonical account handles across ledger maps on read."""
    out = dict(raw)
    for po in (out.get("posts") or {}).values():
        if isinstance(po, dict) and po.get("account"):
            po["account"] = _ledger_canon_handle(po["account"])
    for m in (out.get("moments") or {}).values():
        if isinstance(m, dict) and m.get("affinities"):
            m["affinities"] = sorted({_ledger_canon_handle(h) for h in m["affinities"] if h})
    return out


def _dedupe_account_selections(raw: dict) -> dict:
    """Collapse @-alias duplicates to one canonical row per (source_id, account). Idempotent."""
    out = dict(raw)
    selections = dict(out.get("account_selections") or {})
    if not selections:
        return out
    groups: dict[tuple[str, str], list[tuple[str, dict]]] = {}
    for sid, s in selections.items():
        if not isinstance(s, dict):
            continue
        src_id = s.get("source_id")
        try:
            acct = validate_account_handle(s.get("account") or "")
        except ValueError:
            continue
        if not src_id or not acct:
            continue
        norm = dict(s)
        norm["account"] = acct
        norm["id"] = _account_selection_id(src_id, acct)
        groups.setdefault((src_id, acct), []).append((sid, norm))
    deduped: dict[str, dict] = {}
    for rows in groups.values():
        winner = _pick_account_selection([r for _, r in rows])
        deduped[winner["id"]] = winner
    out["account_selections"] = deduped
    return out


def _migrate_v8_account_selections(raw: dict) -> dict:
    """v8->v9 (RF1): lift the legacy, non-durable Moment.affinities into durable AccountSelection rows."""
    out = dict(raw)
    selections = dict(out.get("account_selections") or {})  # idempotent: keep any already-migrated rows
    facts = out.get("selection_facts") or {}
    llm_pairs = {
        (f["source_id"], f["account"])
        for f in facts.values()
        if isinstance(f, dict) and f.get("method") == "llm" and f.get("source_id") and f.get("account")
    }
    groups: dict = {}
    for mid, m in (out.get("moments") or {}).items():
        if not isinstance(m, dict):
            continue  # torn row -> skip, never raise
        affs = m.get("affinities") or []
        sid = m.get("parent_id")
        if not affs or not sid:
            continue  # empty affinities / no parent -> no record
        for handle in affs:
            groups.setdefault((sid, handle), []).append(mid)
    for (sid, handle), mids in groups.items():
        try:
            acct = validate_account_handle(handle)
        except ValueError:
            continue
        asid = _account_selection_id(sid, acct)
        if asid in selections:
            continue  # idempotent: never overwrite an existing row
        method = "llm" if (sid, handle) in llm_pairs else "migrated"
        selections[asid] = {
            "id": asid,
            "source_id": sid,
            "account": acct,
            "moment_ids": sorted(mids),
            "method": method,
            "batch_id": None,
            "created_at": None,
        }
    out["account_selections"] = selections
    return _dedupe_account_selections(out)


def _migrate_v10_drop_selections(raw: dict) -> dict:
    """v10->v11 (P12/MOL-154): drop the retired account_selections + selection_facts maps. Idempotent."""
    out = dict(raw)
    out.pop("account_selections", None)
    out.pop("selection_facts", None)
    return out


def _migrate_v12_rename_post_type(raw: dict) -> dict:
    """v11->v12 (MOL-824): rename Post on-disk key `product_type` → `post_type`. Pure on the RAW dict
    (runs before unit construction). Does NOT touch `imported_media` — ImportedMedia.product_type stays
    (Meta vocabulary). Prefer an existing `post_type` when both keys are present; always pop the old key.
    Idempotent: a second run finds nothing to rename (count-before-write: zero bytes when already clean).
    Without this hop, pydantic extra='ignore' would silently DROP every live declaration on load."""
    out = dict(raw)
    posts = dict(out.get("posts", {}))
    for pid, p in list(posts.items()):
        if not isinstance(p, dict) or "product_type" not in p:
            continue
        row = dict(p)
        if "post_type" not in row:
            row["post_type"] = row["product_type"]
        del row["product_type"]
        posts[pid] = row
    out["posts"] = posts
    return out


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


SCHEMA_VERSION = 16
# version N <- transform from N-1. v0 (pre-versioning) -> v1: shape unchanged, identity stamp.
# v1 -> v2 (M3): inject the new top-level stitch_plans map (additive; old ledgers had no such key).
# v2 -> v3 (content-lifecycle): backfill created_at on every Source + Post (Source <- file mtime, Post <-
# scheduled_time, else a single migration-time stamp). Additive + idempotent. published_at is NOT backfilled.
# v3 -> v4 (P3): back-fill a single 'legacy' metrics_series row for posts that already carry metrics.
# v4 -> v5 (Account-First Studio): inject the new top-level batches map (additive; batch_id rides the
# pydantic default on Source/Post, so NO row backfill — byte-for-byte the v1->v2 stitch_plans injection).
# v5 -> v6: inject the top-level renders map. Nothing fills or reads it any more.
# v6 -> v7 (M4 filing/naming/tracking): inject the new top-level selection_facts map (additive; the durable
# audit record of WHICH account got WHICH moment and WHY — Moment.affinities is non-durable). NO row backfill
# (nothing wrote facts pre-v7); old ledgers load with selection_facts={} — same injection shape as v5/v6.
# v7 -> v8: IDENTITY stamp (the v0->v1 baseline shape), registered so _migrate's hop-chain has no gap.
# v8 -> v9 (RF1 account-first differentiation): inject the new top-level account_selections map (additive; the
# durable, account-owned crosspost-gate input — (source, account) -> moment_ids + method, replacing the
# non-durable Moment.affinities filter-tag). NO row backfill in Task 1 (scaffold); the decided default for
# legacy affinities lands in Task 4. Old ledgers load with account_selections={} — same injection shape as v5/v6/v7.
# v10 -> v11 (P12/MOL-154): DROP the retired account_selections + selection_facts maps (the crosspost gate
# now reads Moment.affinities only; casting teardown removed all consumers). The v8->v9 hop (:9) still CREATES
# the maps for old ledgers, then :11 DROPS them — the hop-chain is v8->9->10->11 with no gap. Idempotent.
# (additive; the ImportedMedia entity — a live IG post PROBED from the platform with NO clip lineage, keyed by
# its Graph media_id). Old ledgers load with imported_media={} — same injection shape as v5/v6/v7/v9. A naive
# add that skips this step AND the load/save lines silently DROPS the map on the next save (pydantic doesn't
# own a top-level map); the round-trip test pins it.
# v11 -> v12 (MOL-824): rename Post on-disk key product_type → post_type (persistence migration; without it
# extra='ignore' silently drops the declaration). ImportedMedia.product_type is untouched.
# v12 -> v13: unapproved posts lose the time that was invented for them when they were made.
# v13 -> v14: a moment counts the passes that failed to cut its clip (`render_attempts`, 0 on every older row).
# v14 -> v15: clips parked as `caption_missing_language` go on.
# Additive + idempotent + never-raising. The ledger is NEVER wiped — every migration is copy-on-write.
_MIGRATIONS = {
    1: lambda raw: raw,
    2: lambda raw: {**raw, "stitch_plans": raw.get("stitch_plans", {})},
    3: _migrate_v3_created_at,
    4: _migrate_v4_metrics_series,
    5: lambda raw: {**raw, "batches": raw.get("batches", {})},
    6: lambda raw: {**raw, "renders": raw.get("renders", {})},
    7: lambda raw: {**raw, "selection_facts": raw.get("selection_facts", {})},
    8: lambda raw: raw,
    9: _migrate_v8_account_selections,
    10: lambda raw: {**raw, "imported_media": raw.get("imported_media", {})},
    11: _migrate_v10_drop_selections,
    12: _migrate_v12_rename_post_type,
    13: _migrate_v13_unapproved_posts_have_no_time,
    14: lambda raw: raw,
    15: _migrate_v15_a_failed_question_parks_no_captioned_clip,
    16: _migrate_v16_dropped_clips_come_back,
}

# M1: an ingested source file is named "{sid}{ext}" where sid = make_id("src", sha) = "src_" + sha1[:12]
# (lowercase hex). rebuild_catalog uses this shape to tell a genuinely-orphaned source file from junk
# (.gitkeep / .DS_Store / a hand-dropped misnamed file) — only a matching stem becomes a discovered row.
_SID_RE = re.compile(r"^src_[0-9a-f]{12}$")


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
    """Hop-chain an older on-disk ledger up to SCHEMA_VERSION, applying each registered step in
    order. A gap in the chain (no step to the next version) is a fatal, typed error — better than
    constructing units from a half-migrated dict."""
    v = from_version
    while v < SCHEMA_VERSION:
        step = _MIGRATIONS.get(v + 1)
        if step is None:
            raise ControlFileError(f"ledger schema v{from_version}: no migration path to v{v + 1} — upgrade fanops")
        raw = step(raw)
        v += 1
    return raw


@contextmanager
def _file_lock(lock_path: Path, timeout: float | None = None):
    """Mutual exclusion for ledger writes via fcntl.flock — chosen over an O_EXCL sentinel
    because the kernel RELEASES an flock when the holding process dies (H6). So a writer killed
    -9 mid-write leaves no held lock: the leftover file is inert and the next process acquires
    immediately. This SELF-HEALS the orphaned-lock outage (the old sentinel wedged every command
    for the timeout, then crashed, until a human rm'd the file). The only remaining wait is
    GENUINE contention — a second LIVE process (overlapping cron) — which we bound by `timeout`
    and surface as a typed LockBusyError the CLI catches, never an uncaught traceback.

    timeout=None reads the module-level _DEFAULT_LOCK_TIMEOUT at CALL time (not bound as a
    default arg), so callers and tests can tune it without re-importing."""
    if timeout is None:
        timeout = _DEFAULT_LOCK_TIMEOUT
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    start = time.monotonic()
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as err:  # held by another LIVE process
                if time.monotonic() - start > timeout:
                    raise LockBusyError(
                        f"ledger lock busy > {timeout}s (another fanops process is writing): {lock_path}"
                    ) from err
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _snapshot_dest(cfg: Config, now: datetime) -> Path:
    """Mint the pre-wipe snapshot destination path (MOL-75). The filename keeps the second-granularity UTC
    timestamp as a SORTABLE/recognizable prefix, then appends a short random uniqueness token so two
    snapshots taken within the same wall-clock second can never target the same path — the collision class
    that could silently clobber the sole pre-wipe rollback point is eliminated by construction."""
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    token = secrets.token_hex(4)  # 8 hex chars: unique per call, keeps the name short
    return cfg.control / f"ledger.snapshot.{stamp}.{token}.sqlite"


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
            with contextlib.suppress(OSError):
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
            with contextlib.suppress(OSError):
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
        self.tag_log: dict[str, str] = {}  # "account|clip_id" -> ISO time of an artist tag (H3:
        # keyed per-tag, not per-account, so a re-tag can't
        # overwrite a time the cross-account de-cluster window
        # still needs)
        self.variant_streaks: dict[str, dict] = {}  # "account|platform" -> streak dict; nothing writes it any more
        self.batches: dict[str, Batch] = {}  # Account-First Studio: named, account-targeted ingest groups
        # (5th id->unit map; additive). Empty until a named ingest mints one.
        self.imported_media: dict[str, ImportedMedia] = {}  # ledger-rebuild: live IG posts PROBED from the platform
        # with NO clip lineage (9th id->unit map; additive). Keyed by the Graph
        # media_id (the natural key). Empty until the projection imports one (M2);
        # old ledgers load with {} (pre-v10) — the OFF/baseline shape is byte-identical.
        self._deferred_unlinks: list[str] = []  # M22: cascade clip paths unlinked only after commit

    @classmethod
    def load(cls, cfg: Config, *, store: SqliteLedgerStore | None = None) -> Ledger:
        led = cls(cfg, store=store)
        try:
            raw = led._store.read_raw()
        except (sqlite3.Error, OSError, TypeError, ValueError) as e:
            raise ControlFileError(f"{cfg.ledger_path.name} invalid: {_reason(e)}") from e
        if raw is not None:
            if (on_disk := raw["schema_version"]) < SCHEMA_VERSION:
                raise behind(f"rows of schema v{on_disk}", f"v{SCHEMA_VERSION}")
            led._fill(raw)
        return led

    def _fill(self, raw: dict) -> None:
        """Take over the rows of `raw`, brought to this schema first. One of the wrong shape refuses the ledger, in one line."""
        try:
            on_disk = raw.get("schema_version", 0)  # absent key => pre-versioning ledger (v0)
            if on_disk > SCHEMA_VERSION:
                # A ledger written by a NEWER fanops. Loading then saving would silently DROP its
                # future fields (pydantic extra="ignore"), corrupting a forward-version state store
                # on downgrade. A ControlFileError passes the except below, so it isn't reworded.
                raise _NewerSchema(on_disk)
            raw = _canonicalize_ledger_account_refs(_migrate(raw, on_disk))
            self.sources = {k: Source(**v) for k, v in raw.get("sources", {}).items()}
            self.moments = {k: Moment(**v) for k, v in raw.get("moments", {}).items()}
            self.clips = {k: Clip(**v) for k, v in raw.get("clips", {}).items()}
            # A published or analysed row without an https url fails the R1 invariant at Post(): it cannot load, and
            # _save_unlocked refuses it so it cannot rest.
            self.posts = {k: Post(**v) for k, v in raw.get("posts", {}).items()}
            self.tag_log = raw.get("tag_log", {})
            self.variant_streaks = raw.get("variant_streaks", {})
            self.batches = {k: Batch(**v) for k, v in raw.get("batches", {}).items()}
            self.imported_media = {k: ImportedMedia(**v) for k, v in raw.get("imported_media", {}).items()}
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
            return led._to_doc()

        with store.lock(migrating=True):
            if (have := store.version()) in done_with:
                return  # another process did it while this one waited for the lock
            done = store.migrate(upgrade, _snapshot_dest(cfg, datetime.now(UTC)))
        old, new = ("{}.{}".format(*v) for v in (have, need))
        get_logger(cfg)("ledger", "-", "migrated", from_version=old, to_version=new, **done)

    @classmethod
    @contextmanager
    def transaction(cls, cfg: Config, *, timeout: float | None = None):
        """Hold the ledger lock across the WHOLE load-mutate-save cycle (AUDIT B4). Acquiring the
        lock here — BEFORE load — closes the lost-update window that the save()-only lock left open
        (two overlapping passes both loaded a stale snapshot, last save() won, the other's updates
        vanished — silently dropping/duplicating real posts under cron). On exit the ledger is saved
        ONCE under the still-held lock. A second live process is excluded for the duration and gets a
        typed LockBusyError (bounded by timeout), never a silent overwrite.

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
            with store.lock(timeout=timeout):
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
            "tag_log": self.tag_log,
            "variant_streaks": self.variant_streaks,
            "batches": {k: v.model_dump() for k, v in self.batches.items()},
            "imported_media": {k: v.model_dump() for k, v in self.imported_media.items()},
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
        """Standalone save (map-media, responder, snapshot, tests); production hot paths use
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

    # ---- ledger-rebuild M4 (MOL-32): pre-wipe snapshot + rollback ---------------------------------
    # A snapshot is a SQLite .backup() of ledger.sqlite, named with a UTC timestamp under 00_control
    # (any snapshot in 00_control stays LOADABLE).
    @classmethod
    def snapshot(cls, cfg: Config, *, now: datetime | None = None) -> Path:
        """Write a timestamped SQLite backup of the live ledger to 00_control and RETURN its path. Taken
        under the ledger lock. A missing ledger.sqlite first materializes an empty ledger so the snapshot
        is always loadable."""
        now = now or datetime.now(UTC)
        store = SqliteLedgerStore(cfg)
        if store.read_raw() is None:
            cls.load(cfg, store=store).save()  # materialize an empty (but valid) ledger to snapshot
        dest = _snapshot_dest(cfg, now)  # MOL-75: structurally-unique dest (timestamp + token)
        with store.lock():
            store.snapshot(dest)
        _snapshot_copy_control_files(cfg, dest)
        return dest

    @classmethod
    def restore_snapshot(cls, cfg: Config, snapshot_path: Path | str, *, timeout: float | None = None) -> None:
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
            with store.lock(timeout=timeout):  # serialize with Ledger.transaction (RC-5)
                store.write_raw(doc)
        else:
            with _file_lock(
                cfg.lock_path, timeout=timeout
            ):  # INV-07: fcntl domain shared — writers nest _file_lock inside store.lock()
                store.restore(src)
        cls.migrate(cfg)
        _snapshot_restore_control_files(cfg, src)

    # ---- idempotent adds (by id) ----
    def add_source(self, s: Source) -> None:
        self.sources.setdefault(s.id, s)

    def add_moment(self, m: Moment) -> None:
        self.moments.setdefault(m.id, m)

    def add_clip(self, c: Clip) -> None:
        self.clips.setdefault(c.id, c)

    def add_post(self, p: Post) -> None:
        self.posts.setdefault(p.id, p)

    def add_imported_media(self, im: ImportedMedia) -> None:
        self.imported_media[im.media_id] = (
            im  # ledger-rebuild: UPSERT by media_id — a live re-pull carries fresher metrics that WIN (latest snapshot)
        )

    def get_imported_media(self, media_id: str):
        return self.imported_media.get(media_id)

    # ---- typed state setters (FIX F65 — no cross-unit scan) ----
    # ECC fix #10: immutable update (model_copy + dict reassignment) instead of in-place `.state =`.
    # Aligns with the project's immutable-data rule and is safe if a model is ever frozen; the dict
    # reassignment makes the new object the one every later reader (and serialization) sees.
    # MOL-779: optional error_reason= writes a state and its reason in one step. Kw-only + _UNSET so a bare set_*_state(id, st) leaves error_reason untouched; pass
    # error_reason=None to clear. MOL-781: set_post_state also carries error_kind=, and a reason written without one clears it.
    def set_source_state(self, uid: str, st: SourceState, *, error_reason=_UNSET) -> None:
        upd: dict = {"state": st}
        if error_reason is not _UNSET:
            upd["error_reason"] = error_reason
        self.sources[uid] = self.sources[uid].model_copy(update=upd)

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

    # M4 'account index': account-keyed accessors — the per-account direct-lookup API (a scan today; the ledger
    # is small enough that an indexed cache would be speculative, so these stay simple scans with a clean name).
    def posts_of_account(self, handle: str) -> list[Post]:
        return [p for p in self.posts.values() if p.account == handle]

    def review_posts(self) -> list[Post]:
        """The ONE definition of "needs the operator": an awaiting_approval post whose lineage is still live
        (`can_promote`). No other condition. Every operator-facing surface consumes this — a raw
        `state is awaiting_approval` tally answers a DIFFERENT question (a state census, not a worklist) and
        counts posts stranded under a retired moment. Pure, lock-free."""
        return [p for p in self.posts.values() if p.state is PostState.awaiting_approval and self.can_promote(p)]

    def attention_counts(self) -> dict[str, int]:
        """The operator worklist sized two ways over that ONE predicate: `posts` = actionable posts, `moments`
        = distinct non-held parent CLIPS. A clip fans out to many per-account surface posts, so counting posts
        overstates the worklist (the 'Home 57 vs Review 17' bug) — the worklist is clips. `held`/`prepared` are
        review-CARD buckets, not ledger facts: `views_review.review_counts(cards)` owns those. Pure, lock-free."""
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
        existing = {m.id: self.is_retired_moment(m.id) for m in self.moments_of(source_id)}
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
            self.moments[mid] = m
        return {
            "new": len(set(keep) - set(existing)),
            "kept": sum(not retired for retired in existing.values()) - len(gone),
            "dropped": len(gone),
            "waiting": sum(gone.values()),
        }

    # Clip states that mean "live on the platform / carries the performance record" — these are NEVER
    # cascade-deleted (deleting them would orphan a live post: untrackable by track, unreclaimable by
    # gc, and destroys the lift signal), and a moment that has one stays in use whatever a new pick says.
    _LIVE_CLIP_STATES = (ClipState.published, ClipState.analyzed)
    # MOL-802: the POST-side halves of that rule are DEFINED beside PostState (models.py), which owns the
    # partitions of its own enum and carries the exhaustiveness test that fails when a new member is left
    # unclassified. These are re-exports of the same objects, not copies, so `Ledger._LIVE_POST_STATES` —
    # read by cli/pipeline/stranded_posts and four pin tests — keeps resolving and keeps its membership,
    # its tuple type and its order. Read the rationale for each set at its definition.
    _LIVE_POST_STATES = _MODELS_LIVE_POST_STATES
    _PROTECTED_POST_STATES = _MODELS_PROTECTED_POST_STATES
    # The protected posts that have NEVER touched a platform: no remote object, no lift record, nothing for the
    # preserve rule to protect. They are protected from DELETION (the operator's un-reviewed work is not thrown
    # away) but they must not stay ACTIONABLE under a moment the pipeline has retired — left `awaiting_approval`
    # they are invisible to review_buckets yet still swept by approve_account/approve_batch (which read
    # led.posts directly) and then published. Preserve-and-retire carries DOWN to these; the live/ambiguous
    # states in _LIVE_POST_STATES keep their state, because that record is the whole reason preserve exists.
    _UNSHIPPED_POST_STATES = (PostState.awaiting_approval, PostState.queued)

    def _delete_moment_cascade(self, moment_id: str) -> int | None:
        """Drop a moment that a new pick left out, and return how many posts leave Review with it. A moment with an approved
        or sent post is not dropped (None). A post that waits, or was retired, keeps its row, its clip and its state: the
        moment retires over it, and `is_suppressed` derives the rest. Everything else is deleted, and a clip's file goes
        with its row, because no later sweep finds a file without one."""
        clips = self.clips_of(moment_id)
        posts = [p for c in clips for p in self.posts_of(c.id)]
        if any(p.state in self._LIVE_POST_STATES or p.state is PostState.queued for p in posts) or any(
            c.state in self._LIVE_CLIP_STATES for c in clips
        ):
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
                clip_live = c.state in self._LIVE_CLIP_STATES
                for p in self.posts_of(c.id):
                    if clip_live or p.state in self._PROTECTED_POST_STATES:
                        survived = True
                if clip_live:
                    survived = True
                elif not any(p.state in self._PROTECTED_POST_STATES for p in self.posts_of(c.id)):
                    clips_deleted += 1
                else:
                    survived = True
            if survived:
                retire_moments += 1
            else:
                delete_moments += 1
                delete_clips += clips_deleted
        return {"delete_moments": delete_moments, "delete_clips": delete_clips, "retire_moments": retire_moments}

    def is_retired_moment(self, moment_id: str) -> bool:
        m = self.moments.get(moment_id)
        return bool(m and m.state is MomentState.retired)

    # ---- M1 (structural-hooks): asset memory — retire-with-cascade + disk<->ledger rebuild ----
    def retire_source(self, source_id: str) -> None:
        """Whole-source lifecycle retirement via empty keep-set cascade (MOL-809 KEEP BOTH).

        Cascade-drops this source's moments/clips via `reconcile_moments(source_id, {})`. A live or
        protected descendant (`_LIVE_CLIP_STATES` / `_PROTECTED_POST_STATES`) is preserved, NEVER
        deleted — the performance record survives. Then marks the source `retired`, which takes every
        clip that is left out of use with it (`is_suppressed`). The source
        FILE is LEFT on disk (a live post's media_url may point at it); `rebuild_catalog` will not
        re-add it (retired row blocks resurrection). Unprotected clip media still rides
        `_deferred_unlinks` (MOL-77: a row-less `.mp4` is unreachable by `cmd_gc`).

        Scoped peer — `fanops purge` / `ledger_wipe.execute_purge` (MOL-758): day+origin
        facet-scoped irreversible delete with preview / snapshot / confirm / audit and media via the
        same deferred-unlink drain. Sub-source granularity for amplify-burst cleanup.

        Both channels stay. Do NOT make this method delegate to `execute_purge` / `execute_wipe`:
        those open their own `Ledger.transaction`; this runs inside the caller's open transaction;
        granularity differs (whole source vs day×origin facets). CLI retire-source safety
        (preview / snapshot / confirm / audit) already lives on the CLI caller (MOL-842) — not here.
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

    def rebuild_catalog(self, cfg: Config) -> None:
        # Reconcile the on-disk sources dir against the ledger: an orphaned source file (a src_*.<ext>
        # with no ledger row) is surfaced as a `discovered` source — INERT to clip-production until an
        # operator confirms it; a `retired` source is never resurrected; a ledger source whose file is
        # missing is never dropped. Idempotent. Iterates the DIR (not self.sources) -> no mutate-in-iter.
        # WIPE-SAFETY INVARIANT (content-lifecycle Phase 1): ADDS orphans only — NEVER retires a missing-file
        # source (retire_source is the explicit operator path). A future "warn on missing file" must LOG, never
        # retire. Locked by test_rebuild_idempotent_and_keeps_missing_file_sources.
        from fanops.media_probe import MEDIA_EXT  # local import: breaks ledger↔ingest cycle
        from fanops.timeutil import iso_z  # local: keep the timeutil dep cycle-safe

        if not cfg.sources.exists():
            return
        for f in sorted(cfg.sources.iterdir()):
            if not f.is_file() or f.suffix.lower() not in MEDIA_EXT or not _SID_RE.match(f.stem):
                continue  # junk / non-source-named file -> ignore
            if f.stem not in self.sources:  # orphan on disk -> surface as discovered (inert)
                self.sources[f.stem] = Source(
                    id=f.stem,
                    state=SourceState.discovered,
                    source_path=str(f),
                    created_at=iso_z(datetime.fromtimestamp(f.stat().st_mtime, tz=UTC)),
                )

    # ---- Account-First Studio: batch ops (named, account-targeted ingest groups; caller holds the transaction) ----
    def add_batch(self, b: Batch) -> None:
        self.batches.setdefault(b.id, b)  # idempotent by content-addressed id (re-submit dedup)

    def get_batch(self, bid: str) -> Batch | None:
        return self.batches.get(bid)

    def batches_for_account(self, handle: str) -> list[Batch]:
        return [b for b in self.batches.values() if not b.target_accounts or handle in b.target_accounts]


def main(argv: list[str]) -> int:
    """`python -m fanops.ledger migrate`: how the keeper has the deployed code migrate the ledger, and the tag files
    beside it, while it still has the previous code in memory itself."""
    from fanops.hashtag_refresh import ask_unsourced_again
    from fanops.source_tags_sidecar import convert_locks

    if argv != ["migrate"]:
        raise SystemExit("usage: python -m fanops.ledger migrate")
    cfg = Config()
    Ledger.migrate(cfg)
    convert_locks(cfg)
    ask_unsourced_again(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
