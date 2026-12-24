# tests/test_speech_trust_chain.py — junk speech reaches neither the picture nor the cut
from pathlib import Path

from fanops.clip import render_moment
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import ClipState, Fmt, Moment, MomentState, Source
from tests.fakes import FakeHost
from tests.fixtures.speech_segments import LOW_LOGPROB, talk_seg


def _mac(tmp_path):
    """A Mac whose ffmpeg writes the file it is asked for; `cfg.host.ran` holds the commands."""

    def ffmpeg(cmd, **_):
        Path(cmd[-1]).write_bytes(b"CLIP")
        return 0

    return Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0"}, host=FakeHost(run={"ffmpeg": ffmpeg}))


def _vf_of(cmd):
    i = cmd.index("-vf") + 1
    return cmd[i]


def test_talk_window_snap_uses_trusted_only_no_transcript_burn(tmp_path):
    """Talk source: render follows the pick; transcript captions are never burned (hook-only overlay)."""
    junk = {**LOW_LOGPROB, "start": 9.4, "end": 9.8, "text": "junk start"}
    good = talk_seg("they slept on me", start=9.3, end=12.0)
    good_end = talk_seg("watch this part", start=15.0, end=17.2)
    junk_end = {**LOW_LOGPROB, "start": 16.0, "end": 16.6, "text": "junk end"}
    tr = [junk, good, good_end, junk_end]
    cfg = _mac(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="src_1",
            source_path=str(cfg.sources / "src_1.mp4"),
            width=1920,
            height=1080,
            duration=120.0,
            language="en",
            transcript=tr,
        )
    )
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="t",
            start=10.0,
            end=16.5,
            reason="r",
            state=MomentState.decided,
            hook="",
        )
    )
    led, clip = render_moment(led, cfg, "mom_1", aspect=Fmt.r9x16)
    assert clip.state is ClipState.rendered
    (cmd,) = cfg.host.ran
    assert float(cmd[cmd.index("-ss") + 1]) == 10.0
    assert float(cmd[cmd.index("-to") + 1]) == 6.5  # pick, not 9.3; not ss+to == 17.2
    assert "subtitles=" not in _vf_of(cmd)
    assert not list(cfg.clips.glob("*.ass"))
    assert clip.path and Path(clip.path).exists()


def test_junk_speech_is_not_burned_and_the_pick_stands(tmp_path):
    """A music window whose speech was all rejected: nothing is burned, and the cut is the pick."""
    tr = [
        {**LOW_LOGPROB, "start": 9.6, "end": 10.0, "text": "background noise"},
        {**LOW_LOGPROB, "start": 21.5, "end": 22.2, "text": "more noise"},
    ]
    cfg = _mac(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="src_1",
            source_path=str(cfg.sources / "src_1.mp4"),
            width=1920,
            height=1080,
            duration=60.0,
            language="en",
            transcript=tr,
        )
    )
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="t",
            start=10.0,
            end=22.0,
            reason="r",
            state=MomentState.decided,
            hook="",
        )
    )
    led, clip = render_moment(led, cfg, "mom_1", aspect=Fmt.r9x16)
    assert clip.state is ClipState.rendered
    (cmd,) = cfg.host.ran
    assert "subtitles=" not in _vf_of(cmd)  # no hook + hook-only overlay -> no transcript burn
    assert float(cmd[cmd.index("-ss") + 1]) == 10.0  # render follows the pick
    assert float(cmd[cmd.index("-to") + 1]) == 12.0
    assert round(float(cmd[cmd.index("-ss") + 1]) + float(cmd[cmd.index("-to") + 1]), 1) == 22.0
