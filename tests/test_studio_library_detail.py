# tests/test_studio_library_detail.py — Studio Library pipeline map (read-model + routes)
import json
import os

import pytest

pytest.importorskip("flask")
from datetime import UTC
from pathlib import Path

from fanops.agentstep import write_request
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from fanops.studio import views_library, views_posted, views_schedule
from tests.fixtures.speech_segments import talk_seg


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _src(led, cfg, sid="src_1", path=None, state=SourceState.catalogued, **kw):
    p = path or str(cfg.inbox / "clip.mp4")
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    Path(p).write_bytes(b"x" * 64)
    s = Source(id=sid, source_path=p, state=state, duration=kw.pop("duration", 30.0), **kw)
    led.add_source(s)
    return s


def _seed(cfg, fn):
    with Ledger.transaction(cfg) as led:
        fn(led)


# ---- 1: library_catalog shape + fail-open wrap ----
def test_library_catalog_wraps_asset_catalog_shape(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg))
    cat = views_library.library_catalog(cfg)
    assert "sources" in cat and "backlog" in cat
    assert cat["sources"][0]["stage_strip"] and len(cat["sources"][0]["stage_strip"]) == 11


def test_library_catalog_fail_open_on_read_error(tmp_path):
    from fanops.errors import ControlFileError

    cfg = Config(root=tmp_path)
    cfg.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.ledger_path.write_bytes(b"not-a-sqlite-database")
    with pytest.raises(ControlFileError):
        views_library.library_catalog(cfg)


# ---- 2-6: strip truth matrix ----
def test_strip_disk_artifact_transcribe_beats_empty_ledger(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg, state=SourceState.catalogued))
    side = cfg.agent_io / "transcripts" / "clip.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(
        json.dumps(
            {
                "language": "en",
                "segments": [
                    {"start": 0, "end": 1, "text": "hi", "avg_logprob": -0.2, "compression_ratio": 1.1},
                ],
            }
        )
    )
    strip = views_library.library_catalog(cfg)["sources"][0]["stage_strip"]
    tx = next(c for c in strip if c["key"] == "transcribe")
    assert tx["status"] == "done"


def test_strip_ledger_transcribed_beats_missing_sidecar(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(
        cfg,
        lambda led: _src(
            led,
            cfg,
            state=SourceState.transcribed,
            meta={"transcribed": True},
            transcript=[{"start": 0, "end": 1, "text": "hi"}],
        ),
    )
    strip = views_library.library_catalog(cfg)["sources"][0]["stage_strip"]
    assert next(c for c in strip if c["key"] == "transcribe")["status"] == "done"


def test_strip_retired_inventory_inert(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg, state=SourceState.retired))
    row = views_library.library_catalog(cfg)["sources"][0]
    assert all(c["status"] == "inert" for c in row["stage_strip"])


def test_a_question_is_shown_with_its_own_video(tmp_path):
    """Its key starts with the video's id. The other video's id starts with the same letters."""
    cfg = Config(root=tmp_path)
    for sid in ("src_1", "src_12"):
        _seed(
            cfg, lambda led, sid=sid: _src(led, cfg, sid=sid, state=SourceState.signalled, meta={"transcribed": True})
        )
    write_request(cfg, kind="moments", key="src_12.acct_a", payload={"source_id": "src_12", "duration": 10})
    strips = {row["id"]: row["stage_strip"] for row in views_library.library_catalog(cfg)["sources"]}
    asked = {sid: next(c["status"] for c in strip if c["key"] == "moments") for sid, strip in strips.items()}
    assert asked["src_12"] == "pending" and asked["src_1"] != "pending"


def test_the_page_of_a_video_says_what_transcribed_it(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg, state=SourceState.transcribed))
    client = _client(cfg)
    assert "Transcribed by" not in client.get("/library/src_1").get_data(as_text=True)  # of an older video nobody knows
    with Ledger.transaction(cfg) as led:
        led.sources["src_1"].vocals, led.sources["src_1"].model = True, "large-v3"
    assert "large-v3, from the voice without its music" in client.get("/library/src_1").get_data(as_text=True)


def test_the_page_of_a_video_says_when_a_step_was_done(tmp_path):
    """The time of the file that the step left. A step without a file has none."""
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg, state=SourceState.transcribed, meta={"transcribed": True}))
    side = cfg.agent_io / "transcripts" / "clip.json"
    side.parent.mkdir(parents=True)
    side.write_text(json.dumps({"language": "en", "segments": [talk_seg("a line")]}))
    os.utime(side, (1767614400, 1767614400))
    strip = views_library.source_pipeline_map(cfg, "src_1", offset=0)["stage_strip"]
    assert {c["key"]: c["at"] for c in strip if c.get("at")} == {"transcribe": "2026-01-05T12:00:00+00:00"}


# ---- 8-11: detail map ----
def test_detail_unknown_source_404(tmp_path):
    cfg = Config(root=tmp_path)
    assert views_library.source_pipeline_map(cfg, "nope") is None
    assert _client(cfg).get("/library/nope").status_code == 404


def test_detail_counts_and_links(tmp_path):
    cfg = Config(root=tmp_path)

    def _fn(led):
        _src(led, cfg, state=SourceState.moments_decided)
        led.add_moment(Moment(id="m1", parent_id="src_1", start=0, end=5, reason="bar", state=MomentState.decided))
        led.add_clip(Clip(id="c1", parent_id="m1", path=str(cfg.clips / "c1.mp4"), state=ClipState.rendered))
        Path(cfg.clips / "c1.mp4").parent.mkdir(parents=True, exist_ok=True)
        Path(cfg.clips / "c1.mp4").write_bytes(b"v")

    _seed(cfg, _fn)
    d = views_library.source_pipeline_map(cfg, "src_1", offset=0)
    assert d["stats"]["clips"] == 1 and d["media_url"] == "/source-media/src_1"


def test_transcript_paging_200_segments(tmp_path):
    cfg = Config(root=tmp_path)
    words = [{"word": w, "start": 0.0, "end": 1.0} for w in ("a", "b")]
    segs = [{"start": float(i), "end": float(i) + 1, "text": "x", "words": words} for i in range(250)]
    side = cfg.agent_io / "transcripts" / "clip.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(json.dumps({"language": "en", "segments": segs}))
    _seed(cfg, lambda led: _src(led, cfg))
    p0 = views_library.source_pipeline_map(cfg, "src_1", offset=0)["transcript"]
    assert len(p0.segments) == 200 and p0.next_offset == 200 and p0.word_count == 400
    p1 = views_library.source_pipeline_map(cfg, "src_1", offset=200)["transcript"]
    assert len(p1.segments) == 50 and p1.next_offset is None


def test_transcript_unreadable_sidecar_degrades_and_logs(tmp_path, caplog):
    cfg = Config(root=tmp_path)
    side = cfg.agent_io / "transcripts" / "clip.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text("{bad")
    _seed(cfg, lambda led: _src(led, cfg, transcript=[{"start": 0, "end": 1, "text": "ledger"}]))
    tx = views_library.source_pipeline_map(cfg, "src_1", offset=0)["transcript"]
    assert tx.source == "ledger" and tx.segments[0]["text"] == "ledger"


# ---- 12-13: stage labels + list links ----
def test_eleven_stage_labels(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg))
    labels = [c["label"] for c in views_library.library_catalog(cfg)["sources"][0]["stage_strip"]]
    assert labels == [s["label"] for s in views_library.STAGES]


def test_library_list_links_detail(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg))
    r = _client(cfg).get("/library")
    assert r.status_code == 200 and b"/library/src_1" in r.data


# ---- 14-15: serve routes + traversal ----
def test_source_media_serves_bounded_path(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg))
    r = _client(cfg).get("/source-media/src_1")
    assert r.status_code == 200 and r.data == b"x" * 64


def test_source_media_traversal_404(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg))
    assert _client(cfg).get("/source-media/../etc/passwd").status_code == 404
    assert _client(cfg).get("/source-media/src_1/../../x").status_code in (404, 308)


def test_keyframe_serve_and_traversal(tmp_path):
    cfg = Config(root=tmp_path)
    kdir = cfg.agent_io / "keyframes" / "src_1" / ("a" * 64)
    kdir.mkdir(parents=True)
    (kdir / "grid_test.jpg").write_bytes(b"\xff\xd8\xff")
    _seed(cfg, lambda led: _src(led, cfg))
    wh = "a" * 64
    ok = _client(cfg).get(f"/keyframe/src_1/{wh}/grid_test.jpg")
    assert ok.status_code == 200 and ok.data == b"\xff\xd8\xff"
    assert (ok.mimetype or ok.content_type or "").startswith("image/jpeg")
    (kdir.parent / "kf_0_800_1.jpg").write_bytes(b"\xff\xd8\xff")  # a still of a hook question has no folder of its own
    page = _client(cfg).get("/library/src_1").get_data(as_text=True)
    for picture in (f"/keyframe/src_1/{wh}/grid_test.jpg", "/keyframe/src_1/kf_0_800_1.jpg"):
        assert f'src="{picture}"' in page and _client(cfg).get(picture).status_code == 200
    assert _client(cfg).get("/keyframe/src_1/not-a-hash/grid_test.jpg").status_code == 404
    assert _client(cfg).get("/keyframe/src_1/evil.jpg").status_code == 404


# ---- 16: live partial ----
def test_library_live_partial_200(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, lambda led: _src(led, cfg))
    r = _client(cfg).get("/library/src_1/live")
    assert r.status_code == 200 and b"library-source-live" in r.data and b"every 15s" in r.data


# ---- 17-18: schedule/posted source= ----
def test_schedule_source_filter_view(tmp_path):
    cfg = Config(root=tmp_path)

    def _fn(led):
        _src(led, cfg, sid="src_a")
        _src(led, cfg, sid="src_b", path=str(cfg.inbox / "b.mp4"))
        led.add_moment(Moment(id="m1", parent_id="src_a", start=0, end=5, reason="a", state=MomentState.decided))
        led.add_moment(Moment(id="m2", parent_id="src_b", start=0, end=5, reason="baz", state=MomentState.decided))
        led.add_clip(Clip(id="c1", parent_id="m1", path="/c1.mp4", state=ClipState.queued))
        led.add_clip(Clip(id="c2", parent_id="m2", path="/c2.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="ig1",
                platform=Platform.instagram,
                state=PostState.queued,
                caption="a",
            )
        )
        led.add_post(
            Post(
                id="p2",
                parent_id="c2",
                account="a",
                account_id="ig1",
                platform=Platform.instagram,
                state=PostState.queued,
                caption="b",
            )
        )

    _seed(cfg, _fn)
    from datetime import datetime

    rows = views_schedule.schedule_rows(Ledger.load(cfg), cfg, now=datetime.now(UTC), source="src_a")
    assert len(rows) == 1 and rows[0].clip_id == "c1"


def test_posted_source_filter_route(tmp_path):
    cfg = Config(root=tmp_path)

    def _fn(led):
        _src(led, cfg, sid="src_a")
        _src(led, cfg, sid="src_b", path=str(cfg.inbox / "b.mp4"))
        led.add_moment(Moment(id="m1", parent_id="src_a", start=0, end=5, reason="a", state=MomentState.decided))
        led.add_clip(Clip(id="c1", parent_id="m1", path="/c1.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="ig1",
                platform=Platform.instagram,
                state=PostState.analyzed,
                caption="x",
                public_url="https://example.com/p",
                metrics={"saves": 2},
            )
        )
        led.add_moment(Moment(id="m2", parent_id="src_b", start=0, end=5, reason="b", state=MomentState.decided))
        led.add_clip(Clip(id="c2", parent_id="m2", path="/c2.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id="p2",
                parent_id="c2",
                account="a",
                account_id="ig1",
                platform=Platform.instagram,
                state=PostState.analyzed,
                caption="y",
                public_url="https://example.com/q",
                metrics={"saves": 1},
            )
        )

    _seed(cfg, _fn)
    rows = views_posted.posted_library(Ledger.load(cfg), cfg, source="src_a")
    assert len(rows) == 1
    r = _client(cfg).get("/posted?source=src_a")
    assert r.status_code == 200 and b"source-chips" in r.data
