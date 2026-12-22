# tests/test_studio_library.py — M1 (structural-hooks): the Studio Library tab (asset-memory surface)
import io
import subprocess
import types

import pytest

pytest.importorskip("flask")  # Studio is the optional [studio] extra — skip route tests when Flask is absent
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Source, SourceState
from fanops.studio import views_run


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _seed_mixed(cfg):
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_n", source_path="/n.mp4", state=SourceState.catalogued))
        led.add_source(
            Source(id="src_t", source_path="/t.jpg", origin_kind="third_party", state=SourceState.catalogued)
        )


def _stub_ffprobe(monkeypatch, dims=(1080, 1920, 0.0)):
    real = subprocess.run
    w, h, dur = dims

    def fake(cmd, **kw):
        if cmd and cmd[0] == "ffprobe":
            joined = " ".join(str(x) for x in cmd)
            if "codec_type" in joined:
                return subprocess.CompletedProcess(list(cmd), 0, stdout="video\n", stderr="")
            return subprocess.CompletedProcess(list(cmd), 0, stdout=f"{w}\n{h}\n{dur}\n", stderr="")
        return real(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", fake)


def _no_spawn(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: types.SimpleNamespace(pid=424242))


# ---- read-models ----
def test_asset_catalog_splits_native_and_third_party(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_mixed(cfg)
    cat = views_run.asset_catalog(cfg)
    assert [s["id"] for s in cat["native"]] == ["src_n"]
    assert len(cat["third_party"]) == 1 and cat["third_party"][0]["origin_kind"] == "third_party"


def test_asset_catalog_fail_open_on_absent_ledger(tmp_path):
    # the tab must never 500 — an empty/torn ledger yields empty lists, not an exception
    cat = views_run.asset_catalog(Config(root=tmp_path))
    assert cat["native"] == [] and cat["third_party"] == []


def test_asset_catalog_records_read_failure_not_silent(tmp_path):
    # fail-open must NOT be silent: a real read failure (vs a genuinely-empty library) must leave a
    # run.log signal, else the operator reads "0 assets" as "nothing uploaded" when the ledger is torn.
    cfg = Config(root=tmp_path)
    cfg.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.ledger_path.write_bytes(b"not a sqlite database")
    cat = views_run.asset_catalog(cfg)
    assert cat == {
        "native": [],
        "third_party": [],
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
    row = views_run.asset_catalog(cfg)["native"][0]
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


def test_pipeline_status_chain_count_excludes_third_party(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_mixed(cfg)
    st = views_run.pipeline_status(cfg)
    assert st["sources"] == 1 and st["third_party"] == 1  # chain count native-only; third-party shown apart


# ---- routes ----
@pytest.mark.parametrize(
    ("path", "marker"),
    [
        pytest.param("/library", b"Asset library", id="library_route_renders"),
        # operator still sees uploaded assets on Run
        pytest.param("/run", b"3rd-party", id="run_panel_shows_third_party_count"),
    ],
)
def test_a_page_renders_its_library_part(tmp_path, path, marker):
    cfg = Config(root=tmp_path)
    _seed_mixed(cfg)
    r = _client(cfg).get(path)
    assert r.status_code == 200 and marker in r.data


def test_library_upload_catalogues_third_party(tmp_path, monkeypatch):
    _stub_ffprobe(monkeypatch)
    _no_spawn(monkeypatch)
    cfg = Config(root=tmp_path)
    r = _client(cfg).post(
        "/library/upload", data={"files": (io.BytesIO(b"P"), "hold.jpg")}, content_type="multipart/form-data"
    )
    assert r.status_code == 200
    srcs = list(Ledger.load(cfg).sources.values())
    assert len(srcs) == 1 and srcs[0].origin_kind == "third_party"  # one POST: validate -> land -> catalogue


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
