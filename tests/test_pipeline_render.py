"""What a pass renders: the real `advance` on a Mac that is a table."""

from pathlib import Path

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import ClipState, Moment, MomentState, Source, SourceState
from fanops.pipeline import advance
from tests.fakes import FakeHost


def _ffmpeg(argv, **_):
    """Every render writes its last argument."""
    Path(argv[-1]).write_bytes(b"a clip")
    return ""


def _one_decided_moment(cfg):
    video = cfg.sources / "song.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"a video")
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_1",
                source_path=str(video),
                width=1920,
                height=1080,
                duration=60.0,
                state=SourceState.moments_decided,
            )
        )
        led.add_moment(
            Moment(
                id="mom_1", parent_id="src_1", content_token="t", start=0, end=7, reason="r", state=MomentState.decided
            )
        )


def test_a_stray_lock_file_does_not_stop_a_render(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0"}, host=FakeHost(run={"ffmpeg": _ffmpeg}))
    _one_decided_moment(cfg)
    (cfg.control / "reframe.lock").write_text('{"pid": 1, "run_id": "rf_1"}')

    advance(cfg, base_time="2026-01-05T12:00:00Z")

    led = Ledger.load(cfg)
    (clip,) = led.clips.values()
    assert Path(clip.path).read_bytes() == b"a clip"
    assert clip.state is ClipState.captions_requested  # rendered, and one step further in the same pass
    assert led.moments["mom_1"].state is MomentState.clipped
