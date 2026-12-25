# tests/test_studio_library.py — the Studio Library tab (asset-memory surface)

import pytest

pytest.importorskip("flask")  # Studio is the optional [studio] extra — skip route tests when Flask is absent
from fanops.agentstep import write_request
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Source, SourceState
from fanops.responder import LlmResponder
from fanops.studio import views_run
from tests.claude_fakes import Claude, answer
from tests.fakes import FakeHost


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _seed(cfg):
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_n", source_path="/n.mp4", state=SourceState.catalogued))


# ---- read-models ----
def test_asset_catalog_lists_every_source(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    assert [s["id"] for s in views_run.asset_catalog(cfg)["sources"]] == ["src_n"]


def test_asset_catalog_fail_open_on_absent_ledger(tmp_path):
    # the tab must never 500 — an empty/torn ledger yields empty lists, not an exception
    cat = views_run.asset_catalog(Config(root=tmp_path))
    assert cat["sources"] == []


def test_asset_catalog_records_read_failure_not_silent(tmp_path):
    # fail-open must NOT be silent: a real read failure (vs a genuinely-empty library) must leave a
    # run.log signal, else the operator reads "0 assets" as "nothing uploaded" when the ledger is torn.
    cfg = Config(root=tmp_path)
    cfg.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.ledger_path.write_bytes(b"not a sqlite database")
    cat = views_run.asset_catalog(cfg)
    assert cat == {
        "sources": [],
        "backlog": {"actionable": 0, "blocked_on_gates": 0, "recoverable": 0, "inventory": 0},
        "run_active": False,
    }
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "library" in log and "error" in log  # the failure is RECORDED, not swallowed


def test_asset_catalog_surfaces_degraded_reason(tmp_path):
    # probe_failed_degraded_not_visible_in_ui (high): Source.degraded_reason is "the single VISIBLE-degradation
    # channel", but asset_catalog omitted it — a corrupt 0×0 source rendered a mangled clip with NO Library
    # warning. The read-model must carry the field so the operator can SEE (and delete) the bad asset.
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(id="src_bad", source_path="/bad.mp4", state=SourceState.catalogued, degraded_reason="probe_failed")
        )
    row = views_run.asset_catalog(cfg)["sources"][0]
    assert row.get("degraded_reason") == "probe_failed"  # the degradation channel reaches the UI read-model


def test_library_route_shows_degraded_marker(tmp_path):
    # The Library page must VISIBLY flag a degraded source so a corrupt asset is recognizable + deletable,
    # not silently rendered into a mangled clip that ships to production.
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(id="src_bad", source_path="/bad.mp4", state=SourceState.catalogued, degraded_reason="probe_failed")
        )
    r = _client(cfg).get("/library")
    assert r.status_code == 200
    assert b"degraded" in r.data and b"probe_failed" in r.data  # the marker + reason are rendered


def test_a_later_answer_clears_the_warning(tmp_path):
    claude = Claude(["not an answer", answer({"hook": "the line you replay"})])
    cfg = Config(tmp_path, host=FakeHost(run={"claude": claude}))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_n", source_path="/n.mp4", state=SourceState.picks_decided))
    write_request(cfg, kind="moment_hooks", key="src_n.0.00-7.00", payload={"start": 0, "end": 7})
    LlmResponder(cfg).answer_pending()
    shown = _client(cfg).get("/library").get_data(as_text=True)
    assert "moment_hooks: no answer yet (LlmSchemaError" in shown
    LlmResponder(cfg).answer_pending()
    assert "degraded" not in _client(cfg).get("/library").get_data(as_text=True)


# ---- routes ----
def test_the_library_lists_a_source(tmp_path):
    """One list, no upload form of its own: a video comes in through Run."""
    cfg = Config(root=tmp_path)
    _seed(cfg)
    html = _client(cfg).get("/library").data.decode()
    assert "n.mp4" in html
    assert 'type="file"' not in html


def test_library_panel_renders_filename_duration_resolution(tmp_path):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_native_1",
                source_path="/footage/showtime_raw.mp4",
                language="en",
                duration=92.5,
                width=1920,
                height=1080,
            )
        )
    html = _client(cfg).get("/library").data
    assert b"showtime_raw.mp4" in html  # filename, not the opaque content id
    assert b"1920" in html and b"1080" in html  # resolution
    assert b"92" in html  # duration seconds


def test_a_library_action_says_what_happened(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    with Ledger.transaction(cfg) as led:
        led.set_source_state("src_n", SourceState.error, error_reason="ffmpeg: no such file")
    page = _client(cfg)
    assert ">Resume</button>" in page.get("/library").data.decode()
    assert "✓ saved" in page.post("/library/resume", data={"source_id": "src_n"}).data.decode()
    assert Ledger.load(cfg).sources["src_n"].state is SourceState.catalogued
    again = page.post("/library/resume", data={"source_id": "src_n"}).data.decode()
    assert "src_n is not recoverable (state=catalogued)" in again


def test_library_transcript_stamps_trust_tier(tmp_path):
    from fanops.studio.views_library import source_pipeline_map
    from tests.fixtures.speech_segments import LOW_LOGPROB, MUSIC_HALLUC, talk_seg

    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_1",
                source_path="/talk.mp4",
                state=SourceState.transcribed,
                language="en",
                transcript=[
                    talk_seg("good line", start=0.0, end=2.0),
                    {**LOW_LOGPROB, "start": 2.0, "end": 4.0},
                    {**MUSIC_HALLUC, "start": 4.0, "end": 6.0, "trust_tier": "rejected"},
                ],
            )
        )
    detail = source_pipeline_map(cfg, "src_1")
    tiers = [s["trust_tier"] for s in detail["transcript"].segments]
    assert tiers == ["full", "rejected", "full"]  # stale rejected stamp on decoder-confident sung line recomputes
