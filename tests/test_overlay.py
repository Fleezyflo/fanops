"""The hook that is burned into a clip: its subtitle file, the filter that draws it, and the question whether this Mac's ffmpeg can.
What libass makes of the file is `tests/integration/test_hook_direction.py`."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fanops.overlay import ffmpeg_has_textfilter, hook_ass, hook_legibility_warnings, subtitles_vf
from tests.fakes import FakeHost, video_tools

FONT = "Arial Unicode MS"


def _style(ass: str) -> dict[str, str]:
    """The hook's style, by the names of its `Format` line."""
    lines = ass.splitlines()
    names = next(line for line in lines if line.startswith("Format: Name")).removeprefix("Format: ").split(", ")
    [style] = [line.removeprefix("Style: ").split(",") for line in lines if line.startswith("Style: ")]
    assert len(names) == len(style)
    return dict(zip(names, style, strict=True))


def _event(ass: str) -> tuple[str, str, str]:
    """From when to when the hook is shown, and what it says."""
    [line] = [line for line in ass.splitlines() if line.startswith("Dialogue: ")]
    _, start, end, style, *_, text = line.removeprefix("Dialogue: ").split(",", 9)
    assert style == "HOOK"
    return start, end, text


def test_the_hook_is_white_with_a_black_edge_in_the_middle():
    style = _style(hook_ass("WATCH THIS", 6.0, FONT))
    assert (style["Fontname"], style["PrimaryColour"], style["OutlineColour"]) == (FONT, "&H00FFFFFF", "&H00000000")
    assert (style["BorderStyle"], style["Alignment"], style["MarginV"]) == ("1", "5", "0")  # an edge and no box
    assert style["Encoding"] == "-1"  # libass finds out in which direction the line runs


@pytest.mark.parametrize(("clip", "end"), [(18.0, "0:00:02.50"), (1.2, "0:00:01.20")])
def test_the_hook_stands_from_the_first_picture_on(clip, end):
    assert _event(hook_ass("WATCH THIS", clip, FONT)) == ("0:00:00.00", end, "{\\fad(0,200)}WATCH THIS")


@pytest.mark.parametrize(
    ("hook", "drawn"),
    [
        ("drop {these}", "drop these"),  # braces would hide what is between them
        ("two\nlines\r\nor three", "two\\Nlines\\Nor three"),
        ("first, then second", "first, then second"),
        ("مرحبا بالعالم", "مرحبا بالعالم"),
    ],
)
def test_the_hook_is_drawn_as_it_was_written(hook, drawn):
    assert _event(hook_ass(hook, 6.0, FONT))[2] == "{\\fad(0,200)}" + drawn


@pytest.mark.parametrize(
    ("hook", "size", "warnings"),
    [
        ("wait for the drop", 138, []),
        ("been through the worst, came up anyway", 112, []),  # smaller, so that it stays on two lines
        ("wait for the absolutely incredible unbelievable final climactic drop here", 100, ["about 4 lines at 100 px"]),
        ("a" * 40, 106, ["a word of 40 letters is wider than the card"]),
    ],
)
def test_a_long_hook_is_smaller_and_one_that_is_too_long_is_named(hook, size, warnings):
    assert _style(hook_ass(hook, 6.0, FONT))["Fontsize"] == str(size)
    assert hook_legibility_warnings(hook) == warnings


@pytest.mark.parametrize(
    ("path", "quoted"),
    [
        ("/a/b c.ass", "/a/b c.ass"),
        ("/weird:dir/x,y.ass", "/weird\\:dir/x\\,y.ass"),
        ("/clips/it's a clip.ass", "/clips/it'\\''s a clip.ass"),
    ],
)
def test_the_filter_names_the_file_whatever_its_folder_is_called(path, quoted):
    assert subtitles_vf(Path(path)) == f"subtitles='{quoted}'"


def test_ffmpeg_is_asked_once_whether_it_can_draw_text():
    host = FakeHost(run=video_tools())
    assert ffmpeg_has_textfilter(host) and ffmpeg_has_textfilter(host)
    assert len(host.ran) == 1  # a render does not start ffmpeg twice
    assert not ffmpeg_has_textfilter(FakeHost(run={"ffmpeg": " .. scale  V->V  Scale"}))  # another Mac, its own answer


def _hung(argv, *, timeout, **_):
    raise subprocess.TimeoutExpired(argv, timeout)


@pytest.mark.parametrize("ffmpeg", [None, 1, _hung], ids=["not installed", "broken", "hangs"])
def test_an_ffmpeg_that_gives_no_answer_is_asked_again(ffmpeg):
    """A process runs for days: one hang must not stop every clip with a hook that comes after it."""
    host = FakeHost(run={"ffmpeg": ffmpeg})
    assert ffmpeg_has_textfilter(host) is False
    host.programs = dict(video_tools())
    assert ffmpeg_has_textfilter(host) is True
