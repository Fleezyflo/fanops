"""What a pass renders: the real `advance` on a Mac that is a table."""

import json
from pathlib import Path

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.ledger_sqlite import SqliteLedgerStore
from fanops.models import ClipState, Moment, MomentState, Source, SourceState
from fanops.pipeline import advance
from tests.fakes import FakeHost


def _ffmpeg(argv, **_):
    """Every render writes its last argument."""
    Path(argv[-1]).write_bytes(b"a clip")
    return ""


def _one_decided_moment(cfg, **source):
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
                **source,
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


def test_a_pass_has_no_structural_stage(tmp_path):
    """Three switches of formats that never made a clip may still stand in an `.env`. With them a pass goes through
    the same steps, suggests nothing, asks only for the caption, and cuts one clip."""
    switches = {"FANOPS_HOOK_ROUTER": "1", "FANOPS_IMPACT_CUT": "1", "FANOPS_INTRO_TEASE": "1"}
    host = FakeHost(run={"ffmpeg": _ffmpeg})
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0", **switches}, host=host)
    _one_decided_moment(cfg, signal_peaks=[{"t": 5.0, "score": 0.9}])

    advance(cfg, base_time="2026-01-05T12:00:00Z")

    said = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    assert [(e["stage"], e["outcome"]) for e in said] == [
        ("source_tags", "no_transcript"),
        ("hookscore", "hook_quality"),
        ("source", "hook_window_frames_empty"),
    ]
    assert len(host.ran) == len(Ledger.load(cfg).clips) == 1
    assert SqliteLedgerStore(cfg).read_raw()["stitch_plans"] == {}
    assert [p.name.split("__")[0] for p in (cfg.agent_io / "requests").iterdir()] == ["captions"]
