"""The Review page in a real browser: tick and approve, approve with changes, reject. The ledger then shows exactly that."""

import threading

import pytest

pytest.importorskip("flask")
from playwright.sync_api import expect
from werkzeug.serving import make_server

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import PostState
from fanops.studio.app import create_app
from tests.conftest import on_zernio, post_waits
from tests.fakes import FakeHost, video_tools

pytestmark = pytest.mark.smoke


def test_tick_change_and_reject(tmp_path, page):
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0"}, host=FakeHost(run=video_tools()))
    on_zernio(cfg, "a/instagram")
    for n, source in enumerate(("src_1", "src_1", "src_2", "src_2", "src_2"), start=1):
        post_waits(cfg, f"p{n}", source=source, start=n)
    server = make_server("127.0.0.1", 0, create_app(cfg), threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        page.goto(f"http://127.0.0.1:{server.server_port}/review")
        approve = page.get_by_role("button", name="Approve ticked")
        expect(approve).to_be_disabled()
        page.locator("#feed-p1").get_by_role("button", name="About src_1").click()  # ticks both clips of that video
        expect(page.locator("#review-sel-count")).to_have_text("2 selected")
        approve.click()
        expect(page.locator(".review-feed-card")).to_have_count(3)

        third = page.locator("#feed-p3")
        third.get_by_label("Hook, on screen").fill("A NEW HOOK")
        third.get_by_label("Caption").fill("A better line.")
        third.get_by_role("button", name="Approve with my changes").click()
        expect(page.locator(".review-feed-card")).to_have_count(2)

        page.locator("#feed-p4").get_by_role("button", name="Reject").click()
        expect(page.locator(".review-feed-card")).to_have_count(1)
    finally:
        server.shutdown()

    led = Ledger.load(cfg)
    queued, rejected, waits = PostState.queued, PostState.rejected, PostState.awaiting_approval
    assert {p.id: (p.state, p.caption, led.moments[f"m_{p.id}"].hook) for p in led.posts.values()} == {
        "p1": (queued, "Caption p1.", "HOOK p1"),
        "p2": (queued, "Caption p2.", "HOOK p2"),
        "p3": (queued, "A better line.", "A NEW HOOK"),
        "p4": (rejected, "Caption p4.", "HOOK p4"),
        "p5": (waits, "Caption p5.", "HOOK p5"),
    }
