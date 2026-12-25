# tests/smoke/test_studio_pages.py — the Studio's main pages load in a real browser without an error.
from __future__ import annotations

import base64
import json
import threading
from datetime import UTC, datetime

import pytest

pytest.importorskip("flask")
from werkzeug.serving import make_server

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio.app import create_app

pytestmark = pytest.mark.smoke
PIXEL = base64.b64decode(  # one white pixel, a real JPEG
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAMCAgICAgMCAgIDAwMDBAYEBAQEBAgGBgUGCQgKCgkICQkKDA8MCgsOCwkJDRENDg8QEBEQCgwSExIQ"
    "Ew8QEBD/yQALCAABAAEBAREA/8wABgAQEAX/2gAIAQEAAD8A0s8g/9k="
)


@pytest.fixture
def studio(tmp_path, request):
    """The address of a Studio over one post in the requested state."""
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}]})
    )
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(cfg.sources / "src_1.mp4"), language="en"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-2", start=0, end=2, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path=str(cfg.clips / "clip_1.mp4"), state=ClipState.queued))
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="one",
            state=request.param,
            scheduled_time=datetime.now(UTC).isoformat(),
        )
    )  # now: the calendar shows this month only
    led.save()
    for video in (cfg.sources / "src_1.mp4", cfg.clips / "clip_1.mp4"):
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"a video")
    (cfg.clips / "clip_1.jpg").write_bytes(PIXEL)
    server = make_server("127.0.0.1", 0, create_app(cfg), threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.mark.parametrize(
    "studio, path, seeded",
    [
        (PostState.awaiting_approval, "/", ".home-acct-tile"),
        (PostState.awaiting_approval, "/run", "input[type=file]"),
        (PostState.awaiting_approval, "/library", "a[href='/library/src_1']"),
        (PostState.awaiting_approval, "/library/src_1", "video"),
        (PostState.awaiting_approval, "/review", "[name=ids][value=p1]"),
        (PostState.queued, "/schedule", "[data-post-id=p1]"),
        (PostState.queued, "/publish", "#pub-p1"),
        (PostState.awaiting_approval, "/posted", "#posted-body"),
        (PostState.awaiting_approval, "/personas", "form[hx-post='/personas/add']"),
        (PostState.awaiting_approval, "/golive", "form[hx-post='/golive/zernio-config']"),
    ],
    indirect=["studio"],
)
def test_page_loads_without_an_error(studio, page, path, seeded):
    errors = []
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
    page.on("response", lambda r: None if r.ok else errors.append(f"{r.status} {r.url}"))
    page.goto(studio + path, wait_until="networkidle")
    assert errors == []
    assert page.locator(seeded).count() == 1
