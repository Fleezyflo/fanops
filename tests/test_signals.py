"""Where something happens in a video (`signals.detect_signals`): ffmpeg says it in one run, and a file keeps it."""

import json
import subprocess

import pytest

from fanops.config import Config
from fanops.errors import ToolchainMissingError
from fanops.ledger import Ledger
from fanops.models import Source, SourceState
from fanops.signals import detect_signals, filter_peaks_by_intensity, peaks_of
from tests.conftest import TOOLS
from tests.fakes import FakeHost
from tests.fixtures.ffmpeg_stderr import logged

# What ffmpeg says about twelve seconds: a silence that ends at 4.0, where the sound is loud, one that ends at 10.0, where it is
# quiet, and a cut to another scene at 1.2. The lines of the picture and of the sound come in any order.
SAID = """\
[Parsed_ametadata_2 @ 0x1] frame:0    pts:0       pts_time:0
[Parsed_ametadata_2 @ 0x1] lavfi.astats.Overall.RMS_level=-inf
[Parsed_scdet_0 @ 0x2] lavfi.scd.score: 30.000, lavfi.scd.time: 1.2
[silencedetect @ 0x3] silence_start: 2.5
[Parsed_ametadata_2 @ 0x1] frame:172  pts:176128  pts_time:3.99
[silencedetect @ 0x3] silence_end: 4.0 | silence_duration: 1.5
[Parsed_ametadata_2 @ 0x1] lavfi.astats.Overall.RMS_level=-7.100000
[Parsed_ametadata_2 @ 0x1] frame:174  pts:178176  pts_time:4.03
[Parsed_ametadata_2 @ 0x1] lavfi.astats.Overall.RMS_level=-20.000000
[silencedetect @ 0x3] silence_end: 10.0 | silence_duration: 0.8
[Parsed_ametadata_2 @ 0x1] frame:430  pts:440320  pts_time:10.01
[Parsed_ametadata_2 @ 0x1] lavfi.astats.Overall.RMS_level=-45.500000
"""
PEAKS = [
    {"t": 1.2, "kind": "scene_cut", "score": 0.3},
    {"t": 4.0, "kind": "speech_resume", "score": 0.9533, "energy": 0.9533},
    {"t": 10.0, "kind": "speech_resume", "score": 0.1, "energy": 0.1},
]


def _says(text: str):
    return lambda argv, **_: subprocess.CompletedProcess(argv, 0, stdout="", stderr=text)


def _measured(tmp_path, ffmpeg=None, *, kept: str | None = None, **video) -> tuple[Config, Source]:
    """One transcribed video, measured by this ffmpeg. `kept` is the file of an earlier run."""
    host = FakeHost(run={"ffmpeg": ffmpeg or _says(SAID), "ffprobe": "width=1920\nheight=1080\nduration=12.0\n"})
    cfg = Config(tmp_path, env={}, host=host)
    if kept is not None:
        (cfg.agent_io / "signals").mkdir(parents=True)
        (cfg.agent_io / "signals" / "src_1.json").write_text(kept)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/videos/x.mp4", state=SourceState.transcribed, attempts=2, **video))
    detect_signals(led, cfg, "src_1")
    return cfg, led.sources["src_1"]


def _kept(cfg: Config) -> dict:
    return json.loads((cfg.agent_io / "signals" / "src_1.json").read_text())


def test_silences_that_end_and_cuts_become_peaks(tmp_path):
    cfg, src = _measured(tmp_path)
    assert src.signal_peaks == PEAKS
    assert (src.state, src.attempts, src.duration) == (SourceState.signalled, 0, 12.0)  # ffprobe says how long it is
    assert _kept(cfg) == {"v": 3, "peaks": PEAKS, "duration": 12.0}
    [line] = logged(cfg, "measured")
    assert (line["stage"], line["unit_id"], line["peaks"]) == ("signals", "src_1", "3")


def test_a_video_is_measured_once(tmp_path):
    kept = json.dumps({"v": 3, "peaks": PEAKS[:1], "duration": 12.0})
    cfg, src = _measured(tmp_path, kept=kept)
    assert cfg.host.ran == [] and src.signal_peaks == PEAKS[:1] and src.state is SourceState.signalled


@pytest.mark.parametrize(
    "kept", ['{"peaks": [], "duration": 12.0}', '{"v": 2, "peaks": []}', "{broken", '{"v": 3}', "[]"]
)
def test_a_file_that_cannot_be_used_is_made_again(tmp_path, kept):
    cfg, src = _measured(tmp_path, kept=kept)
    assert src.signal_peaks == PEAKS and _kept(cfg)["v"] == 3


def test_a_video_full_of_flashes_keeps_its_strongest_peaks():
    said = "".join(f"[scdet] lavfi.scd.score: {10 + n % 50}, lavfi.scd.time: {n}\n" for n in range(1000))
    peaks = peaks_of(said)
    assert len(peaks) == 400 and [p["t"] for p in peaks] == sorted(p["t"] for p in peaks)
    assert min(p["score"] for p in peaks) == pytest.approx(0.4)


def test_the_run_gets_as_long_as_the_video_needs(tmp_path):
    waited = []

    def ffmpeg(argv, *, timeout, **_):
        waited.append(timeout)
        return 0

    _measured(tmp_path / "short", ffmpeg, duration=30.0)
    _measured(tmp_path / "long", ffmpeg, duration=1455.0)
    assert waited == [600.0, 5820.0]


def test_an_ffmpeg_that_hangs_or_is_missing_stops_the_video(tmp_path):
    """The video gets a kind for each (`Ledger.source_failed`)."""

    def hangs(argv, *, timeout, **_):
        raise subprocess.TimeoutExpired(argv, timeout)

    with pytest.raises(subprocess.TimeoutExpired):
        _measured(tmp_path / "hangs", hangs)

    def missing(argv, **_):
        raise FileNotFoundError(2, "No such file or directory", "ffmpeg")

    with pytest.raises(ToolchainMissingError, match="ffmpeg cannot be started"):
        _measured(tmp_path / "missing", missing)


@pytest.mark.integration
def test_one_pass_gives_all_three(tmp_path):
    """On a real video: red, then blue at 3.0, with a tone that is silent from 2.0 to 3.5. The numbers are those that three runs
    of ffmpeg, one for each question, found in it until December 2026."""
    video = str(tmp_path / "x.mp4")
    picture = "color=red:s=320x180:r=25:d=3[a];color=blue:s=320x180:r=25:d=3[b];[a][b]concat"
    tone = "aevalsrc='if(between(t,2,3.5),0,0.4*sin(2*PI*440*t))':d=6:s=44100"
    inputs = ["-f", "lavfi", "-i", picture, "-f", "lavfi", "-i", tone]
    subprocess.run(["ffmpeg", "-v", "error", *inputs, "-c:v", "libx264", "-c:a", "aac", video], check=True)
    cfg = Config(tmp_path, env=TOOLS)
    ran, run = [], cfg.host.run
    cfg.host.run = lambda argv, **kw: ran.append(argv[0]) or run(argv, **kw)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=video, state=SourceState.transcribed, duration=6.0))
    detect_signals(led, cfg, "src_1")
    assert ran == ["ffmpeg"]
    cut, resumed = led.sources["src_1"].signal_peaks
    assert (cut["kind"], cut["t"], cut["score"]) == ("scene_cut", 3.0, pytest.approx(0.1562, abs=0.01))
    assert (resumed["kind"], resumed["t"]) == ("speech_resume", pytest.approx(3.5, abs=0.02))
    assert resumed["score"] == resumed["energy"] == pytest.approx(0.8678, abs=0.01)


# --- the peaks for an account that wants loud or calm moments ---

FOUR = [{"t": float(n), "kind": "speech_resume", "score": score} for n, score in enumerate((0.15, 0.45, 0.70, 0.95))]


@pytest.mark.parametrize(
    ("wants", "scores"),
    [("high", [0.70, 0.95]), ("low", [0.15, 0.45]), ("neutral", [0.15, 0.45, 0.70, 0.95]), (None, None)],
)
def test_an_account_that_wants_loud_moments_gets_the_loud_peaks(wants, scores):
    assert [p["score"] for p in filter_peaks_by_intensity(FOUR, wants)] == (scores or [p["score"] for p in FOUR])
    assert filter_peaks_by_intensity([], wants) == []
