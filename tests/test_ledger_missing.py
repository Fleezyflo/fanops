"""A ledger file that is gone, and an installation that never had one."""

import json
import os
import shlex
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from fanops.cli import cmd_restore
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import Ledger
from fanops.models import Source


def _with_one_video(root: Path) -> Config:
    cfg = Config(root, env={})
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/v.mp4"))
    return cfg


def _command_in(refused: ControlFileError) -> list[str]:
    """The command the message gives, as a shell reads it. The program is named with its folder, and folders have spaces."""
    program, *words = shlex.split(str(refused).partition("To bring it back: ")[2])
    return [Path(program).name, *words]


def _write(cfg: Config) -> None:
    with Ledger.transaction(cfg):
        pass


def test_a_missing_database_is_refused(tmp_path):
    """The old `ledger.json` beside it was loaded in its place, months behind, without a word."""
    cfg = _with_one_video(tmp_path)
    snapshot = Ledger.snapshot(cfg)
    cfg.ledger_path.unlink()
    (cfg.control / "ledger.json").write_text(json.dumps({"sources": {"old": {"id": "old", "source_path": "/old.mp4"}}}))
    for opening in (Ledger.load, _write, Ledger.snapshot, Ledger.migrate):
        with pytest.raises(ControlFileError, match=r"ledger\.sqlite is missing") as refused:
            opening(cfg)
        assert _command_in(refused.value) == ["fanops", "restore", str(snapshot)]
        assert not list(cfg.control.glob("ledger.sqlite*"))
    lines = [x for x in map(json.loads, cfg.log_path.read_text().splitlines()) if x["outcome"] == "missing"]
    assert [(x["stage"], x["level"], x["copy"]) for x in lines] == [("ledger", "error", snapshot.name)] * 4


def test_the_named_command_brings_the_ledger_back(tmp_path):
    cfg = _with_one_video(tmp_path)
    snapshot = Ledger.snapshot(cfg)
    assert snapshot.exists()
    cfg.ledger_path.unlink()
    with pytest.raises(ControlFileError) as refused:
        Ledger.load(cfg)
    *_, path = _command_in(refused.value)
    assert cmd_restore(cfg, SimpleNamespace(snapshot_path=path)) == 0
    assert set(Ledger.load(cfg).sources) == {"s"}


def test_the_newest_readable_copy_is_named_whatever_made_it(tmp_path):
    """Snapshots and the copies of earlier migrations have different names. Only their age counts."""
    cfg = _with_one_video(tmp_path)
    old = Ledger.snapshot(cfg)
    of_a_migration = Ledger.snapshot(cfg).rename(cfg.control / "ledger.pre-store-v1.sqlite")
    damaged = cfg.control / "ledger.snapshot.20990101T000000Z.sqlite"
    damaged.write_bytes(b"half a file")
    for age, path in enumerate((damaged, of_a_migration, old)):
        os.utime(path, (1_800_000_000 - age * 86_400,) * 2)
    cfg.ledger_path.unlink()
    with pytest.raises(ControlFileError) as refused:
        Ledger.load(cfg)
    assert "ledger.pre-store-v1.sqlite, from 2027-01-14" in str(refused.value)


def test_a_folder_that_lost_its_ledger_without_a_copy_is_refused_too(tmp_path):
    cfg = _with_one_video(tmp_path)
    cfg.ledger_path.rename(cfg.control / "ledger.sqlite.moved-by-hand")
    with pytest.raises(ControlFileError, match="No copy of it"):
        Ledger.load(cfg)


def test_an_empty_file_in_its_place_is_no_ledger(tmp_path):
    """`sqlite3 ledger.sqlite` on a missing file leaves one of no bytes. It read as a new installation."""
    cfg = _with_one_video(tmp_path)
    Ledger.snapshot(cfg)
    cfg.ledger_path.unlink()
    cfg.ledger_path.touch()
    for opening in (Ledger.load, _write):
        with pytest.raises(ControlFileError, match=r"ledger\.sqlite is missing"):
            opening(cfg)
    assert cfg.ledger_path.stat().st_size == 0


def test_a_new_installation_starts_empty(tmp_path):
    """Accounts, locks and the digest can be there before the first ledger is."""
    cfg = Config(tmp_path, env={})
    cfg.control.mkdir(parents=True)
    for name in ("accounts.json", "personas.json", "ledger.lock", ".run.lock", "ledger_digest.md"):
        (cfg.control / name).write_text("{}")
    assert Ledger.load(cfg).sources == {} and not cfg.ledger_path.exists()
    _write(cfg)
    assert cfg.ledger_path.exists() and Ledger.load(cfg).sources == {}


def test_a_file_that_holds_no_ledger_is_not_restored(tmp_path):
    """Another program's database was put in the ledger's place, and read as an empty ledger."""
    cfg = _with_one_video(tmp_path)
    foreign = tmp_path / "photos.sqlite"
    with sqlite3.connect(foreign) as conn:
        conn.execute("CREATE TABLE photos (id TEXT)")
    conn.close()
    with pytest.raises(ControlFileError, match="holds no ledger"):
        Ledger.restore_snapshot(cfg, foreign)
    assert set(Ledger.load(cfg).sources) == {"s"}
