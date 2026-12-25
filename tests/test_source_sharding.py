"""A video longer than 45 minutes comes in as parts of about 25 minutes, each cut in a silence."""

import subprocess
from pathlib import Path

import pytest

from fanops.config import Config
from fanops.ingest import ingest_drops
from fanops.ingest_shard import _shard_silence_cmd, _stem_is_shard_part, shard_points
from fanops.ledger import Ledger
from tests._require_e2e import skip_or_fail
from tests.conftest import run_cli
from tests.fakes import FakeHost, video_tools
from tests.fixtures.ffmpeg_stderr import STDERR, logged

SILENCE = "[silencedetect @ 0x1] silence_start: {}\n[silencedetect @ 0x1] silence_end: {} | silence_duration: 20\n"


def _drop(tmp_path, name: str, seconds: int, **run) -> Config:
    """A video of this length lies in the inbox."""
    cfg = Config(tmp_path, env={}, host=FakeHost(run={**video_tools(), **run}))
    cfg.inbox.mkdir(parents=True)
    (cfg.inbox / name).write_text(str(seconds))
    return cfg


def _left(cfg) -> list[str]:
    return [f.name for f in cfg.inbox.iterdir() if f.is_file()]


def test_a_long_video_comes_in_as_parts(tmp_path):
    cfg = _drop(tmp_path, "long.mov", 2800)
    led, _ = ingest_drops(Ledger.load(cfg), cfg, origin="upload", batch_id="batch_named")
    came = {(s.duration, s.degraded_reason, s.source_origin) for s in led.sources.values()}
    assert came == {(1500.0, None, "upload"), (1300.0, None, "upload")}
    assert _left(cfg) == [] and len(list((cfg.inbox / ".ingested").iterdir())) == 3


@pytest.mark.parametrize(("name", "seconds"), [("short.mp4", 2700), ("long-p01.mp4", 2800)], ids=["45 min", "a part"])
def test_a_video_that_is_not_split(tmp_path, name, seconds):
    cfg = _drop(tmp_path, name, seconds)
    run_cli(cfg, "run")
    assert [s.duration for s in Ledger.load(cfg).sources.values()] == [seconds]
    assert not any(argv[0] == "ffmpeg" for argv in cfg.host.ran)


def test_a_long_video_that_cannot_be_split_comes_in_whole_and_says_why(tmp_path):
    cuts = []

    def ffmpeg(argv, **_):
        if "copy" not in argv:
            return ""
        cuts.append(Path(argv[-1]))
        cuts[-1].write_bytes(b"half a part")
        return 0 if len(cuts) == 1 else subprocess.CompletedProcess(argv, 254, "", STDERR)

    cfg = _drop(tmp_path, "long.mov", 2800, ffmpeg=ffmpeg)
    run_cli(cfg, "run")
    [source] = Ledger.load(cfg).sources.values()
    assert (source.duration, source.degraded_reason) == (2800.0, "shard_failed")
    [line] = logged(cfg, "shard_failed")
    assert (line["unit_id"], line["level"], line["why"]) == ("long.mov", "error", STDERR[-800:].replace("\n", " "))
    assert _left(cfg) == [] and [c.suffix for c in cuts] == [".part", ".part"]


@pytest.mark.parametrize(
    ("silences", "cut"),
    [([(1440, 1460)], 1450.0), ([(1440, 1460), (1500, 1540)], 1520.0), ([(1300, 1320)], 1500.0), ([], 1500.0)],
    ids=["near by", "the longest one near by", "too far away", "none"],
)
def test_a_cut_falls_into_a_silence(silences, cut):
    said = "".join(SILENCE.format(*s) for s in silences)
    host = FakeHost(run={"ffmpeg": lambda argv, **_: subprocess.CompletedProcess(argv, 0, "", said)})
    assert shard_points(host, Path("/v/long.mp4"), 3000.0) == [cut]


def test_stem_is_shard_part():
    assert _stem_is_shard_part("foo-p01") is True
    assert _stem_is_shard_part("foo-p99") is True
    assert _stem_is_shard_part("foo-p1") is False
    assert _stem_is_shard_part("long") is False


def test_shard_silence_cmd_includes_vn():
    cmd = _shard_silence_cmd(Path("/x.mp4"))
    assert "-vn" in cmd
    assert "silencedetect=noise=-35dB:d=1.5" in cmd


@pytest.mark.integration
def test_a_real_video_of_46_minutes_is_cut_in_the_silence(tmp_path):
    cfg = Config(tmp_path, env={})
    video = cfg.inbox / "talk.mp4"
    video.parent.mkdir(parents=True)
    sound = "sine=frequency=300:sample_rate=8000:duration=2760,volume=0:enable='between(t,1520,1530)'"
    call = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=64x64:rate=1:duration=2760", "-f", "lavfi"]
    call += ["-i", sound, "-g", "5", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "alac", str(video)]
    made = subprocess.run(call, capture_output=True, text=True)
    if made.returncode != 0:
        skip_or_fail(f"ffmpeg unavailable: {made.stderr[:200]}")
    run_cli(cfg, "run")
    second, first = sorted(s.duration for s in Ledger.load(cfg).sources.values())
    assert 1520 <= first <= 1530 and 1230 <= second <= 1240
