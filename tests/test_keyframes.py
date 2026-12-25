"""Frames of the source video, taken inside a moment's window. No ffmpeg, a hanging one or a frame it cannot read costs
frames and never the run."""

import subprocess
from pathlib import Path

import pytest

from fanops.config import Config
from fanops.keyframes import extract_frames_grid, extract_keyframes
from tests.fakes import FakeHost, writes

JPG = writes(b"JPG")


def _cfg(tmp_path, ffmpeg):
    return Config(tmp_path, host=FakeHost(run={"ffmpeg": ffmpeg}))


def _grid(frames):
    """One pass that leaves `frames` numbered pictures."""

    def ffmpeg(argv, **_):
        for i in range(frames):
            Path(argv[-1].replace("%05d", f"{i:05d}")).write_bytes(b"JPG")
        return 0

    return ffmpeg


def test_extracts_count_frames_within_window(tmp_path):
    cfg = _cfg(tmp_path, JPG)
    out = extract_keyframes(cfg, "src_1", "/src/a.mp4", 10.0, 22.0, count=3)
    assert len(out) == 3 and all(Path(p).exists() for p in out)
    for cmd in cfg.host.ran:  # one frame each, at a time strictly inside the window
        assert cmd[0] == "ffmpeg" and "-frames:v" in cmd and cmd[cmd.index("-i") + 1] == "/src/a.mp4"
        assert 10.0 < float(cmd[cmd.index("-ss") + 1]) < 22.0


def test_partial_failure_keeps_the_frames_that_worked(tmp_path):
    cfg = _cfg(tmp_path, [JPG, 1, JPG])
    assert len(extract_keyframes(cfg, "src_1", "/src/a.mp4", 0.0, 30.0, count=3)) == 2


def test_a_window_is_read_once(tmp_path):
    """Another window or another count is another set of pictures. A window that gave none is read again."""
    cfg = _cfg(tmp_path, [1, JPG, *[JPG] * 5])
    assert extract_keyframes(cfg, "src_1", "/src/a.mp4", 0.0, 7.0, count=1) == []
    first = extract_keyframes(cfg, "src_1", "/src/a.mp4", 0.0, 7.0, count=1)
    assert len(first) == 1 and extract_keyframes(cfg, "src_1", "/src/a.mp4", 0.0, 7.0, count=1) == first
    other = extract_keyframes(cfg, "src_1", "/src/a.mp4", 0.0, 12.0, count=1)
    three = extract_keyframes(cfg, "src_1", "/src/a.mp4", 0.0, 7.0, count=3)
    assert len(cfg.host.ran) == 1 + 1 + 1 + 3 and len({*first, *other, *three}) == 5


def test_grid_single_pass_returns_sorted_frames(tmp_path):
    cfg = _cfg(tmp_path, _grid(6))
    out = extract_frames_grid(cfg, "/src/a.mp4", 10.0, 22.0, fps=4.0, out_dir=tmp_path, width=960)
    assert len(out) == 6 and out == sorted(out) and all(Path(p).exists() for p in out)  # index is order in time
    (cmd,) = cfg.host.ran
    assert cmd[0] == "ffmpeg" and cmd[cmd.index("-i") + 1] == "/src/a.mp4" and "%05d" in cmd[-1]
    vf = cmd[cmd.index("-vf") + 1]
    assert "fps=4.0" in vf and "scale=960" in vf


@pytest.mark.parametrize("ffmpeg", [None, subprocess.TimeoutExpired("ffmpeg", 30)], ids=["not installed", "hangs"])
def test_no_frames_without_a_working_ffmpeg(tmp_path, ffmpeg):
    cfg = _cfg(tmp_path, ffmpeg)
    assert extract_keyframes(cfg, "src_1", "/src/a.mp4", 0.0, 12.0, count=3) == []
    assert extract_frames_grid(cfg, "/src/a.mp4", 0.0, 12.0, fps=4.0, out_dir=tmp_path) == []


@pytest.mark.parametrize(("start", "end"), [(5.0, 5.0), (9.0, 3.0)])
def test_an_empty_or_inverted_window_has_no_frames(tmp_path, start, end):
    cfg = _cfg(tmp_path, _grid(1))
    assert extract_keyframes(cfg, "src_1", "/src/a.mp4", start, end, count=3) == []
    assert extract_frames_grid(cfg, "/src/a.mp4", start, end, fps=4.0, out_dir=tmp_path) == []
    assert cfg.host.ran == []
