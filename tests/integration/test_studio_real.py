"""What the Studio serves of a real clip."""

import re
import shutil
import subprocess

import pytest

from fanops.clip import render_moment
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.studio.app import create_app
from tests.conftest import TOOLS, on_zernio, post_waits


def _ffprobe(file, *what) -> list[str]:
    ask = ["ffprobe", "-v", "error", "-show_entries", *what, "-of", "csv=p=0", str(file)]
    return subprocess.run(ask, check=True, capture_output=True, text=True).stdout.split()


@pytest.mark.integration
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs real ffmpeg/ffprobe")
def test_the_length_on_the_card_is_the_length_of_the_file(tmp_path):
    """And the file is one that every browser and platform plays."""
    cfg = Config(tmp_path, env={**TOOLS, "FANOPS_SMART_FRAMING": "0"})
    on_zernio(cfg, "a/instagram", account_id="1")
    post_waits(cfg, "p1")
    inputs = ["-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=12", "-f", "lavfi", "-i", "sine=duration=12"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, str(cfg.sources / "src_1.mp4")], check=True)
    with Ledger.transaction(cfg) as led:
        real = {"duration": 12.0, "width": 320, "height": 240}
        led.sources["src_1"] = led.sources["src_1"].model_copy(update=real)
        _, clip = render_moment(led, cfg, "m_p1")
    client = create_app(cfg).test_client()
    page = client.get("/review").get_data(as_text=True)
    [shown] = re.findall(r'class="feed-seconds">([\d.]+) s<', page)
    served = tmp_path / "served.mp4"
    served.write_bytes(client.get(f"/clips/{clip.id}").data)
    [seconds] = _ffprobe(served, "format=duration")
    assert shown == f"{float(seconds):.1f}"
    assert sorted(_ffprobe(served, "stream=codec_name")) == ["aac", "h264"]
