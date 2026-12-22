"""The ledger's SQLite store (WAL): one table per map, holding each row's JSON.

`PRAGMA user_version` is the version of this layout; `_STORE_MIGRATIONS` moves a file to the current one when it is opened.
The shape of the rows is versioned separately, by `ledger.SCHEMA_VERSION`."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from fanops.config import Config
from fanops.errors import ControlFileError, LockBusyError
from fanops.log import get_logger

_DEFAULT_LOCK_TIMEOUT = 30.0
# The ledger's top-level maps (`Ledger._to_doc`), each its own table.
_MAP_NAMES = (
    "sources",
    "moments",
    "clips",
    "posts",
    "tag_log",
    "variant_streaks",
    "stitch_plans",
    "batches",
    "renders",
    "imported_media",
)
# Fields worth querying. Generated from the payload, so they cannot drift from it.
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


def _store_v1(conn: sqlite3.Connection) -> None:
    """One table per map. `ledger_rows`, the single table they replace, becomes a read-only view over them: a process on
    the old code still reads through it, and its write fails instead of being lost."""
    conn.execute("CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for name in _MAP_NAMES:
        columns = "".join(
            f", {c} TEXT GENERATED ALWAYS AS (json_extract(payload, '$.{c}')) VIRTUAL" for c in _COLUMNS.get(name, ())
        )
        conn.execute(f"CREATE TABLE {name} (id TEXT PRIMARY KEY, payload TEXT NOT NULL{columns})")
    for table, columns in _INDEXES:
        conn.execute(f"CREATE INDEX {table}_{columns.replace(', ', '_')} ON {table}({columns})")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_rows'").fetchone():
        held = dict(conn.execute("SELECT map_name, COUNT(*) FROM ledger_rows GROUP BY map_name"))
        for name in _MAP_NAMES:
            conn.execute(
                f"INSERT INTO {name}(id, payload) SELECT row_id, payload FROM ledger_rows WHERE map_name=?", (name,)
            )
        copied = {name: n for name in _MAP_NAMES if (n := _count(conn, name))}
        if copied != held:
            raise ControlFileError(f"ledger layout v1: copied {copied}, but the ledger holds {held}")
        conn.execute("DROP TABLE ledger_rows")
    rows = " UNION ALL ".join(f"SELECT '{name}' AS map_name, id AS row_id, payload FROM {name}" for name in _MAP_NAMES)
    conn.execute(f"CREATE VIEW ledger_rows AS {rows}")


_STORE_MIGRATIONS: list[tuple[int, Callable[[sqlite3.Connection], None]]] = [(1, _store_v1)]


def _count(conn: sqlite3.Connection, name: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]


def _pending(conn: sqlite3.Connection) -> list[tuple[int, Callable[[sqlite3.Connection], None]]]:
    have, latest = conn.execute("PRAGMA user_version").fetchone()[0], _STORE_MIGRATIONS[-1][0]
    if have > latest:
        raise ControlFileError(
            f"ledger.sqlite has layout v{have}, but this fanops knows only up to v{latest}. Upgrade."
        )
    return [(version, step) for version, step in _STORE_MIGRATIONS if version > have]


def _apply_pending(conn: sqlite3.Connection) -> None:
    """Bring an open store to the current layout, inside the caller's transaction."""
    for version, step in _pending(conn):
        step(conn)
        conn.execute(f"PRAGMA user_version = {version}")


class SqliteLedgerStore:
    """SQLite/WAL persistence implementing LedgerStore."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.db_path = cfg.ledger_path
        self._conn: sqlite3.Connection | None = None

    def _open(self, *, timeout: float | None = None, locked: bool = False) -> sqlite3.Connection:
        """`locked`: the caller holds the ledger's file lock. It is not re-entrant, so it must not be taken again."""
        from fanops.ledger import _file_lock  # deferred: ledger imports this module at load

        tout = timeout if timeout is not None else _DEFAULT_LOCK_TIMEOUT
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=tout)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        if _pending(conn):
            with contextlib.nullcontext() if locked else _file_lock(self.cfg.lock_path, timeout=tout):
                self._migrate(conn)
        return conn

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Back up a file that holds anything, then apply the pending steps in one transaction. Under the file lock."""
        pending = _pending(conn)
        if not pending:
            return  # another process did it while this one waited for the lock
        have = conn.execute("PRAGMA user_version").fetchone()[0]
        backup = None
        if conn.execute("SELECT 1 FROM sqlite_master").fetchone():
            backup = self.db_path.with_name(f"ledger.pre-store-v{pending[0][0]}.sqlite")
            try:
                os.close(os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError as err:
                raise ControlFileError(
                    f"{backup} already exists, so an earlier ledger migration did not finish. The ledger is unchanged. "
                    "Move that file aside and run the command again."
                ) from err
        try:
            if backup:
                conn.execute("VACUUM INTO ?", (str(backup),))  # before BEGIN: SQLite refuses it inside a transaction
                with backup.open("rb") as f:
                    os.fsync(f.fileno())
            conn.execute("BEGIN IMMEDIATE")
            _apply_pending(conn)
            conn.commit()
        except Exception:  # boundary: roll back, then re-raise
            conn.rollback()
            if backup:
                backup.unlink()  # the ledger is as it was; a kept copy would refuse the next attempt
            raise
        if backup:
            rows = sum(_count(conn, name) for name in _MAP_NAMES)
            get_logger(self.cfg)(
                "ledger", "-", "store_migrated", from_version=have, to_version=pending[-1][0], rows=rows, backup=backup
            )

    def read_raw(self) -> dict | None:
        """The LIVE ledger. RAISES sqlite3.DatabaseError on a corrupt db so Ledger.load wraps it as a
        ControlFileError — a corrupt live ledger MUST surface, never read silently as an empty one."""
        if not self.db_path.exists():
            return None
        conn = self._open()
        try:
            return self._read_doc(conn)
        finally:
            conn.close()

    def read_raw_from(self, db_path: Path) -> dict | None:
        """Read a ledger doc from an ARBITRARY sqlite file — a snapshot of any layout, or a readability PROBE of the
        live db. The file is not touched: a copy in memory is brought to the current layout and read.
        Unlike read_raw this returns None (never raises) on a missing / corrupt / non-ledger file, so
        restore_snapshot can choose between an in-place serialized restore and the whole-file fallback."""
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

    def _read_doc(self, conn: sqlite3.Connection) -> dict | None:
        row = conn.execute("SELECT value FROM ledger_meta WHERE key='schema_version'").fetchone()
        if row is None:
            return None
        doc: dict = {"schema_version": int(row[0])}
        for name in _MAP_NAMES:
            doc[name] = {
                rid: json.loads(payload) for rid, payload in conn.execute(f"SELECT id, payload FROM {name} ORDER BY id")
            }
        return doc

    def write_raw(self, doc: dict) -> None:
        """Make the store hold exactly `doc`, writing only the rows that differ."""
        own = self._conn is None
        conn = self._conn or self._open()
        try:
            if own:
                conn.execute("BEGIN IMMEDIATE")
            for name in _MAP_NAMES:
                held = dict(conn.execute(f"SELECT id, payload FROM {name}"))
                rows = {
                    str(rid): json.dumps(val, separators=(",", ":"), default=str)
                    for rid, val in (doc.get(name) or {}).items()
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
                with contextlib.suppress(sqlite3.OperationalError):
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.close()
        with contextlib.suppress(OSError):
            os.chmod(self.db_path, 0o600)

    @contextmanager
    def lock(self, timeout: float | None = None):
        if self._conn is not None:
            raise RuntimeError("SqliteLedgerStore.lock() nested on same instance")
        tout = timeout if timeout is not None else _DEFAULT_LOCK_TIMEOUT
        from fanops.ledger import _file_lock  # deferred: ledger imports this module at load

        with _file_lock(self.cfg.lock_path, timeout=tout):  # INV-07: fcntl before BEGIN IMMEDIATE
            self._conn = self._open(timeout=tout, locked=True)
            try:
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as err:
                    raise LockBusyError(
                        f"ledger lock busy > {tout}s (another fanops process is writing): {self.db_path}"
                    ) from err
                yield
                self._conn.commit()
                with contextlib.suppress(sqlite3.OperationalError):
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:  # boundary: roll back, then re-raise
                self._conn.rollback()
                raise
            finally:
                conn, self._conn = self._conn, None
                conn.close()

    def snapshot(self, dest: Path) -> None:
        if dest.exists():
            raise ControlFileError(f"ledger snapshot already exists: {dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        own = self._conn is None
        conn = self._conn or self._open()
        relock = not own
        try:
            if relock:
                conn.commit()  # backup needs a quiesced txn (uncommitted write-txn deadlocks backup)
            dest_conn = sqlite3.connect(dest)
            try:
                conn.backup(dest_conn)
            finally:
                dest_conn.close()
            if relock:
                conn.execute("BEGIN IMMEDIATE")
        finally:
            if own:
                conn.close()

    def restore(self, src: Path) -> None:
        if not src.exists():
            raise ControlFileError(f"ledger snapshot not found: {src}")
        relock = self._conn is not None
        if relock:
            self._conn.commit()
            self._conn.close()
            self._conn = None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.db_path.with_suffix(".sqlite.tmp")
        if tmp.exists():
            tmp.unlink()
        src_conn = sqlite3.connect(str(src))
        dst_conn = sqlite3.connect(str(tmp))
        try:
            src_conn.backup(dst_conn)
            _apply_pending(dst_conn)  # before the swap: `src` is its own backup, so none is made
            dst_conn.commit()
        finally:
            src_conn.close()
            dst_conn.close()
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = self.db_path.with_name(self.db_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.replace(str(tmp), str(self.db_path))
        if relock:
            self._conn = self._open(locked=True)
            self._conn.execute("BEGIN IMMEDIATE")
