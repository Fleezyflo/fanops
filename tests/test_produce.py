# tests/test_produce.py — what the producer makes before the ledger is locked
import json
from pathlib import Path

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Moment, MomentState, Source, SourceState
from fanops.pipeline import advance
from fanops.produce import _produce_one
from tests.fakes import FakeHost, video_tools
from tests.fixtures.speech_segments import LOW_LOGPROB, talk_seg


def test_a_failed_video_with_a_transcript_goes_on_in_the_same_pass(tmp_path):
    """What it already has on disk is adopted before the producer runs, so the video is made with the others."""
    host = FakeHost(run=video_tools())
    cfg = Config(tmp_path, env={"FANOPS_ISOLATE_VOCALS": "0"}, host=host)
    path = tmp_path / "vid.mp4"
    path.write_bytes(b"V")
    (cfg.agent_io / "transcripts").mkdir(parents=True)
    (cfg.agent_io / "transcripts" / "vid.json").write_text(
        json.dumps({"language": "en", "segments": [talk_seg("warm", start=0, end=1)]})
    )
    reason = "TimeoutExpired: ffmpeg hung"
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(id="s1", source_path=str(path), state=SourceState.error, error_reason=reason, duration=20.0)
        )
    advance(cfg)
    video = Ledger.load(cfg).sources["s1"]
    assert (video.state, video.error_reason) == (SourceState.moments_requested, None)
    assert (cfg.agent_io / "signals" / "s1.json").exists()


def test_produce_one_returns_error_when_whisper_fails(tmp_path, mocker):
    cfg = Config(root=tmp_path)
    path = str(tmp_path / "vid.mp4")
    Path(path).write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path=path, state=SourceState.catalogued))

    def fake_whisper(cmd, **kw):
        class R:
            returncode = 1
            stderr = "boom"
            stdout = ""

        return R()

    cfg.host.run = mocker.Mock(side_effect=fake_whisper)
    res = _produce_one(cfg, "s1", log=lambda *a, **k: None)
    assert res.error_reason
    assert Ledger.load(cfg).sources["s1"].state is SourceState.catalogued


def test_produce_retries_asr_when_hook_windows_lack_speech(tmp_path, mocker):
    cfg = Config(root=tmp_path)
    src_path = cfg.sources / "src_1.mp4"
    src_path.parent.mkdir(parents=True, exist_ok=True)
    src_path.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_1",
                source_path=str(src_path),
                state=SourceState.picks_decided,
                duration=60.0,
                language="en",
                transcript=[{**LOW_LOGPROB, "start": 10.0, "end": 28.0}],
                meta={"transcribed": True},
            )
        )
        led.moments["m1"] = Moment(
            id="m1",
            parent_id="src_1",
            state=MomentState.picked,
            content_token="14.00-22.00",
            start=14.0,
            end=22.0,
            reason="r",
        )
    cfg.host.run = mocker.Mock(
        side_effect=lambda *a, **k: type("R", (), {"returncode": 1, "stderr": "x", "stdout": ""})()
    )
    _produce_one(cfg, "src_1", log=lambda *a, **k: None)
    assert (cfg.agent_io / "transcripts" / "src_1.asr_retry").exists()


def test_produce_renders_no_decided_moment_whose_source_file_is_missing(tmp_path):
    """U4a decision 3: the producer warms the same decided moments the render stage renders, so it spawns no
    ffmpeg for them while the source file is missing, and renders them once it is restored."""
    from fanops.log import get_logger

    host = FakeHost(run=video_tools())
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0", "FANOPS_ISOLATE_VOCALS": "0"}, host=host)
    src = cfg.sources / "src_m.mp4"
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_m",
                source_path=str(src),
                state=SourceState.moments_requested,
                width=1920,
                height=1080,
                duration=20.0,
                meta={"transcribed": True},
                transcript=[{"start": 0, "end": 2, "text": "hi"}],
            )
        )
        led.add_moment(Moment(id="mom_m", parent_id="src_m", state=MomentState.decided, start=2.0, end=8.0, reason="r"))

    _produce_one(cfg, "src_m", log=get_logger(cfg))
    assert host.ran == []
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"V")
    _produce_one(cfg, "src_m", log=get_logger(cfg))
    renders = [argv for argv in host.ran if argv[0] == "ffmpeg" and argv[-1].endswith(".part.mp4")]
    assert renders and all(str(src) in cmd for cmd in renders)


def test_produce_source_ids_skips_inventory_and_orders_newest_first(tmp_path):
    from fanops.produce import produce_source_ids

    cfg = Config(root=tmp_path)
    path = str(tmp_path / "vid.mp4")
    Path(path).write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_old_work", source_path=path, state=SourceState.picks_decided, created_at="2026-07-13T00:00:00Z"
            )
        )
        led.add_source(
            Source(id="src_new_work", source_path=path, state=SourceState.catalogued, created_at="2026-08-29T00:00:00Z")
        )
        led.add_source(
            Source(
                id="src_library", source_path=path, state=SourceState.moments_decided, created_at="2026-08-30T00:00:00Z"
            )
        )
        led.add_source(
            Source(id="src_retired", source_path=path, state=SourceState.retired, created_at="2026-08-31T00:00:00Z")
        )
    ids = produce_source_ids(Ledger.load(cfg))
    assert ids == ["src_new_work", "src_old_work"]
