"""The slow work of a pass (`produce`) is done while the ledger is free, and what it made is written down afterwards."""

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fanops.cli_run import cmd_run_pass
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Moment, MomentState, PostState, Source, SourceErrorKind, SourceState
from fanops.pipeline import advance
from fanops.produce import _produce_one, produce_source_ids
from fanops.retention import unknown
from tests.claude_fakes import Claude, editor
from tests.conftest import ledger_lock_is_free, on_zernio
from tests.fakes import FakeHost, video_tools
from tests.fixtures.ffmpeg_stderr import logged
from tests.fixtures.speech_segments import LOW_LOGPROB, talk_seg

ENV = {"FANOPS_SMART_FRAMING": "0", "FANOPS_ISOLATE_VOCALS": "0"}
HEARD = {"language": "en", "segments": [talk_seg("they slept on me", start=14, end=22)]}


def _whisper(argv, **_):
    if "demucs" in argv:  # the voice cannot be separated from the music
        return 1
    out = Path(argv[argv.index("--output_dir") + 1]) / f"{Path(argv[-1]).stem}.json"
    out.write_text(json.dumps(HEARD))
    return 0


def _world(tmp_path, **run) -> Config:
    """A Mac with its video tools, speech recognition and a claude, and a video that just came in."""
    programs = {
        **video_tools(),
        "claude": Claude(editor((14, 22), hook="nobody saw this coming")),
        Path(sys.executable).name: _whisper,
        **run,
    }
    cfg = Config(tmp_path, env=ENV, host=FakeHost(run=programs))
    on_zernio(cfg, "a/tiktok")
    path = cfg.sources / "src_1.mp4"
    path.parent.mkdir(parents=True)
    path.write_text("60")
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_1", source_path=str(path), state=SourceState.catalogued, duration=60, width=1920, height=1080
            )
        )
    return cfg


def test_no_render_happens_under_the_lock(tmp_path):
    """From a new video to its post in Review, whatever ffmpeg, ffprobe and speech recognition are started for: anybody
    else can write the ledger meanwhile."""
    free: list[tuple[str, bool]] = []

    def watched(program):
        def run(argv, **kw):
            free.append((" ".join(argv[-2:]), ledger_lock_is_free(cfg)))
            return program(argv, **kw)

        return run

    cfg = _world(tmp_path)
    cfg.host.programs |= {name: watched(p) for name, p in cfg.host.programs.items() if callable(p)}
    cmd_run_pass(cfg)
    (post,) = Ledger.load(cfg).posts.values()
    assert post.state is PostState.awaiting_approval and Path(Ledger.load(cfg).clips[post.parent_id].path).exists()
    assert [what for what, was_free in free if not was_free] == []
    (cut,) = logged(cfg, "clip")
    assert (cut["stage"], cut["unit_id"]) == ("produce", post.parent_id) and "seconds" in cut


def test_stills_are_made_once(tmp_path):
    """The pick question shows six of the whole video; the hook question and the caption question the same three."""
    cfg = _world(tmp_path)
    cmd_run_pass(cfg)
    stills = [argv[-1] for argv in cfg.host.ran if argv[-1].endswith(".jpg")]
    assert len(Ledger.load(cfg).posts) == 1 and len(stills) == len(set(stills)) == 9


def test_a_video_that_somebody_changed_meanwhile_keeps_that_change(tmp_path):
    """The operator retires the video while its speech is recognized. The transcript is on disk, should it ever come back."""

    def whisper(argv, **kw):
        with Ledger.transaction(Config(tmp_path)) as led:
            led.retire_source("src_1")
        return _whisper(argv, **kw)

    cfg = _world(tmp_path, **{Path(sys.executable).name: whisper})
    advance(cfg)
    video = Ledger.load(cfg).sources["src_1"]
    assert video.state is SourceState.retired and video.transcript is None
    assert (cfg.agent_io / "transcripts" / "src_1.json").exists()


def test_a_video_that_ran_out_of_time_takes_what_is_on_disk(tmp_path):
    """Its transcript was written, and the pass ended before the ledger had it."""
    cfg = _world(tmp_path, **{Path(sys.executable).name: None})
    kept = cfg.agent_io / "transcripts" / "src_1.json"
    kept.parent.mkdir(parents=True)
    kept.write_text(json.dumps(HEARD))
    with Ledger.transaction(cfg) as led:
        led.stop_source(cfg, "src_1", SourceErrorKind.timeout, "whisper timed out after 2700s")
    advance(cfg)
    video = Ledger.load(cfg).sources["src_1"]
    assert (video.state, video.error_reason, video.attempts) == (SourceState.moments_requested, None, 0)
    assert (cfg.agent_io / "signals" / "src_1.json").exists()


def test_a_window_without_trusted_speech_is_heard_again_once(tmp_path):
    """Its voice is separated from the music this time. When that fails, the video stays where it is, with the transcript
    that it has."""
    cfg = _world(tmp_path)
    cfg.env["FANOPS_ISOLATE_VOCALS"] = "1"
    has = {"language": "en", "transcript": [{**LOW_LOGPROB, "start": 10.0, "end": 28.0}], "meta": {"transcribed": True}}
    with Ledger.transaction(cfg) as led:
        led.sources["src_1"] = led.sources["src_1"].model_copy(update={"state": SourceState.picks_decided, **has})
        led.add_moment(Moment(id="m1", parent_id="src_1", state=MomentState.picked, start=14.0, end=22.0, reason="r"))
    for _ in range(2):
        led = Ledger.load(cfg)
        _produce_one(led, cfg, "src_1")
    video = led.sources["src_1"]
    assert (video.state, video.transcript, video.error_reason) == (SourceState.picks_decided, has["transcript"], None)
    assert len(logged(cfg, "asr_retry_for_hooks")) == 1


def test_the_newest_video_with_work_left_comes_first(tmp_path):
    led = Ledger(Config(tmp_path))
    for uid, state, came_in in (
        ("src_old", SourceState.picks_decided, "2026-07-13T00:00:00Z"),
        ("src_new", SourceState.catalogued, "2026-08-29T00:00:00Z"),
        ("src_done", SourceState.moments_decided, "2026-08-30T00:00:00Z"),
        ("src_retired", SourceState.retired, "2026-08-31T00:00:00Z"),
    ):
        led.add_source(Source(id=uid, source_path="/v.mp4", state=state, created_at=came_in))
    assert produce_source_ids(led) == ["src_new", "src_old"]


def test_every_file_of_a_pass_has_a_rule(tmp_path):
    """A file that `retention.RULES` does not name would be shown to the operator as a stranger's."""
    cfg = _world(tmp_path)
    cmd_run_pass(cfg)
    cfg.host.clock = datetime.now(UTC) + timedelta(days=2)
    assert unknown(cfg) == []
