"""The ledger's storage layout: one table per map, written by the row, with paths that move with the data folder."""

import json
import sqlite3
import threading
from pathlib import Path

import pytest

import fanops.ledger_sqlite as ledger_sqlite
from fanops.config import Config
from fanops.controlio import file_lock
from fanops.errors import ControlFileError
from fanops.ledger import SCHEMA_VERSION, Ledger
from fanops.ledger_sqlite import LAYOUT_VERSION, SqliteLedgerStore
from fanops.models import Clip, Source
from tests.test_ledger_sqlite_store import _populated_ledger

# The tables of layout 1, with the fields that each of them could be asked by.
_V1 = {
    "sources": (),
    "moments": ("parent_id", "state"),
    "clips": ("parent_id", "state"),
    "posts": ("parent_id", "state", "account", "platform", "scheduled_time"),
    "tag_log": (),
    "variant_streaks": (),
    "stitch_plans": (),
    "batches": (),
    "renders": (),
    "imported_media": (),
}


def _write_v1(path, doc: dict) -> None:
    """A ledger as the code of layout 1 wrote it, with a row in every table."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO ledger_meta VALUES('schema_version', '16')")
    for name, fields in _V1.items():
        columns = "".join(f", {f} TEXT GENERATED ALWAYS AS (json_extract(payload, '$.{f}')) VIRTUAL" for f in fields)
        conn.execute(f"CREATE TABLE {name} (id TEXT PRIMARY KEY, payload TEXT NOT NULL{columns})")
        rows = doc.get(name) or {"old": {"id": "old"}}
        payloads = [(rid, json.dumps(row, separators=(",", ":"))) for rid, row in rows.items()]
        conn.executemany(f"INSERT INTO {name}(id, payload) VALUES(?, ?)", payloads)
    for table, columns in ledger_sqlite._INDEXES:
        conn.execute(f"CREATE INDEX {table}_{columns.replace(', ', '_')} ON {table}({columns})")
    rows = " UNION ALL ".join(f"SELECT '{name}' AS map_name, id AS row_id, payload FROM {name}" for name in _V1)
    conn.execute(f"CREATE VIEW ledger_rows AS {rows}")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()


def _query(path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _held(cfg: Config) -> dict:
    return Ledger.load(cfg)._to_doc()


def _migrations_logged(cfg: Config) -> list[dict]:
    lines = [json.loads(line) for line in cfg.log_path.read_text().splitlines()] if cfg.log_path.exists() else []
    return [r for r in lines if r["outcome"] == "migrated"]


@pytest.fixture
def doc(tmp_path) -> dict:
    """A row in every map."""
    doc = _populated_ledger(Config(root=tmp_path / "source"))._to_doc()
    assert all(doc[name] for name in ledger_sqlite._MAP_NAMES)
    return doc


def _note_writes(cfg: Config) -> None:
    """From now on the ledger itself notes every row that is inserted, changed or deleted in it."""
    conn = sqlite3.connect(cfg.ledger_path)
    conn.execute("CREATE TABLE writes (name TEXT)")
    for table in ("ledger_meta", *ledger_sqlite._MAP_NAMES):
        for change in ("INSERT", "UPDATE", "DELETE"):
            note = f"BEGIN INSERT INTO writes VALUES ('{change} {table}'); END"
            conn.execute(f"CREATE TRIGGER {table}_{change} AFTER {change} ON {table} {note}")
    conn.commit()
    conn.close()


def _writes(cfg: Config) -> list[str]:
    return [name for (name,) in _query(cfg.ledger_path, "SELECT name FROM writes")]


def test_the_last_counts_of_followers_move_into_the_file(tmp_path, doc):
    """`account_stats.json` held one count per account, with the time it was read."""
    cfg = Config(tmp_path, env={"FANOPS_OPERATOR_TZ": "America/New_York"})
    _write_v1(cfg.ledger_path, doc)
    before = cfg.control / "account_stats.json"
    before.write_text(json.dumps({"a": {"followers": 42, "fetched_at": "2025-12-25T02:00:00Z"}}))
    Ledger.migrate(cfg)
    assert Ledger.followers(cfg) == {"a": {"2025-12-24": 42}} and not before.exists()


def test_a_copy_of_todays_layout_migrates(tmp_path, doc):
    """From layout 1 and rows of schema 16. Every row stays, with every field that the models still have."""
    cfg = Config(root=tmp_path)
    (video,), (clip,) = doc["sources"].values(), doc["clips"].values()
    video["source_path"], clip["path"] = str(cfg.sources / "a.mp4"), str(cfg.clips / "s" / "c.mp4")
    old_fields = {
        "sources": {"state": "discovered"},
        "moments": {"clip_profile": "talk", "framing": "centre", "hook_frames_unread": True},
        "clips": {"state": "analyzed", "first_frame_kind": "face"},
        "posts": {"postiz_state": "QUEUE", "variation_axis": "hook"},
        "batches": {"burn_subs": True},
    }
    before = {name: {rid: {**row, **old_fields[name]} for rid, row in doc[name].items()} for name in old_fields}
    _write_v1(cfg.ledger_path, before)
    with pytest.raises(ControlFileError, match=r"layout v1 .* -m fanops\.ledger migrate"):
        Ledger.load(cfg)

    Ledger.migrate(cfg)

    video["state"], clip["state"] = "pending", "queued"
    assert _held(cfg) == doc
    assert SqliteLedgerStore(cfg).version() == (LAYOUT_VERSION, SCHEMA_VERSION)
    names = {name for (name,) in _query(cfg.ledger_path, "SELECT name FROM sqlite_master WHERE type != 'index'")}
    assert names == {"ledger_meta", "followers", *ledger_sqlite._MAP_NAMES}
    paths = "SELECT json_extract(payload, '$.source_path') FROM sources UNION SELECT json_extract(payload, '$.path') FROM clips"
    assert _query(cfg.ledger_path, paths) == [("02_sources/a.mp4",), ("03_clips/s/c.mp4",)]
    (copy,) = cfg.control.glob("ledger.snapshot.*")
    assert _query(copy, "SELECT COUNT(*) FROM ledger_rows") == [(10,)]
    assert (_query(copy, "PRAGMA user_version"), oct(copy.stat().st_mode & 0o777)) == ([(1,)], "0o600")
    (line,) = _migrations_logged(cfg)
    assert (line["from_version"], line["to_version"], line["copy"]) == (
        "1.16",
        f"{LAYOUT_VERSION}.{SCHEMA_VERSION}",
        copy.name,
    )
    assert (line["rows_before"].count(" 1"), line["rows_after"].count(" 1")) == (10, 5)


def test_a_file_of_the_first_layout_is_refused(tmp_path):
    """One table for all rows, until 22 December 2026. The code that wrote it can still restore it."""
    cfg = Config(root=tmp_path)
    cfg.ledger_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(cfg.ledger_path)
    conn.execute("CREATE TABLE ledger_rows (map_name TEXT, row_id TEXT, payload TEXT)")
    conn.commit()
    conn.close()
    for _ in range(2):  # the second attempt meets the same error, and nothing the first one left
        with pytest.raises(ControlFileError, match="its layout is older than this fanops can read"):
            Ledger.migrate(cfg)
    assert _query(cfg.ledger_path, "SELECT name FROM sqlite_master") == [("ledger_rows",)]
    assert not list(cfg.control.glob("ledger.snapshot.*"))


def test_a_moved_data_folder_still_finds_its_clips(tmp_path):
    cfg, moved = Config(root=tmp_path / "before"), Config(root=tmp_path / "after")
    clip, outside = cfg.clips / "s" / "c.mp4", tmp_path / "elsewhere.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path=str(outside)))
        led.add_clip(Clip(id="c", parent_id="m", path=str(clip)))
    cfg.root.rename(moved.root)
    led = Ledger.load(moved)
    assert Path(led.clips["c"].path) == moved.clips / "s" / "c.mp4" and Path(led.clips["c"].path).read_bytes() == b"V"
    assert led.sources["s"].source_path == str(outside)  # one outside the data folder keeps its whole path


def test_reopening_a_moved_ledger_changes_nothing(tmp_path, doc):
    cfg = Config(root=tmp_path)
    _write_v1(cfg.ledger_path, doc)
    Ledger.migrate(cfg)
    _note_writes(cfg)
    layout = _query(cfg.ledger_path, "PRAGMA schema_version")
    assert _held(cfg) == doc
    with Ledger.transaction(cfg):
        pass
    assert _writes(cfg) == []
    assert _query(cfg.ledger_path, "PRAGMA schema_version") == layout
    assert len(_migrations_logged(cfg)) == 1


def test_a_new_ledger_starts_on_the_current_layout_with_no_backup(tmp_path):
    cfg = Config(root=tmp_path)
    Ledger.load(cfg).save()
    assert _query(cfg.ledger_path, "PRAGMA user_version") == [(LAYOUT_VERSION,)]
    assert not list(cfg.control.glob("ledger.snapshot.*")) and _migrations_logged(cfg) == []


def test_without_a_copy_nothing_is_migrated(tmp_path, doc):
    """The copy cannot be written. The ledger stays as it is, and a half-written copy never carries a snapshot's name."""
    cfg = Config(root=tmp_path)
    _write_v1(cfg.ledger_path, doc)
    with SqliteLedgerStore(cfg).lock(migrating=True):
        pass  # leaves the lock file, which a folder that refuses new files must already hold
    cfg.control.chmod(0o500)
    try:
        with pytest.raises((ControlFileError, sqlite3.OperationalError)):
            Ledger.migrate(cfg)
    finally:
        cfg.control.chmod(0o700)
    assert _query(cfg.ledger_path, "PRAGMA user_version") == [(1,)] and not list(cfg.control.glob("ledger.snapshot.*"))
    Ledger.migrate(cfg)
    assert _held(cfg) == doc


def test_a_newer_layout_is_refused(tmp_path, doc):
    cfg = Config(root=tmp_path)
    _write_v1(cfg.ledger_path, doc)
    _query(cfg.ledger_path, f"PRAGMA user_version = {LAYOUT_VERSION + 1}")
    with pytest.raises(ControlFileError, match=f"layout v{LAYOUT_VERSION + 1}"):
        Ledger.load(cfg)


def test_the_move_waits_for_the_ledger_lock(tmp_path, doc):
    """A pass that is writing finishes first."""
    cfg = Config(root=tmp_path)
    _write_v1(cfg.ledger_path, doc)
    move = threading.Thread(target=Ledger.migrate, args=(cfg,))
    with file_lock(cfg, cfg.lock_path):
        move.start()
        move.join(0.3)
        assert move.is_alive() and _query(cfg.ledger_path, "PRAGMA user_version") == [(1,)]
    move.join(10)
    assert _held(cfg) == doc


def test_a_transaction_writes_only_the_rows_it_changed(tmp_path, doc):
    cfg = Config(root=tmp_path)
    _write_v1(cfg.ledger_path, doc)
    Ledger.migrate(cfg)
    _note_writes(cfg)
    with Ledger.transaction(cfg) as led:
        led.posts["post1"].caption = "edited"
    assert len(_writes(cfg)) == 1
    assert Ledger.load(cfg).posts["post1"].caption == "edited"


def test_a_removed_row_is_gone_after_save(tmp_path, doc):
    cfg = Config(root=tmp_path)
    _write_v1(cfg.ledger_path, doc)
    Ledger.migrate(cfg)
    _note_writes(cfg)
    with Ledger.transaction(cfg) as led:
        del led.batches["bat1"]
    assert len(_writes(cfg)) == 1
    assert Ledger.load(cfg).batches == {} and set(Ledger.load(cfg).posts) == {"post1"}


def test_restoring_an_older_snapshot_leaves_exactly_its_rows(tmp_path, doc):
    cfg = Config(root=tmp_path)
    Ledger.load(cfg).save()
    snapshot = cfg.control / "ledger.snapshot.old.sqlite"
    _write_v1(snapshot, doc)
    with Ledger.transaction(cfg) as led:
        for rid, row in _populated_ledger(Config(root=tmp_path / "source")).sources.items():
            led.sources[rid], led.sources["extra"] = row, row.model_copy(update={"id": "extra"})
    Ledger.restore_snapshot(cfg, snapshot)
    assert _held(cfg) == doc
    assert _query(snapshot, "PRAGMA user_version") == [(1,)]


def test_a_whole_file_restore_of_an_older_snapshot_opens(tmp_path, doc):
    """The fallback for a live ledger too corrupt to open swaps the file."""
    cfg = Config(root=tmp_path)
    snapshot = cfg.control / "ledger.snapshot.old.sqlite"
    _write_v1(snapshot, doc)
    cfg.ledger_path.write_bytes(b"this is not a sqlite database")
    Ledger.restore_snapshot(cfg, snapshot)
    assert _query(cfg.ledger_path, "PRAGMA user_version") == [(LAYOUT_VERSION,)]
    assert _held(cfg) == doc


def test_a_state_query_uses_its_index(tmp_path, doc):
    cfg = Config(root=tmp_path)
    _write_v1(cfg.ledger_path, doc)
    Ledger.migrate(cfg)
    assert _query(cfg.ledger_path, "SELECT id FROM posts WHERE state='awaiting_approval'") == [("post1",)]
    ((*_, plan),) = _query(cfg.ledger_path, "EXPLAIN QUERY PLAN SELECT id FROM posts WHERE state='queued'")
    assert "USING INDEX posts_state" in plan
