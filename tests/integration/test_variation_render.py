"""The real ffmpeg burns a moment's hook into its clip. The required CI job `render smoke` runs this."""

import shutil
import subprocess
from pathlib import Path

import pytest

from fanops import overlay
from fanops.clip import render_moment
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import ClipState, Moment, MomentState, Source

FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]


@pytest.mark.integration
def test_every_clip_carries_the_hook_of_its_own_moment(tmp_path):
    if not overlay.ffmpeg_has_textfilter():
        pytest.skip("ffmpeg lacks text filters (libass) — a burned hook is not provable here")
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0"})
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
        assert clip.state is ClipState.rendered and not clip.hook_burn_failed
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
