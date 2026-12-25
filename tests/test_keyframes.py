"""The stills of a video that a question to the model shows, taken inside a moment's window. No ffmpeg, a hanging one or a picture
it cannot take costs stills and never the question."""

import subprocess
import threading
import time
from pathlib import Path

import pytest

from fanops.config import Config
from fanops.keyframes import extract_keyframes
from tests.fakes import FakeHost, writes

JPG = writes(b"JPG")
HANGS = subprocess.TimeoutExpired("ffmpeg", 30)


def _cfg(tmp_path, ffmpeg):
    return Config(tmp_path, host=FakeHost(run={"ffmpeg": ffmpeg}))


def _stills(cfg, *, source="src_1", start=0.0, end=7.0, count=3) -> list[str]:
    return extract_keyframes(cfg, source, "/src/a.mp4", start, end, count=count)


def test_extracts_count_frames_within_window(tmp_path):
    cfg = _cfg(tmp_path, JPG)
    out = _stills(cfg, start=10.0, end=22.0)
    assert len(out) == 3 and all(Path(p).exists() for p in out)
    for cmd in cfg.host.ran:  # one picture each, at a time strictly inside the window
        assert cmd[0] == "ffmpeg" and "-frames:v" in cmd and cmd[cmd.index("-i") + 1] == "/src/a.mp4"
        assert 10.0 < float(cmd[cmd.index("-ss") + 1]) < 22.0


def test_partial_failure_keeps_the_frames_that_worked(tmp_path):
    assert len(_stills(_cfg(tmp_path, [JPG, 1, JPG]))) == 2


def test_a_window_is_read_once(tmp_path):
    """Another video, another window or another count is another set of pictures. A window that gave none is read again."""
    cfg = _cfg(tmp_path, [1, JPG, *[JPG] * 6])
    assert _stills(cfg, count=1) == []
    first = _stills(cfg, count=1)
    assert len(first) == 1 and _stills(cfg, count=1) == first
    others = [*_stills(cfg, count=1, end=12.0), *_stills(cfg, count=1, source="src_2"), *_stills(cfg)]
    assert len(cfg.host.ran) == 1 + 1 + 1 + 1 + 3 and len({*first, *others}) == 6


def test_a_window_that_broke_off_is_read_again_in_full(tmp_path):
    cfg = _cfg(tmp_path, [JPG, HANGS, *[JPG] * 3])
    assert _stills(cfg) == []
    assert len(_stills(cfg)) == 3 and len(cfg.host.ran) == 2 + 3


def test_two_that_want_the_same_window_run_ffmpeg_once(tmp_path):
    """The second waits for the first and finds its pictures."""
    cfg, ran = Config(root=tmp_path), []

    def ffmpeg(argv, **_):
        ran.append(argv)
        time.sleep(0.2)
        Path(argv[-1]).write_bytes(b"JPG")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    cfg.host.run = ffmpeg
    found = {}
    both = [threading.Thread(target=lambda n=n: found.update({n: _stills(cfg, count=1)})) for n in (1, 2)]
    for one in both:
        one.start()
    for one in both:
        one.join(timeout=10.0)
    assert len(ran) == 1 and found[1] == found[2] != []


@pytest.mark.parametrize("ffmpeg", [None, HANGS], ids=["not installed", "hangs"])
def test_no_frames_without_a_working_ffmpeg(tmp_path, ffmpeg):
    assert _stills(_cfg(tmp_path, ffmpeg)) == []


@pytest.mark.parametrize(("start", "end"), [(5.0, 5.0), (9.0, 3.0)])
def test_an_empty_or_inverted_window_has_no_frames(tmp_path, start, end):
    cfg = _cfg(tmp_path, JPG)
    assert _stills(cfg, start=start, end=end) == [] and cfg.host.ran == []
