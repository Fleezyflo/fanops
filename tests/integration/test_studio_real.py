# tests/integration/test_studio_real.py — CREATE
import json
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from fanops.clip import render_moment
from fanops.studio.app import create_app
from tests.conftest import TOOLS, on_zernio, post_waits

pytest.importorskip("flask")  # studio app needs the optional [studio] extra (Flask)
from fanops.clip_ffmpeg import ffmpeg_clip_cmd
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source

pytestmark = pytest.mark.integration

NOW = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)


def _z(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _video(path, seconds):
    """A real video of ffmpeg's test sources."""
    picture = f"testsrc=size=320x240:rate=10:duration={seconds}"
    sound = f"sine=frequency=440:duration={seconds}"
    makes = ["-f", "lavfi", "-i", picture, "-f", "lavfi", "-i", sound, "-shortest", "-c:v", "libx264", "-c:a", "aac"]
    subprocess.run(["ffmpeg", "-y", *makes, str(path)], check=True, capture_output=True)
    return path


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs real ffmpeg/ffprobe")
def test_review_serves_real_h264_aac_mp4(tmp_path):
    # 1) make a real source with ffmpeg's test sources, then render a base clip via the SAME
    #    ffmpeg_clip_cmd the pipeline uses (asserting the H.264/AAC/+faststart codec invariant).
    cfg = Config(root=tmp_path)
    src = _video(tmp_path / "src.mp4", 3)
    # the clip must live under cfg.clips like a real render: Studio's media routes only serve
    # paths inside cfg.base (stage-5/6 audit bounding)
    cfg.clips.mkdir(parents=True, exist_ok=True)
    clip_path = cfg.clips / "clip_1.mp4"
    cmd = ffmpeg_clip_cmd(str(src), str(clip_path), 0.0, 2.0, src_w=320, src_h=240)
    assert "-c:v" in cmd and "libx264" in cmd and "+faststart" in cmd  # codec invariant pinned
    subprocess.run(cmd, check=True, capture_output=True)
    assert clip_path.exists() and clip_path.stat().st_size > 0

    # 2) queue a post over that real clip
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}]})
    )
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(src), language="en"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-2", start=0, end=2, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path=str(clip_path), state=ClipState.queued))
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="real",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=3)),
        )
    )
    led.save()

    # 3) Studio serves the real bytes and ffprobe confirms H.264 video + AAC audio
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    r = app.test_client().get("/media/p1")
    assert r.status_code == 200 and r.data == clip_path.read_bytes()

    out = tmp_path / "served.mp4"
    out.write_bytes(r.data)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "json", str(out)],
        check=True,
        capture_output=True,
        text=True,
    )
    codecs = {s["codec_name"] for s in json.loads(probe.stdout)["streams"]}
    assert "h264" in codecs and "aac" in codecs


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs real ffmpeg/ffprobe")
def test_the_length_on_the_card_is_the_length_of_the_file(tmp_path):
    cfg = Config(tmp_path, env={**TOOLS, "FANOPS_SMART_FRAMING": "0"})
    on_zernio(cfg, "a/instagram", account_id="1")
    post_waits(cfg, "p1")
    _video(cfg.sources / "src_1.mp4", 12)
    with Ledger.transaction(cfg) as led:
        real = {"duration": 12.0, "width": 320, "height": 240}
        led.sources["src_1"] = led.sources["src_1"].model_copy(update=real)
        _, clip = render_moment(led, cfg, "m_p1")
    client = create_app(cfg).test_client()
    page = client.get("/review").get_data(as_text=True)
    [shown] = re.findall(r'class="feed-seconds">([\d.]+) s<', page)
    served = tmp_path / "served.mp4"
    served.write_bytes(client.get(f"/clips/{clip.id}").data)
    ask = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(served)]
    long = float(subprocess.run(ask, check=True, capture_output=True, text=True).stdout)
    assert shown == f"{long:.1f}"
