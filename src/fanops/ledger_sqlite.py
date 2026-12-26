"""The ledger's SQLite store (WAL): one table per map, holding each row's JSON, and how many followers each account had.

The path of a video or a clip is stored relative to the data folder, so the folder can move. Every reader gets it whole.

`PRAGMA user_version` is the version of this layout, `ledger.SCHEMA_VERSION` that of the rows. Together they are the file's
version, such as 2.17. Only `Ledger.migrate` moves a file to this code's version; opening one of another version is refused."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from fanops.config import Config
from fanops.controlio import file_lock
from fanops.errors import ControlFileError, LockBusyError
from fanops.log import get_logger
from fanops.shapes import Object, as_object

# The ledger's top-level maps (`Ledger._to_doc`), each its own table.
_MAP_NAMES = ("sources", "moments", "clips", "posts", "batches")
_PATHS = {"sources": "source_path", "clips": "path"}  # the field of a map that names a file in the data folder
# Fields worth querying, as the first layout has them. Generated from the payload, so they cannot drift from it.
_COLUMNS = {
    "moments": ("parent_id", "state"),
    "clips": ("parent_id", "state"),
    "posts": ("parent_id", "state", "account", "platform", "scheduled_time"),
}
_INDEXES = (
    ("posts", "state"),
    ("posts", "account, scheduled_time"),
    ("moments", "parent_id"),
    ("clips", "parent_id"),
    ("posts", "parent_id"),
)


# A post whose line is in use, with its clip and moment: `Ledger.can_promote`, said in SQL.
_IN_USE = """posts p
    JOIN clips c ON c.id = p.parent_id AND c.state != 'retired'
    JOIN moments m ON m.id = c.parent_id AND m.state != 'retired'
        AND m.parent_id NOT IN (SELECT id FROM sources WHERE state = 'retired')"""


class Waiting(NamedTuple):
    """A post that Review shows."""

    account: str
    batch: str | None
    video: str
    clip: str


class Counts(NamedTuple):
    """How much the ledger holds (`Ledger.counts`)."""

    videos: int
    clips: int
    posts: Counter[str]  # by state
    waiting: list[Waiting]
    stopped: list[str]  # the videos in `error`, or without one moment
    refused: Counter[tuple[str, str]]  # the queued posts that a refused login keeps, by account and what it was told


def _generated(column: str) -> str:
    return f"{column} TEXT GENERATED ALWAYS AS (json_extract(payload, '$.{column}')) VIRTUAL"


def _store_v1(conn: sqlite3.Connection) -> None:
    """One table per map."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_rows'").fetchone():
        raise too_old("its layout")
    conn.execute("CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for name in _MAP_NAMES:
        columns = "".join(f", {_generated(c)}" for c in _COLUMNS.get(name, ()))
        conn.execute(f"CREATE TABLE {name} (id TEXT PRIMARY KEY, payload TEXT NOT NULL{columns})")
    for table, columns in _INDEXES:
        conn.execute(f"CREATE INDEX {table}_{columns.replace(', ', '_')} ON {table}({columns})")


def _store_v2(conn: sqlite3.Connection) -> None:
    """The view of the first layout and the five tables that nothing reads any more go."""
    conn.execute("DROP VIEW IF EXISTS ledger_rows")
    for name in ("tag_log", "variant_streaks", "stitch_plans", "renders", "imported_media"):
        conn.execute(f"DROP TABLE IF EXISTS {name}")


def _store_v3(conn: sqlite3.Connection) -> None:
    """The columns that `counts` asks for besides the first ones."""
    for name, columns in {
        "sources": ("state",),
        "clips": ("held",),
        "posts": ("batch_id", "error_kind", "error_reason"),
    }.items():
        for column in columns:
            conn.execute(f"ALTER TABLE {name} ADD COLUMN {_generated(column)}")
    conn.execute("CREATE INDEX sources_state ON sources(state)")  # a video's row is long: its transcript is in it


def _store_v4(conn: sqlite3.Connection) -> None:
    """How many followers each account had, a row for every day on which they were counted."""
    conn.execute(
        "CREATE TABLE followers (account TEXT, day TEXT, count INTEGER NOT NULL, PRIMARY KEY (account, day)) WITHOUT ROWID"
    )


_STORE_MIGRATIONS: list[tuple[int, Callable[[sqlite3.Connection], None]]] = [
    (1, _store_v1),
    (2, _store_v2),
    (3, _store_v3),
    (4, _store_v4),
]
LAYOUT_VERSION = _STORE_MIGRATIONS[-1][0]


def _count(conn: sqlite3.Connection, name: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]


def _rows_per_table(conn: sqlite3.Connection) -> str:
    """`clips 10, posts 20`, for the tables of whatever layout the file has. An empty table is left out."""
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name != 'ledger_meta' ORDER BY name")
    return ", ".join(f"{name} {n}" for (name,) in tables.fetchall() if (n := _count(conn, name))) or "no rows"


def behind(have: str, need: str) -> ControlFileError:
    """An older file is refused, not converted on the way: code from an unfinished branch would convert the live one."""
    return ControlFileError(
        f"ledger.sqlite has {have} and this code needs {need}. The keeper migrates the ledger when it deploys. By hand: "
        + shlex.join([sys.executable, "-m", "fanops.ledger", "migrate"])
    )


def too_old(what: str) -> ControlFileError:
    return ControlFileError(
        f"{what} is older than this fanops can read. The fanops that wrote the ledger can restore it"
    )


def _pending(conn: sqlite3.Connection) -> list[tuple[int, Callable[[sqlite3.Connection], None]]]:
    have = conn.execute("PRAGMA user_version").fetchone()[0]
    if have > LAYOUT_VERSION:
        raise ControlFileError(
            f"ledger.sqlite has layout v{have}, but this fanops knows only up to v{LAYOUT_VERSION}. Upgrade."
        )
    return [(version, step) for version, step in _STORE_MIGRATIONS if version > have]


def _apply_pending(conn: sqlite3.Connection) -> None:
    """Bring an open store to the current layout, inside the caller's transaction."""
    for version, step in _pending(conn):
        step(conn)
        conn.execute(f"PRAGMA user_version = {version}")


class SqliteLedgerStore:
    """The ledger file. Its lock lets one process write at a time."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.db_path = cfg.ledger_path
        self._conn: sqlite3.Connection | None = None

    def exists(self) -> bool:
        """False in a new installation. A folder that still holds other files of a ledger has lost it, and is refused: an
        empty ledger in its place would forget every post. An empty file, which any program that opens the path leaves
        there, is no ledger. The lock and SQLite's journal come before the first one, so they prove nothing."""
        if self.db_path.exists() and self.db_path.stat().st_size:
            return True
        folder = self.db_path.parent
        first = {"ledger.sqlite", "ledger.sqlite-journal", "ledger.lock"}
        if first.issuperset(p.name for p in folder.glob("ledger.*")):
            return False
        copy = self._newest_copy()
        get_logger(self.cfg)("ledger", "-", "missing", level="error", copy=copy.name if copy else "none")
        if copy:
            day = datetime.fromtimestamp(copy.stat().st_mtime, tz=UTC).date()
            command = shlex.join([str(Path(sys.executable).with_name("fanops")), "restore", str(copy)])
            way_back = f"The newest copy is {copy.name}, from {day}. To bring it back: {command}"
        else:
            way_back = (
                "No copy of it is there. To start with an empty one, move the other ledger.* files out of the folder"
            )
        raise ControlFileError(f"ledger.sqlite is missing from {folder}, which has held a ledger. {way_back}")

    def _newest_copy(self) -> Path | None:
        """The youngest file beside the ledger that `fanops restore` can read. One from newer code is passed over."""
        copies = self.db_path.parent.glob("ledger.*.sqlite")
        for path in sorted(copies, key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                if self.read_raw_from(path) is not None:
                    return path
            except ControlFileError as e:
                get_logger(self.cfg)("ledger", "-", "copy_passed_over", level="warning", copy=path.name, err=str(e))
        return None

    def _open(self, *, migrating: bool = False) -> sqlite3.Connection:
        """Open the file, and lay out a new one. An older layout is refused to everyone but `Ledger.migrate`."""
        self.exists()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.db_path.exists():
            self.db_path.touch(mode=0o600)  # owner-only from the start, and its journal takes after it
        conn = sqlite3.connect(self.db_path, timeout=self.cfg.lock_wait_s)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        if _pending(conn) and not migrating:
            if conn.execute("SELECT 1 FROM sqlite_master").fetchone():
                have = conn.execute("PRAGMA user_version").fetchone()[0]
                conn.close()
                raise behind(f"layout v{have}", f"v{LAYOUT_VERSION}")
            conn.execute("BEGIN IMMEDIATE")
            _apply_pending(conn)  # looks again: another process may have been first
            conn.commit()
        return conn

    def version(self) -> tuple[int, int]:
        """(layout, rows) of the file, whatever they are. Rows 0: it holds no ledger yet."""
        with contextlib.closing(sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)) as conn:
            layout = conn.execute("PRAGMA user_version").fetchone()[0]
            meta = conn.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_meta'").fetchone()
            rows = conn.execute("SELECT value FROM ledger_meta WHERE key='schema_version'").fetchone() if meta else None
        return layout, int(rows[0]) if rows else 0

    def migrate(self, upgrade: Callable[[Object], Object], copy: Path) -> dict[str, str]:
        """Bring the open file to this code's layout and its rows through `upgrade`, after writing `copy`. Under `lock`, whose
        transaction it uses: a step that fails leaves the file as it was, and no copy. Returns what the log line says."""
        conn = self._conn
        if conn is None:
            raise RuntimeError("SqliteLedgerStore.migrate() outside of lock()")
        before = _rows_per_table(conn)
        self.snapshot(copy)
        try:
            _apply_pending(conn)
            if (doc := self._read_doc(conn)) is not None:
                self.write_raw(upgrade(doc))
        except Exception:  # boundary: drop the copy, then re-raise
            copy.unlink()
            raise
        return {"rows_before": before, "rows_after": _rows_per_table(conn), "copy": copy.name}

    def read_raw(self) -> Object | None:
        """The LIVE ledger. RAISES sqlite3.DatabaseError on a corrupt db so Ledger.load wraps it as a
        ControlFileError — a corrupt live ledger MUST surface, never read silently as an empty one."""
        if not self.exists():
            return None
        conn = self._open()
        try:
            return self._read_doc(conn)
        finally:
            conn.close()

    def counts(self) -> Counts:
        if not self.exists():
            return Counts(0, 0, Counter(), [], [], Counter())
        with contextlib.closing(self._open()) as conn:
            waiting = conn.execute(
                f"SELECT p.account, p.batch_id, m.parent_id, c.id FROM {_IN_USE} "
                "WHERE p.state = 'awaiting_approval' AND c.held = 0"
            )
            stopped = conn.execute("SELECT id FROM sources WHERE state IN ('error', 'moments_empty') ORDER BY id")
            refused = conn.execute(
                f"SELECT p.account, p.error_reason, COUNT(*) FROM {_IN_USE} "
                "WHERE p.state = 'queued' AND p.error_kind = 'auth' GROUP BY 1, 2"
            )
            return Counts(
                videos=_count(conn, "sources"),
                clips=_count(conn, "clips"),
                posts=Counter(dict(conn.execute("SELECT state, COUNT(*) FROM posts GROUP BY state").fetchall())),
                waiting=[Waiting(*row) for row in waiting],
                stopped=[video for (video,) in stopped],
                refused=Counter({(account, said): n for account, said, n in refused}),
            )

    def followers(self) -> list[tuple[str, str, int]]:
        """(account, day, count), by account, the oldest day first."""
        if not self.exists():
            return []
        with contextlib.closing(self._open()) as conn:
            return conn.execute("SELECT account, day, count FROM followers ORDER BY account, day").fetchall()

    def add_followers(self, counts: Iterable[tuple[str, str, int]]) -> None:
        """Write down (account, day, count) under `lock`. A second count of a day takes the place of the first."""
        if self._conn is None:
            raise RuntimeError("SqliteLedgerStore.add_followers() outside of lock()")
        self._conn.executemany("INSERT OR REPLACE INTO followers VALUES (?, ?, ?)", counts)

    def read_raw_from(self, db_path: Path) -> Object | None:
        """The rows of a snapshot of any layout. The file is not touched: a copy in memory is brought to the current
        layout and read. None for a file that is missing, corrupt or holds no ledger; a layout from newer code raises."""
        db_path = Path(db_path)
        if not db_path.exists():
            return None
        conn, copy = sqlite3.connect(str(db_path)), sqlite3.connect(":memory:")
        try:
            conn.backup(copy)
            _apply_pending(copy)
            return self._read_doc(copy)
        except sqlite3.DatabaseError:
            return None  # corrupt / not a ledger db -> "unreadable", never a crash
        finally:
            conn.close()
            copy.close()

    def _read_doc(self, conn: sqlite3.Connection) -> Object | None:
        row = conn.execute("SELECT value FROM ledger_meta WHERE key='schema_version'").fetchone()
        if row is None:
            return None
        doc: Object = {"schema_version": int(row[0])}
        for name in _MAP_NAMES:
            doc[name] = {
                rid: json.loads(payload) for rid, payload in conn.execute(f"SELECT id, payload FROM {name} ORDER BY id")
            }
        for name, field in _PATHS.items():
            for row in doc[name].values():
                row[field] = os.path.join(self.cfg.base, row[field])  # one outside the data folder is whole already
        return doc

    def _stored(self, name: str, row: Object) -> Object:
        """A row as the file holds it: its path without the data folder in front."""
        if (field := _PATHS.get(name)) is None:
            return row
        return {**row, field: row[field].removeprefix(f"{self.cfg.base}{os.sep}")}

    def write_raw(self, doc: Object) -> None:
        """Make the store hold exactly `doc`, writing only the rows that differ. A table that `doc` does not name is left
        alone: dropping one is a migration's work, which copies the ledger first."""
        own = self._conn is None
        conn = self._conn or self._open()
        try:
            if own:
                conn.execute("BEGIN IMMEDIATE")
            for name in (n for n in _MAP_NAMES if n in doc):
                held = dict(conn.execute(f"SELECT id, payload FROM {name}"))
                rows = {
                    str(rid): json.dumps(self._stored(name, val), separators=(",", ":"), default=str)
                    for rid, val in as_object(doc[name]).items()
                }
                conn.executemany(f"DELETE FROM {name} WHERE id=?", [(rid,) for rid in held.keys() - rows.keys()])
                conn.executemany(
                    f"INSERT OR REPLACE INTO {name}(id, payload) VALUES(?, ?)",
                    [(rid, payload) for rid, payload in rows.items() if held.get(rid) != payload],
                )
            version = (str(doc["schema_version"]),)
            if conn.execute("SELECT value FROM ledger_meta WHERE key='schema_version'").fetchone() != version:
                conn.execute("INSERT OR REPLACE INTO ledger_meta(key, value) VALUES('schema_version', ?)", version)
            if own:
                conn.commit()
        except Exception:  # boundary: roll back, then re-raise
            if own:
                conn.rollback()
            raise
        finally:
            if own:
                self._checkpoint(conn)
                conn.close()

    def _checkpoint(self, conn: sqlite3.Connection) -> None:
        """Move what is committed from the journal into the file. The rows are safe without it, so it may fail: the next
        write does it."""
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError as e:
            get_logger(self.cfg)("ledger", "-", "checkpoint_failed", level="warning", err=str(e))

    @contextmanager
    def lock(self, *, migrating: bool = False) -> Generator[None]:
        if self._conn is not None:
            raise RuntimeError("SqliteLedgerStore.lock() nested on same instance")
        with file_lock(self.cfg, self.cfg.lock_path):  # and only then SQLite's own, by BEGIN IMMEDIATE
            self._conn = self._open(migrating=migrating)
            try:
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as err:
                    raise LockBusyError(
                        f"ledger lock busy > {self.cfg.lock_wait_s}s (another fanops process is writing): {self.db_path}"
                    ) from err
                yield
                self._conn.commit()
                self._checkpoint(self._conn)
            except Exception:  # boundary: roll back, then re-raise
                self._conn.rollback()
                raise
            finally:
                conn, self._conn = self._conn, None
                conn.close()

    def snapshot(self, dest: Path) -> None:
        """Copy the file to `dest`. The copy gets its name only when it is whole: an interrupted one must not look like the
        newest."""
        if dest.exists():
            raise ControlFileError(f"ledger snapshot already exists: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        own = self._conn is None
        conn = self._conn or self._open()
        relock = not own
        try:
            if relock:
                conn.commit()  # backup needs a quiesced txn (uncommitted write-txn deadlocks backup)
            part = dest.with_name(f"{dest.name}.part")
            part.unlink(missing_ok=True)
            with contextlib.closing(sqlite3.connect(part)) as dest_conn:
                conn.backup(dest_conn)
            part.chmod(0o600)
            os.replace(part, dest)
            if relock:
                conn.execute("BEGIN IMMEDIATE")
        finally:
            if own:
                conn.close()

    def restore(self, src: Path) -> None:
        if not src.exists():
            raise ControlFileError(f"ledger snapshot not found: {src}")
        relock = self._conn is not None
        if self._conn is not None:
            self._conn.commit()
            self._conn.close()
            self._conn = None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.db_path.with_suffix(".sqlite.tmp")
        tmp.unlink(missing_ok=True)
        tmp.touch(mode=0o600)
        src_conn = sqlite3.connect(str(src))
        dst_conn = sqlite3.connect(str(tmp))
        try:
            src_conn.backup(dst_conn)
            _apply_pending(dst_conn)  # before the swap: `src` is its own backup, so none is made
            dst_conn.commit()
        finally:
            src_conn.close()
            dst_conn.close()
        for suffix in ("-wal", "-shm"):
            sidecar = self.db_path.with_name(self.db_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.replace(str(tmp), str(self.db_path))
        if relock:
            self._conn = self._open()
            self._conn.execute("BEGIN IMMEDIATE")
