"""How libass sets the hook. The required CI job `render smoke` runs this."""

import subprocess

import pytest

from fanops.host import Host
from fanops.overlay import ffmpeg_has_textfilter, hook_ass, subtitles_vf
from tests.conftest import TOOLS

FONT = "Arial Unicode MS"  # the default of `Config.subtitle_font`; where it is missing, libass takes one that has the letters


def _letters(tmp_path, hook) -> list[int]:
    """Burn the hook into a black picture. How wide each part of the line is that no gap divides, from left to right."""
    file = tmp_path / "hook.ass"
    file.write_text(hook_ass(hook, 6.0, FONT), encoding="utf-8")
    black = ["-f", "lavfi", "-i", "color=c=black:s=1080x1920:d=1"]
    gray = ["-vf", f"{subtitles_vf(file)},format=gray", "-frames:v", "1", "-f", "rawvideo", "-"]
    picture = subprocess.run(["ffmpeg", "-v", "error", *black, *gray], check=True, capture_output=True).stdout
    assert len(picture) == 1080 * 1920
    white = [any(picture[x + 1080 * y] > 200 for y in range(800, 1120)) for x in range(1080)]
    parts = "".join("#" if column else " " for column in white).split()
    return [len(part) for part in parts]


@pytest.mark.integration
def test_an_end_sign_stands_on_the_left(tmp_path):
    """An Arabic line runs from right to left, so what ends it stands on its left."""
    if not ffmpeg_has_textfilter(Host(TOOLS)):
        pytest.skip("this ffmpeg cannot draw text")
    arabic, latin = _letters(tmp_path, "شو رأيك!"), _letters(tmp_path, "what now!")
    assert arabic[0] < arabic[-1] / 2 and latin[-1] < latin[0] / 2
