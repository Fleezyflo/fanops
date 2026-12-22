# tests/smoke/test_studio_pages.py — the Studio's main pages load in a real browser without an error.
from __future__ import annotations
import json
import threading
from datetime import datetime, timezone

import pytest

pytest.importorskip("flask")
from werkzeug.serving import make_server

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Fmt, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio.app import create_app

pytestmark = pytest.mark.smoke


@pytest.fixture
def studio(tmp_path, request):
    """The address of a Studio over one post in the requested state."""
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}]})
    )
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "src.mp4"), language="en"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-2", start=0, end=2, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(
        Clip(
            id="clip_1", parent_id="mom_1", path=str(cfg.clips / "clip_1.mp4"), aspect=Fmt.r9x16, state=ClipState.queued
        )
    )
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="one",
            state=request.param,
            scheduled_time=datetime.now(timezone.utc).isoformat(),
        )
    )  # now: the calendar shows this month only
    led.save()
    server = make_server("127.0.0.1", 0, create_app(cfg), threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.mark.parametrize(
    "studio, path, seeded",
    [
        (PostState.awaiting_approval, "/", "[src='/thumb/source/src_1']"),
        (PostState.awaiting_approval, "/review", "[name=ids][value=p1]"),
        (PostState.queued, "/schedule", "[data-post-id=p1]"),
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
