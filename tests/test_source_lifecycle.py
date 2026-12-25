# tests/test_source_lifecycle.py — CLI + Studio source lifecycle verbs (retire / force reset)
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Source, SourceState
from tests.conftest import run_cli


def test_cli_retire_source(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_x", source_path="/x.mp4", state=SourceState.catalogued))

    # MOL-842: mutation requires the wipe-style sentence-flag confirm
    assert run_cli(cfg, "retire-source", "src_x", "--i-understand-this-deletes-unshipped-media") == 0
    assert Ledger.load(cfg).sources["src_x"].state is SourceState.retired


def test_pipeline_status_finished_shows_zero_in_progress(tmp_path):
    from fanops.studio import views_run

    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_done", source_path="/x.mp4", state=SourceState.moments_decided))
    st = views_run.pipeline_status(cfg)
    assert st["sources"] == 0 and st["sources_inventory"] == 1 and st["sources_total"] == 1
