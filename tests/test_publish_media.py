"""Which video leaves this Mac when posts are sent. `publish_due` runs whole, against a Zernio on a local port."""

import json
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from tag_line_fakes import qualify_all

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from fanops.post.run import publish_due
from tests.fakes import FakeHost

NOW, JUST_BEFORE = "2026-06-02T18:00:00Z", "2026-06-02T17:59:00Z"
WHOLE, COPY = b"V" * 2_000_000, b"small"


class _Zernio(ThreadingHTTPServer):
    """Takes uploads and posts, and keeps both: `videos` by their public address, `created` in the order they came."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Answers)
        self.videos: dict[str, bytes] = {}
        self.created: list[dict] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/v2"


class _Answers(BaseHTTPRequestHandler):
    server: _Zernio

    def _say(self, status: int, body: dict) -> None:
        said = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(said)))
        self.end_headers()
        self.wfile.write(said)

    def do_POST(self) -> None:
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        zernio, n = self.server, len(self.server.videos)
        if self.path == "/v2/media/uploads":
            public = f"https://media.zernio.com/m/{n}.mp4"
            zernio.videos[public] = b""
            self._say(200, {"id": f"up{n}", "uploadUrl": f"{zernio.url}/put/{n}", "url": public})
        elif self.path.endswith("/complete"):
            self._say(200, {"status": "completed"})
        else:
            zernio.created.append(json.loads(sent))
            self._say(202, {"id": f"z{len(zernio.created)}", "status": "publishing"})

    def do_PUT(self) -> None:
        n = self.path.rpartition("/")[2]
        self.server.videos[f"https://media.zernio.com/m/{n}.mp4"] = self.rfile.read(int(self.headers["Content-Length"]))
        self._say(200, {})

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def zernio() -> Iterator[_Zernio]:
    with _Zernio() as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        yield server
        server.shutdown()
        thread.join()


def _two_posts_of_one_clip(tmp_path: Path, zernio: _Zernio, *, limit_mb: int, first: Platform) -> Config:
    """One account's clip, due on TikTok and Instagram, on `first` a minute earlier. This Mac's ffmpeg writes `COPY` whatever it is given."""

    def ffmpeg(argv: list[str], **_: object) -> int:
        Path(argv[-1]).write_bytes(COPY)
        return 0

    env = {"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "k", "ZERNIO_API_URL": zernio.url}
    cfg = Config(
        tmp_path, env={**env, "FANOPS_ZERNIO_MAX_UPLOAD_MB": str(limit_mb)}, host=FakeHost(run={"ffmpeg": ffmpeg})
    )
    platforms = [Platform.tiktok, Platform.instagram]
    account = {
        "handle": "a",
        "platforms": platforms,
        "status": "active",
        "integrations": {p: f"z_{p}" for p in platforms},
        "backends": dict.fromkeys(platforms, "zernio"),
    }
    video = cfg.clips / "clip_1.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(WHOLE)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [account]}))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/v.mp4", state=SourceState.moments_decided))
        led.add_moment(Moment(id="m1", parent_id="s1", start=0, end=7, reason="r", state=MomentState.clipped))
        led.add_clip(Clip(id="clip_1", parent_id="m1", path=str(video), state=ClipState.queued))
        for p in platforms:
            led.add_post(
                Post(
                    id=f"post_{p}",
                    parent_id="clip_1",
                    account="a",
                    account_id=f"z_{p}",
                    platform=p,
                    caption="a line about the clip",
                    state=PostState.queued,
                    created_at="2026-06-01T00:00:00Z",
                    scheduled_time=JUST_BEFORE if p is first else NOW,
                    media_urls=["https://media.zernio.com/temp/gone.mp4"],  # what an earlier attempt left
                )
            )
    qualify_all(cfg)
    return cfg


def _received(zernio: _Zernio) -> dict[str, bytes]:
    """By platform: the video behind the address that came with the post."""
    return {p["platforms"][0]["platform"]: zernio.videos[p["mediaItems"][0]["url"]] for p in zernio.created}


def test_a_post_uploads_its_clip_once(tmp_path, zernio):
    cfg = _two_posts_of_one_clip(tmp_path, zernio, limit_mb=4, first=Platform.tiktok)
    publish_due(cfg, now=NOW)
    assert _received(zernio) == {"tiktok": WHOLE, "instagram": WHOLE}
    assert len(zernio.videos) == 1


@pytest.mark.parametrize("first", [Platform.tiktok, Platform.instagram])
def test_the_smaller_copy_for_one_service_is_not_what_the_other_gets(tmp_path, zernio, first):
    cfg = _two_posts_of_one_clip(tmp_path, zernio, limit_mb=1, first=first)
    publish_due(cfg, now=JUST_BEFORE)
    assert list(_received(zernio)) == [first]
    publish_due(cfg, now=NOW)
    assert _received(zernio) == {"tiktok": COPY, "instagram": WHOLE}
