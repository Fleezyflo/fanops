"""A moment becomes its one clip (`clip.render_moment`): the command that ffmpeg gets, the stamp that says which one it was, and what
stays when there is no clip."""

import json
import shutil
import subprocess
from itertools import pairwise
from pathlib import Path

import pytest

from fanops.clip import render_moment
from fanops.config import Config
from fanops.errors import RenderRefused
from fanops.ids import child_id
from fanops.ledger import Ledger
from fanops.models import Batch, Clip, ClipState, Moment, MomentState, Source
from fanops.window_math import fit_window
from tests.conftest import TOOLS
from tests.fakes import FakeHost, video_tools, writes
from tests.fixtures.ffmpeg_stderr import logged
from tests.fixtures.speech_segments import talk_seg

CID = child_id("clip", "mom_1", "9:16")  # the name every stored clip has
MIDDLE = "crop=608:1080:656:0,scale=1080:1920,setsar=1"  # of a wide video


def _seeded(tmp_path, *, run=None, env=None, source=None, **moment):
    """A Mac whose programs are `run` (by default an ffmpeg that works), and a ledger with one decided moment:
    seconds 10 to 28 of a wide two-minute video, unless `source` and `moment` say otherwise."""
    host = FakeHost(run=run or video_tools())
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0", **(env or {})}, host=host)
    led = Ledger.load(cfg)
    video = {"id": "src_1", "source_path": str(cfg.sources / "src_1.mp4"), "width": 1920, "height": 1080}
    led.add_source(Source(**{**video, "duration": 120.0, **(source or {})}))
    window = {"id": "mom_1", "parent_id": "src_1", "start": 10, "end": 28, "reason": "r"}
    led.add_moment(Moment(**{**window, "state": MomentState.decided, **moment}))
    return cfg, led, host


def _saw(cfg, start, end, pictures):
    """Write down which faces the detector saw in a range of the video, nine pictures a second."""
    file = cfg.agent_io / "framing" / "src_1.detect.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    kept = json.loads(file.read_text()) if file.exists() else {"v": 5, "windows": {}}
    kept["windows"][f"{start:.2f}-{end:.2f}"] = pictures
    file.write_text(json.dumps(kept))


def _face(cx, mouth=0.0):
    return [cx, 0.45, 0.19, 0.42, 0.93, 0.13, mouth]


TWO_WHO_TALK_IN_TURN = [[_face(0.25, 6.0), _face(0.75, 2.0)]] * 45 + [[_face(0.25, 2.0), _face(0.75, 6.0)]] * 45
TWO_AT_A_TABLE = [[_face(0.25), _face(0.75)]] * 90


def _words(argv, flag):
    """What follows each `flag` in a command."""
    return [argv[i + 1] for i, word in enumerate(argv) if word == flag]


def _cuts(host):
    """The commands that made a clip."""
    return [argv for argv in host.ran if argv[0] == "ffmpeg" and argv[-1].endswith(".mp4")]


def _refused(led, cfg) -> RenderRefused:
    """Why the moment's clip was not cut. Neither gets a new row, and nothing half made stays."""
    before = led.moments["mom_1"].model_dump()
    with pytest.raises(RenderRefused) as e:
        render_moment(led, cfg, "mom_1")
    assert led.clips == {} and led.moments["mom_1"].model_dump() == before
    assert not list(cfg.clips.glob("*.part*")) and not (cfg.clips / f"{CID}.render.json").exists()
    return e.value


def test_render_moment_creates_the_moments_one_clip(tmp_path):
    cfg, led, _ = _seeded(tmp_path, render_attempts=2)
    led, clip = render_moment(led, cfg, "mom_1")
    assert list(led.clips) == [clip.id] == [CID] and clip.parent_id == "mom_1"
    assert (clip.state, clip.cut_seconds, clip.framing) == (ClipState.rendered, 18.0, "centre")
    assert (led.moments["mom_1"].state, led.moments["mom_1"].render_attempts) == (MomentState.clipped, 0)
    assert Path(clip.path) == cfg.clips / f"{CID}.mp4" and Path(clip.path).read_text() == "18.000"
    [line] = logged(cfg, "framed")
    assert (line["unit_id"], line["strategy"], line["spans"], line["content_type"]) == (CID, "centre", "1", "-")


# --- the command ---


def test_a_vertical_video_renders_with_the_same_command(tmp_path):
    """Nearly every video in the catalogue is 9:16. Its command is written out here, so that a change in it is a
    decision: another command means that every clip that waits in Review is cut again."""
    cfg, led, host = _seeded(tmp_path, source={"width": 1080, "height": 1920})
    led, clip = render_moment(led, cfg, "mom_1")
    video, picture = str(cfg.sources / "src_1.mp4"), "scale=1080:1920,setsar=1"
    encode = ["-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart"]
    assert host.ran[0] == [
        *["ffmpeg", "-y", "-ss", "10.000", "-i", video, "-to", "18.000", "-vf", picture],
        *encode,
        f"{clip.path}.part.mp4",  # ffmpeg takes the format from the last ending
    ]


def test_a_clip_shows_the_pick_and_nothing_else(tmp_path):
    """Neither the transcript nor a batch from the time when it was burned in changes the clip."""
    said = [talk_seg("a", start=9.3, end=12.0), talk_seg("b", start=25.0, end=28.4)]
    cfg, led, host = _seeded(tmp_path, source={"transcript": said, "language": "en", "batch_id": "b_1"}, hook="")
    led.add_batch(Batch(id="b_1", name="b", burn_subs=True))
    render_moment(led, cfg, "mom_1")
    [cut] = _cuts(host)
    assert (_words(cut, "-ss"), _words(cut, "-to"), _words(cut, "-vf")) == (["10.000"], ["18.000"], [MIDDLE])
    assert not list(cfg.clips.glob("*.ass"))


def test_a_window_ends_with_its_video(tmp_path):
    assert fit_window(10.0, 50.0, 30.0) == (10.0, 30.0) and fit_window(-1.0, 5.0, 30.0) == (0.0, 5.0)
    assert fit_window(10.0, 40.0, None) == fit_window(10.0, 40.0, 0.0) == (10.0, 40.0)  # nobody measured the video
    cfg, led, host = _seeded(tmp_path, source={"duration": 25.0})
    led, clip = render_moment(led, cfg, "mom_1")
    assert _words(_cuts(host)[0], "-to") == ["15.000"] and clip.cut_seconds == 15.0


def test_the_hook_is_burned_after_the_crop(tmp_path):
    cfg, led, host = _seeded(tmp_path, hook="wait for the drop")
    render_moment(led, cfg, "mom_1")
    assert _words(_cuts(host)[0], "-vf") == [f"{MIDDLE},subtitles='{cfg.clips / CID}.ass'"]
    assert "wait for the drop" in (cfg.clips / f"{CID}.ass").read_text() and logged(cfg, "hook_legibility") == []


def test_a_hook_that_is_hard_to_read_is_named(tmp_path):
    cfg, led, _ = _seeded(tmp_path, hook="wait for the absolutely incredible unbelievable final climactic drop here")
    render_moment(led, cfg, "mom_1")
    [line] = logged(cfg, "hook_legibility")
    assert line["warning"] == "about 4 lines at 100 px"


def test_several_ranges_play_in_order(tmp_path):
    ranges = [(10.0, 15.0), (30.0, 33.0), (50.0, 52.0)]
    cfg, led, host = _seeded(tmp_path, end=52, segments=ranges, hook="wait")
    led, clip = render_moment(led, cfg, "mom_1")
    [cut] = _cuts(host)
    assert (_words(cut, "-ss"), _words(cut, "-t")) == (["10.000", "30.000", "50.000"], ["5.000", "3.000", "2.000"])
    [graph] = _words(cut, "-filter_complex")
    assert graph.startswith(f"[0:v]{MIDDLE}[v0];[1:v]{MIDDLE}[v1];[2:v]{MIDDLE}[v2];")
    assert "[v0][0:a][v1][1:a][v2][2:a]concat=n=3:v=1:a=1[joined][aout];[joined]subtitles=" in graph
    assert _words(cut, "-map") == ["[vout]", "[aout]"] and _words(cut, "-fps_mode") == ["cfr"]
    assert (clip.cut_seconds, clip.framing) == (10.0, "centre") and logged(cfg, "framed")[0]["spans"] == "3"


def test_a_talk_with_one_range_cuts_between_the_speakers(tmp_path):
    said = [talk_seg("so tell me about your new record", start=10.0, end=20.0)]
    cfg, led, host = _seeded(tmp_path, env={"FANOPS_SMART_FRAMING": "1"}, source={"transcript": said}, end=20)
    _saw(cfg, 10, 20, TWO_WHO_TALK_IN_TURN)
    led, clip = render_moment(led, cfg, "mom_1")
    [cut] = _cuts(host)
    [first, second] = _words(cut, "-ss")
    assert first == "10.000" and 15.0 <= float(second) <= 15.4
    assert (
        sum(map(float, _words(cut, "-t"))) == pytest.approx(10.0) and "concat=n=2" in _words(cut, "-filter_complex")[0]
    )
    assert (clip.framing, clip.cut_seconds) == ("speakers", 10.0)
    [line] = logged(cfg, "framed")
    assert (line["content_type"], line["face_share"], line["centre"]) == ("multi-speaker-talk", "1.00", "0.25 0.75")


def test_each_range_of_a_joined_clip_is_framed_for_itself(tmp_path):
    said = [talk_seg("so tell me about your new record", start=10.0, end=50.0)]
    two = [(10.0, 20.0), (30.0, 40.0)]
    cfg, led, host = _seeded(tmp_path, env={"FANOPS_SMART_FRAMING": "1"}, source={"transcript": said}, segments=two)
    _saw(cfg, 10, 20, TWO_AT_A_TABLE)
    _saw(cfg, 30, 40, [[]] * 90)
    led, clip = render_moment(led, cfg, "mom_1")
    [graph] = _words(_cuts(host)[0], "-filter_complex")
    assert "vstack=inputs=2[v0];" in graph and f"[1:v]{MIDDLE}[v1];" in graph
    assert clip.framing == "stack+centre" and logged(cfg, "framed")[0]["centre"] == "0.28/0.72+0.50"


# --- the stamp ---


def _cut_twice(tmp_path, *, env=None, source=None, **changed) -> int:
    """How often ffmpeg runs when the moment is cut again after this change."""
    cfg, led, host = _seeded(tmp_path, hook="wait")
    render_moment(led, cfg, "mom_1")
    host.ran.clear()
    again = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0", **(env or {})}, host=host)
    led.sources["src_1"] = led.sources["src_1"].model_copy(update=source or {})
    led.moments["mom_1"] = led.moments["mom_1"].model_copy(update=changed)
    render_moment(led, again, "mom_1")
    return len(_cuts(host))


@pytest.mark.parametrize(
    ("change", "cuts"),
    [
        ({}, 0),
        ({"reason": "another", "transcript_excerpt": "what is said"}, 0),
        ({"source": {"source_path": "/moved/src_1.mp4"}}, 0),
        ({"start": 11.0}, 1),
        ({"end": 27.0}, 1),
        ({"segments": [(10.0, 12.0), (14.0, 20.0)]}, 1),
        ({"hook": "wait for it"}, 1),
        ({"env": {"FANOPS_SUBTITLE_FONT": "Helvetica"}}, 1),
        ({"source": {"width": 1080, "height": 1920}}, 1),
    ],
    ids=["nothing", "what it says", "the video's folder", "start", "end", "ranges", "hook", "font", "crop"],
)
def test_the_fingerprint_changes_with_any_argument(tmp_path, change, cuts):
    assert _cut_twice(tmp_path, **change) == cuts


@pytest.mark.parametrize("stamp", ['{"fp": "of an earlier fanops"}', "{broken", None])
def test_a_clip_nobody_can_tell_the_command_of_is_cut_again(tmp_path, stamp):
    cfg, led, host = _seeded(tmp_path)
    cfg.clips.mkdir(parents=True)
    (cfg.clips / f"{CID}.mp4").write_text("an earlier file")
    if stamp:
        (cfg.clips / f"{CID}.render.json").write_text(stamp)
    render_moment(led, cfg, "mom_1")
    assert len(_cuts(host)) == 1 and len(logged(cfg, "stamp_unreadable")) == (stamp == "{broken")


def test_a_clip_that_is_cut_again_keeps_its_captions(tmp_path):
    cfg, led, _ = _seeded(tmp_path)
    said = {"a/tiktok": {"caption": "Hear this."}}
    row = {"id": CID, "parent_id": "mom_1", "path": "/old.mp4", "meta_captions": said, "media_url": "https://h/old.mp4"}
    led.add_clip(Clip(**row, state=ClipState.queued, cut_seconds=25.0))
    _, clip = render_moment(led, cfg, "mom_1")
    assert (clip.state, clip.meta_captions, clip.cut_seconds) == (ClipState.queued, said, 18.0)
    assert clip.media_url is None  # the uploaded copy is the old file
    led.set_clip_state(CID, ClipState.error, error_reason="ffmpeg rc=1")
    _, clip = render_moment(led, cfg, "mom_1")
    assert (clip.state, clip.error_reason) == (ClipState.captioned, None)


# --- no clip ---

RANGES = pytest.mark.parametrize("segments", [[], [(2.0, 8.0), (20.0, 26.0)]], ids=["one range", "two ranges"])


@RANGES
def test_a_short_file_is_not_a_clip(tmp_path, segments):
    """ffmpeg can exit 0 and leave half a clip, for example of a video file that breaks off."""
    cfg, led, _ = _seeded(tmp_path, run=video_tools(lambda cut: cut / 2), start=2, end=14, segments=segments)
    earlier = cfg.clips / f"{CID}.mp4"
    earlier.parent.mkdir(parents=True)
    earlier.write_bytes(b"EARLIER")
    refused = _refused(led, cfg)
    assert (refused.kind, str(refused)) == ("failed", "the clip is 6.00 s long instead of 12.00 s")
    assert earlier.read_bytes() == b"EARLIER"  # the short file replaced nothing


@RANGES
def test_a_clip_may_miss_its_window_by_a_few_frames(tmp_path, segments):
    cfg, led, _ = _seeded(tmp_path, run=video_tools(lambda cut: cut - 0.4), start=2, end=14, segments=segments)
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered and Path(clip.path).read_text() == "11.600"


@pytest.mark.parametrize("missing", ["ffmpeg", "ffprobe"])
def test_without_its_programs_a_clip_waits(tmp_path, missing):
    cfg, led, _ = _seeded(tmp_path, run={**video_tools(), missing: None})
    refused = _refused(led, cfg)
    assert refused.kind == "toolchain" and missing in str(refused)


@pytest.mark.parametrize("hook", ["wait for it", ""])
def test_a_clip_is_not_cut_without_its_hook(tmp_path, hook):
    tools = video_tools()

    def ffmpeg(argv, **kw):  # one that cannot draw text
        return " .. scale  V->V  Scale" if "-filters" in argv else tools["ffmpeg"](argv, **kw)

    cfg, led, _ = _seeded(tmp_path, run={**tools, "ffmpeg": ffmpeg}, hook=hook)
    if hook:
        refused = _refused(led, cfg)
        assert refused.kind == "toolchain" and "cannot draw text" in str(refused)
    else:
        assert render_moment(led, cfg, "mom_1")[1].state is ClipState.rendered


def _broken(argv, **_):
    """It writes half a file and fails."""
    Path(argv[-1]).write_bytes(b"HALF")
    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom: no such filter")


@pytest.mark.parametrize(
    ("graph", "segments", "saw"),
    [("single", [], []), ("stack", [], TWO_AT_A_TABLE), ("segments", [(10.0, 20.0), (22.0, 25.0)], [])],
)
def test_a_refused_stack_is_a_failed_render(tmp_path, graph, segments, saw):
    """There is one cut, the one asked for. A plainer one in its place would not be what Review promises."""
    said = [talk_seg("so tell me about your new record", start=10.0, end=20.0)]
    look = {"FANOPS_SMART_FRAMING": "1"} if saw else {}
    cfg, led, host = _seeded(
        tmp_path, run={"ffmpeg": _broken}, env=look, source={"transcript": said}, end=20, segments=segments
    )
    _saw(cfg, 10, 20, saw)
    refused = _refused(led, cfg)
    assert (refused.kind, str(refused)) == ("failed", f"ffmpeg rc=1 graph={graph}")
    assert refused.stderr_tail == "boom: no such filter" and len(host.ran) == 1
    assert logged(cfg, "render_failed") == []  # who asked for the clip logs what it does about it


@pytest.mark.parametrize("ffmpeg", [writes(b""), 0], ids=["an empty file", "no file"])
def test_an_ffmpeg_that_reports_success_and_makes_nothing(tmp_path, ffmpeg):
    cfg, led, _ = _seeded(tmp_path, run={"ffmpeg": ffmpeg})
    assert _refused(led, cfg).kind == "failed"


def test_an_ffmpeg_that_hangs_is_a_failed_cut(tmp_path):
    def hung(argv, *, timeout, **_):
        Path(argv[-1]).write_bytes(b"HALF")
        raise subprocess.TimeoutExpired(argv, timeout, stderr=b"frame= 12")

    cfg, led, _ = _seeded(tmp_path, run={"ffmpeg": hung})
    refused = _refused(led, cfg)
    assert (refused.kind, str(refused)) == ("failed", "ffmpeg timed out after 600s")
    assert refused.stderr_tail == "frame= 12"


def test_whoever_wants_a_clip_that_is_being_cut_is_told_so(tmp_path):
    """One clip, one ffmpeg. The second does not wait for the first."""
    tools, second = video_tools(), []

    def ffmpeg(argv, **kw):
        with pytest.raises(RenderRefused) as e:
            render_moment(led, cfg, "mom_1")
        second.append(e.value.kind)
        return tools["ffmpeg"](argv, **kw)

    cfg, led, host = _seeded(tmp_path, run={**tools, "ffmpeg": ffmpeg})
    _, clip = render_moment(led, cfg, "mom_1")
    assert second == ["busy"] and sum(host.slept) < 1
    assert [argv[0] for argv in host.ran] == ["ffmpeg", "ffprobe"] and clip.state is ClipState.rendered


# --- the real ffmpeg ---


def _ffprobe(file, *what) -> list[str]:
    said = ["ffprobe", "-v", "error", *what, "-of", "default=nw=1:nk=1", file]
    return subprocess.run(said, check=True, capture_output=True, text=True).stdout.split()


@pytest.mark.integration
@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="real ffmpeg/ffprobe required")
def test_joined_ranges_play_without_a_gap_and_with_their_sound(tmp_path):
    """Where two ranges are joined, ffmpeg leaves a frame open. Unless it is filled, the clip plays slower than its video."""
    video = str(tmp_path / "x.mp4")
    inputs = ["-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=20", "-f", "lavfi", "-i", "sine=duration=20"]
    subprocess.run(["ffmpeg", "-v", "error", *inputs, "-c:v", "libx264", "-c:a", "aac", video], check=True)
    cfg = Config(tmp_path, env=TOOLS | {"FANOPS_SMART_FRAMING": "0"})
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=video, width=1280, height=720, duration=20.0))
    ranges = [(1.0, 3.0), (6.0, 8.0), (12.5, 14.5)]
    window = {"id": "mom_1", "parent_id": "src_1", "start": 1, "end": 14.5, "reason": "r", "segments": ranges}
    led.add_moment(Moment(**window, state=MomentState.decided))
    _, clip = render_moment(led, cfg, "mom_1")
    times = [float(t) for t in _ffprobe(clip.path, "-select_streams", "v:0", "-show_entries", "frame=pts_time")]
    assert len(times) >= 179 and max(b - a for a, b in pairwise(sorted(times))) < 1.5 / 30
    [picture, sound] = [float(t) for t in _ffprobe(clip.path, "-show_entries", "stream=duration")]
    assert picture == pytest.approx(6.0, abs=0.1) and sound == pytest.approx(picture, abs=0.1)
    assert _ffprobe(clip.path, "-select_streams", "v:0", "-show_entries", "stream=width,height") == ["1080", "1920"]
