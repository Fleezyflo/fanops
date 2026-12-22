# tests/test_moments_segments.py — S2 supercut consumer forks + authoring (MOL-177)
import json
from pathlib import Path

from fanops.agentstep import request_path
from fanops.caption import request_captions
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentPick, MomentState, Platform, Source, SourceState
from fanops.moments import _content_token, _drop_overlaps, _token, _window_frames, request_moment_hooks
from fanops.prompts import moment_pick_prompt
from fanops.studio import actions_segments
from tests.fixtures.speech_segments import talk_seg
from tests.test_moments import _ingest_picks, _src, request_moments


def _mp(s, e, reason="r", **kw):
    return MomentPick(start=s, end=e, reason=reason, **kw)


def test_dedup_keeps_single_window_pick_in_supercut_gap():
    supercut = _mp(15, 50, "supercut", segments=[(15, 25), (35, 50)])
    single = _mp(30, 40, "gap pick")
    kept = _drop_overlaps([supercut, single])
    assert len(kept) == 2
    assert {(p.start, p.end) for p in kept} == {(15, 50), (30, 40)}


def test_dedup_empty_segments_coerces_to_envelope():
    a, b = _mp(0, 18), _mp(5, 20)
    kept = _drop_overlaps([a, b])
    assert len(kept) == 1 and kept[0].start == 0


def test_hook_frames_distributed_across_spans_total_budget(tmp_path, mocker):
    cfg = Config(root=tmp_path)
    ss_times: list[float] = []

    def fake_run(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"JPG")
        ss_times.append(float(cmd[cmd.index("-ss") + 1]))

        class R:
            returncode = 0
            stderr = ""

        return R()

    mocker.patch("fanops.keyframes.subprocess.run", side_effect=fake_run)
    src = Source(id="s1", source_path=str(tmp_path / "v.mp4"), duration=60.0)
    (tmp_path / "v.mp4").write_bytes(b"x")
    spans = [(10.0, 20.0), (30.0, 45.0), (50.0, 55.0)]
    frames = _window_frames(cfg, src, 10.0, 55.0, segments=spans)
    assert 1 <= len(frames) <= 3
    assert len(ss_times) <= 3
    assert all(10 <= t <= 55 for t in ss_times)
    assert not any(20 < t < 30 for t in ss_times)


def test_hook_frames_single_window_unchanged(tmp_path, mocker):
    cfg = Config(root=tmp_path)

    def fake_run(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"JPG")

        class R:
            returncode = 0
            stderr = ""

        return R()

    mocker.patch("fanops.keyframes.subprocess.run", side_effect=fake_run)
    src = Source(id="s1", source_path=str(tmp_path / "v.mp4"), duration=60.0)
    (tmp_path / "v.mp4").write_bytes(b"x")
    a = _window_frames(cfg, src, 14.0, 28.0)
    b = _window_frames(cfg, src, 14.0, 28.0, segments=None)
    assert len(a) == 3 and len(b) == 3
    assert all(p.endswith(".jpg") for p in a + b)


def test_hook_peaks_scoped_to_segments(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _src(led, cfg, dur=60.0)
    led.add_moment(
        Moment(
            id="m1",
            parent_id="src_1",
            content_token="14.00-54.00",
            start=14,
            end=54,
            reason="sc",
            state=MomentState.picked,
            segments=[(14, 18), (40, 54)],
        )
    )
    led.sources["src_1"].signal_peaks = [
        {"t": 18.0, "kind": "beat"},
        {"t": 32.0, "kind": "gap_peak"},
        {"t": 40.0, "kind": "in_span"},
    ]
    led = request_moment_hooks(led, cfg, "src_1", accounts=None)
    req = json.loads(request_path(cfg, "moment_hooks", "src_1.14.00-54.00").read_text())
    pts = {p["t"] for p in req["signal_peaks"]}
    assert 32.0 not in pts and 18.0 in pts and 40.0 in pts


def test_pick_prompt_offers_segments_rule():
    p = moment_pick_prompt({"duration": 60.0, "transcript": [], "signal_peaks": [], "language": "en", "guidance": ""})
    assert "segments" in p.lower() and "non-overlapping" in p.lower()


def test_ingest_carries_segments(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _src(led, cfg, dur=60.0)
    led = request_moments(led, cfg, "src_1")
    led = _ingest_picks(led, cfg, "src_1", [_mp(14, 54, "supercut", segments=[(14, 18), (40, 54)])])
    assert led.moments_of("src_1")[0].segments == [(14, 18), (40, 54)]


def test_segment_token_distinct():
    a = _token(_mp(15, 50, "a", segments=[(15, 25), (35, 50)]))
    b = _token(_mp(15, 50, "b", segments=[(15, 30), (40, 50)]))
    bare = _content_token(15, 50, [])
    assert a != b and a != bare and "\x1f" in a


def test_single_window_token_and_frames_unchanged():
    assert _token(_mp(14.0, 18.5)) == "14.00-18.50"


def _seed_moment(cfg):
    led = Ledger.load(cfg)
    led.add_source(Source(id="s", source_path="/v.mp4", duration=60.0))
    led.add_moment(
        Moment(
            id="m0", parent_id="s", content_token="10.00-20.00", start=10, end=20, reason="r", state=MomentState.picked
        )
    )
    led.save()


def test_operator_set_segments_validates(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_moment(cfg)
    res = actions_segments.set_segments(cfg, "s", "m0", [(10, 15), (18, 20)])
    assert res.ok
    m = Ledger.load(cfg).moments["m0"]
    assert m.segments == [(10, 15), (18, 20)] and m.start == 10 and m.end == 20


def test_operator_clear_segments_reverts(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_moment(cfg)
    actions_segments.set_segments(cfg, "s", "m0", [(10, 15), (18, 20)])
    res = actions_segments.clear_segments(cfg, "s", "m0")
    assert res.ok
    m = Ledger.load(cfg).moments["m0"]
    assert m.segments == [] and m.content_token == "10.00-20.00"


def test_operator_set_segments_rejects_foreign_moment(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_moment(cfg)
    assert actions_segments.set_segments(cfg, "other", "m0", [(10, 15)]).ok is False
    assert actions_segments.set_segments(cfg, "s", "nope", [(10, 15)]).ok is False


def test_hook_and_caption_excerpt_omits_supercut_gap(tmp_path):
    """Hook and caption read speech inside the rendered spans, not the envelope gap."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _src(led, cfg, dur=120.0)
    led = request_moments(led, cfg, "src_1")
    led = _ingest_picks(led, cfg, "src_1", [_mp(14, 54, "supercut", segments=[(14, 18), (40, 54)])])
    born = led.moments_of("src_1")[0]
    assert "second wave" in born.transcript_excerpt
    led = request_moment_hooks(led, cfg, "src_1", accounts=None)
    m = led.moments_of("src_1")[0]
    req = json.loads(request_path(cfg, "moment_hooks", f"src_1.{m.content_token}").read_text())
    assert "slept on me" in req["transcript_excerpt"]
    assert "another bar" in req["transcript_excerpt"]
    assert "second wave" not in req["transcript_excerpt"]
    assert "second wave" not in m.transcript_excerpt
    led.add_clip(Clip(id="clip_1", parent_id=m.id, path="/c.mp4", state=ClipState.rendered))
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    cap = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert cap["transcript_excerpt"] == m.transcript_excerpt
    assert "second wave" not in cap["transcript_excerpt"]


def test_single_span_hook_excerpt_keeps_window_speech(tmp_path):
    """A pick with no segments still excerpts the whole fitted window."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _src(led, cfg, dur=120.0)
    led = request_moments(led, cfg, "src_1")
    led = _ingest_picks(led, cfg, "src_1", [_mp(14, 54, "one window")])
    led = request_moment_hooks(led, cfg, "src_1")
    m = led.moments_of("src_1")[0]
    assert m.segments == []
    req = json.loads(request_path(cfg, "moment_hooks", f"src_1.{m.content_token}").read_text())
    assert "second wave" in req["transcript_excerpt"]
    assert req["transcript_excerpt"] == m.transcript_excerpt


def test_supercut_does_not_fall_back_to_gap_excerpt(tmp_path):
    """Gap-only speech must not ride a stale envelope excerpt into the hook."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="src_1",
            source_path=str(cfg.sources / "src_1.mp4"),
            state=SourceState.signalled,
            duration=60.0,
            language="en",
            transcript=[talk_seg("gap bridge nobody rendered", start=20, end=34)],
            meta={"transcribed": True},
        )
    )
    led.add_moment(
        Moment(
            id="m1",
            parent_id="src_1",
            content_token="14.00-54.00",
            start=14,
            end=54,
            reason="sc",
            state=MomentState.picked,
            segments=[(14, 18), (40, 54)],
            transcript_excerpt="gap bridge nobody rendered",
        )
    )
    led = request_moment_hooks(led, cfg, "src_1")
    req = json.loads(request_path(cfg, "moment_hooks", "src_1.14.00-54.00").read_text())
    assert req["transcript_excerpt"] == ""
    assert led.moments["m1"].transcript_excerpt == ""
