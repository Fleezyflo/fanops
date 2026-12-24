"""The ledger's storage layout: one table per map, moved there from the single `ledger_rows` table, written by the row."""

import json
import sqlite3
import threading
from pathlib import Path

import pytest

import fanops.ledger_sqlite as ledger_sqlite
from fanops.config import Config
from fanops.errors import ControlFileError, LockBusyError
from fanops.ledger import SCHEMA_VERSION, Ledger, _file_lock
from fanops.ledger_sqlite import SqliteLedgerStore
from tests.test_ledger_sqlite_store import _populated_ledger

# What the code before layout v1 ran on every open.
_V0_OPEN = (
    "CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
    "CREATE TABLE IF NOT EXISTS ledger_rows (map_name TEXT NOT NULL, row_id TEXT NOT NULL,"
    " payload TEXT NOT NULL, PRIMARY KEY (map_name, row_id));"
)


def _rows(doc: dict) -> list[tuple[str, str, str]]:
    return sorted(
        (name, rid, json.dumps(row, separators=(",", ":"), default=str))
        for name in ledger_sqlite._MAP_NAMES
        for rid, row in doc[name].items()
    )


def _write_v0(path, doc: dict, extra: tuple = ()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript("PRAGMA journal_mode=WAL;" + _V0_OPEN)
    conn.execute("INSERT INTO ledger_meta VALUES('schema_version', ?)", (str(doc["schema_version"]),))
    conn.executemany("INSERT INTO ledger_rows VALUES(?, ?, ?)", [*_rows(doc), *extra])
    conn.commit()
    conn.close()


def _query(path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _migrations_logged(cfg: Config) -> list[dict]:
    lines = [json.loads(line) for line in cfg.log_path.read_text().splitlines()] if cfg.log_path.exists() else []
    return [r for r in lines if r["outcome"] == "migrated"]


@pytest.fixture
def doc(tmp_path) -> dict:
    """A ledger with a row in every one of the ten maps."""
    doc = _populated_ledger(Config(root=tmp_path / "source"))._to_doc()
    assert all(doc[name] for name in ledger_sqlite._MAP_NAMES)
    return doc


@pytest.fixture
def writes(monkeypatch) -> list[int]:
    """`total_changes` of each connection to the live ledger, noted as it closes: the rows it wrote."""
    counted = []

    class Counting(sqlite3.Connection):
        def close(self):
            if self.live:
                counted.append(self.total_changes)
            super().close()

    def connect(target, **kwargs):
        conn = real(target, factory=Counting, **kwargs)
        conn.live = Path(target).name == "ledger.sqlite"
        return conn

    real = sqlite3.connect
    monkeypatch.setattr(ledger_sqlite.sqlite3, "connect", connect)
    return counted


def test_a_v0_ledger_moves_to_one_table_per_map(tmp_path, doc):
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc)
    with pytest.raises(ControlFileError, match=r"layout v0 .* -m fanops\.ledger migrate"):
        Ledger.load(cfg)
    Ledger.migrate(cfg)
    assert Ledger.load(cfg)._to_doc() == doc
    assert _query(cfg.ledger_path, "PRAGMA user_version") == [(1,)]
    (copy,) = cfg.control.glob("ledger.snapshot.*")
    assert sorted(_query(copy, "SELECT * FROM ledger_rows")) == _rows(doc)
    assert (_query(copy, "PRAGMA user_version"), oct(copy.stat().st_mode & 0o777)) == ([(0,)], "0o600")
    (line,) = _migrations_logged(cfg)
    assert (line["from_version"], line["to_version"], line["copy"]) == (
        f"0.{SCHEMA_VERSION}",
        f"1.{SCHEMA_VERSION}",
        copy.name,
    )
    assert line["rows_before"] == "ledger_rows 10" and line["rows_after"].count(" 1") == 10


def test_a_process_on_the_old_code_reads_a_moved_ledger_and_cannot_write_it(tmp_path, doc):
    """During a deploy the previous code still runs for some minutes. It must read the real rows, and a write must fail
    rather than land in a table nothing reads."""
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc)
    Ledger.migrate(cfg)
    conn = sqlite3.connect(cfg.ledger_path)
    conn.executescript(_V0_OPEN)
    assert sorted(conn.execute("SELECT map_name, row_id, payload FROM ledger_rows")) == _rows(doc)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM ledger_meta")
    with pytest.raises(sqlite3.OperationalError, match="it is a view"):
        conn.execute("DELETE FROM ledger_rows")
    conn.rollback()
    conn.close()
    assert Ledger.load(cfg)._to_doc() == doc


def test_reopening_a_moved_ledger_changes_nothing(tmp_path, doc, writes):
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc)
    Ledger.migrate(cfg)
    layout = _query(cfg.ledger_path, "PRAGMA schema_version")
    writes.clear()
    assert Ledger.load(cfg)._to_doc() == doc
    with Ledger.transaction(cfg):
        pass
    assert set(writes) == {0}
    assert _query(cfg.ledger_path, "PRAGMA schema_version") == layout
    assert len(_migrations_logged(cfg)) == 1


def test_a_new_ledger_starts_on_the_current_layout_with_no_backup(tmp_path):
    cfg = Config(root=tmp_path)
    Ledger.load(cfg).save()
    assert _query(cfg.ledger_path, "PRAGMA user_version") == [(1,)]
    assert not list(cfg.control.glob("ledger.snapshot.*")) and _migrations_logged(cfg) == []


def test_a_row_the_move_would_drop_stops_it(tmp_path, doc):
    """Every row must land in a table. A map this code does not know means one would not."""
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc, extra=(("unknown_map", "u1", "{}"),))
    for _ in range(2):  # the second attempt meets the same error, and nothing the first one left
        with pytest.raises(ControlFileError, match="unknown_map"):
            Ledger.migrate(cfg)
    assert not list(cfg.control.glob("ledger.snapshot.*"))
    assert len(_query(cfg.ledger_path, "SELECT * FROM ledger_rows")) == 11
    assert _query(cfg.ledger_path, "SELECT type FROM sqlite_master WHERE name='ledger_rows'") == [("table",)]


def test_without_a_copy_nothing_is_migrated(tmp_path, doc):
    """The copy cannot be written. The ledger stays as it is, and a half-written copy never carries a snapshot's name."""
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc)
    with SqliteLedgerStore(cfg).lock(migrating=True):
        pass  # leaves the lock file, which a folder that refuses new files must already hold
    cfg.control.chmod(0o500)
    try:
        with pytest.raises((ControlFileError, sqlite3.OperationalError)):
            Ledger.migrate(cfg)
    finally:
        cfg.control.chmod(0o700)
    assert _query(cfg.ledger_path, "PRAGMA user_version") == [(0,)] and not list(cfg.control.glob("ledger.snapshot.*"))
    Ledger.migrate(cfg)
    assert Ledger.load(cfg)._to_doc() == doc


def test_a_newer_layout_is_refused(tmp_path, doc):
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc)
    _query(cfg.ledger_path, "PRAGMA user_version = 2")
    with pytest.raises(ControlFileError, match="layout v2"):
        Ledger.load(cfg)


def test_the_move_waits_for_the_ledger_lock(tmp_path, doc, monkeypatch):
    monkeypatch.setattr(ledger_sqlite, "_DEFAULT_LOCK_TIMEOUT", 0.3)
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc)
    held, release = threading.Event(), threading.Event()

    def writer():
        with _file_lock(cfg.lock_path):
            held.set()
            release.wait(5)

    t = threading.Thread(target=writer)
    t.start()
    assert held.wait(5)
    with pytest.raises(LockBusyError):
        Ledger.migrate(cfg)
    release.set()
    t.join(5)
    Ledger.migrate(cfg)
    assert Ledger.load(cfg)._to_doc() == doc


def test_a_transaction_writes_only_the_rows_it_changed(tmp_path, doc, writes):
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc)
    Ledger.migrate(cfg)
    writes.clear()
    with Ledger.transaction(cfg) as led:
        led.posts["post1"].caption = "edited"
    assert sum(writes) == 1
    assert Ledger.load(cfg).posts["post1"].caption == "edited"


def test_a_removed_row_is_gone_after_save(tmp_path, doc, writes):
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc)
    Ledger.migrate(cfg)
    writes.clear()
    with Ledger.transaction(cfg) as led:
        del led.renders["r1"]
    assert sum(writes) == 1
    assert Ledger.load(cfg).renders == {} and set(Ledger.load(cfg).posts) == {"post1"}


def test_restoring_a_v0_snapshot_leaves_exactly_its_rows(tmp_path, doc, writes):
    cfg = Config(root=tmp_path)
    Ledger.load(cfg).save()
    snapshot = cfg.control / "ledger.snapshot.old.sqlite"
    _write_v0(snapshot, doc)
    with Ledger.transaction(cfg) as led:
        for rid, row in _populated_ledger(Config(root=tmp_path / "source")).sources.items():
            led.sources[rid], led.sources["extra"] = row, row.model_copy(update={"id": "extra"})
    writes.clear()
    Ledger.restore_snapshot(cfg, snapshot)
    assert Ledger.load(cfg)._to_doc() == doc
    assert sum(writes) == 10  # nine maps' rows in, `extra` out; `src1` was already right
    assert _query(snapshot, "PRAGMA user_version") == [(0,)]


def test_a_whole_file_restore_of_a_v0_snapshot_opens(tmp_path, doc):
    """The fallback for a live ledger too corrupt to open swaps the file."""
    cfg = Config(root=tmp_path)
    snapshot = cfg.control / "ledger.snapshot.old.sqlite"
    _write_v0(snapshot, doc)
    cfg.ledger_path.write_bytes(b"this is not a sqlite database")
    Ledger.restore_snapshot(cfg, snapshot)
    assert _query(cfg.ledger_path, "PRAGMA user_version") == [(1,)]
    assert Ledger.load(cfg)._to_doc() == doc


def test_a_state_query_uses_its_index(tmp_path, doc):
    cfg = Config(root=tmp_path)
    _write_v0(cfg.ledger_path, doc)
    Ledger.migrate(cfg)
    assert _query(cfg.ledger_path, "SELECT id FROM posts WHERE state='awaiting_approval'") == [("post1",)]
    ((*_, plan),) = _query(cfg.ledger_path, "EXPLAIN QUERY PLAN SELECT id FROM posts WHERE state='queued'")
    assert "USING INDEX posts_state" in plan
