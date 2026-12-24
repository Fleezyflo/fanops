# tests/test_ledger_schema.py
import json

import pytest

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import SCHEMA_VERSION, Ledger
from fanops.ledger_sqlite import LAYOUT_VERSION, SqliteLedgerStore
from fanops.models import Source, SourceState
from tests.conftest import migrated


def _seed(cfg):
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="x.mp4", state=SourceState.catalogued))


def test_save_stamps_schema_version(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    assert Ledger.load(cfg)._to_doc()["schema_version"] == SCHEMA_VERSION


def test_pre_versioning_ledger_still_loads(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    raw = Ledger.load(cfg)._to_doc()
    raw.pop("schema_version", None)
    assert "s1" in migrated(cfg, raw).sources


def test_load_refuses_newer_schema_than_code(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    raw = Ledger.load(cfg)._to_doc()
    raw["schema_version"] = SCHEMA_VERSION + 5
    SqliteLedgerStore(cfg).write_raw(raw)
    with pytest.raises(ControlFileError, match=r"schema|upgrade"):
        Ledger.load(cfg)


def test_older_rows_are_refused_until_the_ledger_is_migrated(tmp_path):
    """Whoever opened the file first used to convert it: code from an unfinished branch could do that to the live one."""
    cfg = Config(root=tmp_path)
    _seed(cfg)
    raw = Ledger.load(cfg)._to_doc()
    post = {"id": "p", "parent_id": "c", "account": "a", "account_id": "1", "platform": "instagram", "caption": "x"}
    raw |= {"schema_version": 11, "posts": {"p": post | {"product_type": "story"}}}
    store = SqliteLedgerStore(cfg)
    store.write_raw(raw)

    def write():
        with Ledger.transaction(cfg):
            pass

    for opening in (lambda: Ledger.load(cfg), write):
        with pytest.raises(ControlFileError, match=r"rows of schema v11 .* -m fanops\.ledger migrate"):
            opening()
    assert store.version() == (LAYOUT_VERSION, 11)

    Ledger.migrate(cfg)

    assert store.version() == (LAYOUT_VERSION, SCHEMA_VERSION)
    assert Ledger.load(cfg).posts["p"].post_type == "story"
    Ledger.migrate(cfg)  # there is nothing left to do
    (line,) = [x for x in map(json.loads, cfg.log_path.read_text().splitlines()) if x["outcome"] == "migrated"]
    assert (line["from_version"], line["to_version"]) == ("1.11", f"1.{SCHEMA_VERSION}")
    assert (line["rows_before"], line["rows_after"]) == ("posts 1, sources 1",) * 2
    assert [p.name for p in cfg.control.glob("ledger.snapshot.*")] == [line["copy"]]


def test_a_row_that_does_not_fit_leaves_the_file_as_it_was(tmp_path):
    cfg = Config(root=tmp_path)
    store = SqliteLedgerStore(cfg)
    raw = {"schema_version": 11, "sources": {"s": {"id": "s", "source_path": "/v.mp4", "state": "no such state"}}}
    store.write_raw(raw)
    for _ in range(2):  # the second attempt meets the same error, and nothing the first one left
        with pytest.raises(ControlFileError, match="state — Input should be"):
            Ledger.migrate(cfg)
    held = store.read_raw()
    assert held is not None and {name: rows for name, rows in held.items() if rows} == raw
    assert not list(cfg.control.glob("ledger.snapshot.*"))


def test_roundtrip_upgrades_unversioned_on_save(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    raw = Ledger.load(cfg)._to_doc()
    raw.pop("schema_version", None)
    migrated(cfg, raw)
    assert Ledger.load(cfg)._to_doc()["schema_version"] == SCHEMA_VERSION


def test_v1_ledger_migrates_to_current_with_empty_stitch_plans(tmp_path):
    assert SCHEMA_VERSION >= 2
    cfg = Config(root=tmp_path)
    _seed(cfg)
    raw = Ledger.load(cfg)._to_doc()
    raw["schema_version"] = 1
    raw.pop("stitch_plans", None)
    led = migrated(cfg, raw)
    assert led.stitch_plans == {} and "s1" in led.sources


def test_module_docstring_names_every_persisted_map(tmp_path):
    import fanops.ledger as ledger_mod

    cfg = Config(root=tmp_path)
    _seed(cfg)
    doc = Ledger.load(cfg)._to_doc()
    persisted = {k for k in doc if k != "schema_version"}
    docstring = ledger_mod.__doc__ or ""
    missing = sorted(k for k in persisted if k not in docstring)
    assert not missing, f"module docstring omits persisted map(s): {missing}"


def test_stitch_plan_round_trips(tmp_path):
    from fanops.models import StitchPlan, StitchState

    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.stitch_plans["sp1"] = StitchPlan(id="sp1", clip_id="clip_1", strategy_key="impact_cut")
    led = Ledger.load(cfg)
    assert "sp1" in led.stitch_plans and led.stitch_plans["sp1"].clip_id == "clip_1"
    assert led.stitch_plans["sp1"].state is StitchState.suggested
