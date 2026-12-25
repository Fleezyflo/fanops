"""What the real ffmpeg makes of a moment. The required CI job `render smoke` runs this."""

import shutil
import subprocess
from pathlib import Path

import pytest

from fanops import overlay
from fanops.clip import render_moment
from fanops.config import Config
from fanops.errors import RenderRefused
from fanops.host import Host
from fanops.ledger import Ledger
from fanops.media_probe import probe_dimensions
from fanops.models import ClipState, Moment, MomentState, Source
from tests.conftest import TOOLS

FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]


@pytest.mark.integration
def test_every_clip_carries_the_hook_of_its_own_moment(tmp_path):
    if not overlay.ffmpeg_has_textfilter(Host(TOOLS)):
        pytest.skip("ffmpeg lacks text filters (libass) — a burned hook is not provable here")
    cfg = Config(tmp_path, env=TOOLS | {"FANOPS_SMART_FRAMING": "0"})
    video = cfg.sources / "base.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    picture, sound = "color=c=navy:s=720x1280:d=4", "sine=frequency=300:d=4"
    subprocess.run([*FFMPEG, "-f", "lavfi", "-i", picture, "-f", "lavfi", "-i", sound, "-shortest", video], check=True)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path=str(video), duration=4.0, width=720, height=1280))
    files = {}
    for i, hook in enumerate(["HOOK ALPHA", "HOOK BETA", None]):
        led.add_moment(
            Moment(
                id=f"m{i}",
                parent_id="s1",
                content_token=f"0-4-{i}",
                start=0,
                end=4,
                reason="r",
                state=MomentState.decided,
                hook=hook,
            )
        )
        led, clip = render_moment(led, cfg, f"m{i}")
        assert clip.state is ClipState.rendered
        files[hook] = clip.path
    assert len({Path(f).read_bytes() for f in files.values()}) == 3  # two hooks and no hook: three different pictures
    # The hook renders as amber on navy, which tesseract cannot segment; `format=gray` makes the amber a bright gray.
    if shutil.which("tesseract"):
        frame = tmp_path / "frame.png"
        subprocess.run(
            [*FFMPEG, "-ss", "1.0", "-i", files["HOOK ALPHA"], "-frames:v", "1", "-vf", "format=gray", frame],
            check=True,
        )
        read = subprocess.run(["tesseract", frame, "-", "--psm", "6"], capture_output=True, text=True).stdout.upper()
        assert "ALPHA" in read


@pytest.mark.integration
def test_a_video_that_breaks_off_makes_no_clip(tmp_path):
    """An interrupted copy still says its full length. ffmpeg cuts what is there and reports success."""
    whole, broken = tmp_path / "whole.mp4", tmp_path / "broken.mp4"
    picture, sound = "testsrc=s=320x180:r=25:d=8", "sine=d=8"
    index_first = ["-movflags", "+faststart"]
    subprocess.run([*FFMPEG, "-f", "lavfi", "-i", picture, "-f", "lavfi", "-i", sound, *index_first, whole], check=True)
    broken.write_bytes(whole.read_bytes()[: whole.stat().st_size // 2])
    cfg = Config(tmp_path, env=TOOLS | {"FANOPS_SMART_FRAMING": "0"})
    states = {}
    for video in (whole, broken):
        width, height, seconds = probe_dimensions(cfg.host, video)
        assert (width, height, round(seconds)) == (320, 180, 8)
        led = Ledger.load(cfg)
        sid, mid = f"src_{video.stem}", f"mom_{video.stem}"
        led.add_source(Source(id=sid, source_path=str(video), duration=seconds, width=width, height=height))
        led.add_moment(Moment(id=mid, parent_id=sid, start=1, end=7, reason="r", state=MomentState.decided))
        try:
            states[video.stem] = render_moment(led, cfg, mid)[1].state
        except RenderRefused as e:
            states[video.stem] = (e.kind, str(e).endswith("instead of 6.00 s"))
    assert states == {"whole": ClipState.rendered, "broken": ("failed", True)}
