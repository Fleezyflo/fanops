"""The Make page in a real browser: a clip that viewers shared is offered, and Find more clips makes the new one."""

import threading

import pytest

pytest.importorskip("flask")
from playwright.sync_api import expect
from werkzeug.serving import make_server

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import MomentState, PostState, SourceState
from fanops.studio.app import create_app
from tests.claude_fakes import Claude, editor
from tests.conftest import at_72h, on_zernio, post_waits
from tests.fakes import FakeHost, video_tools
from tests.fixtures.speech_segments import talk_seg

pytestmark = pytest.mark.smoke


def test_find_more_clips(tmp_path, page):
    env = {"FANOPS_SMART_FRAMING": "0", "FANOPS_ISOLATE_VOCALS": "0"}
    claude = Claude(editor((40.0, 49.0), hook="WAIT FOR IT", surface="a/instagram"))
    cfg = Config(tmp_path, env=env, host=FakeHost(run={**video_tools(), "claude": claude}))
    on_zernio(cfg, "a/instagram", account_id="1")
    for pid, start, counts in (("good", 0.0, {"shares": 2}), ("seen", 20.0, {"views": 40})):
        link = f"https://www.instagram.com/p/{pid}/"
        clip = {"meta_captions": {"a/instagram": {"caption": "x"}}}
        post_waits(cfg, pid, start=start, clip=clip, state=PostState.analyzed, public_url=link, **at_72h(**counts))
    with Ledger.transaction(cfg) as led:
        led.sources["src_1"].transcript = [talk_seg(f"line {n}", start=10.0 * n, end=10.0 * n + 9) for n in range(12)]
        led.sources["src_1"].meta = {"transcribed": True}
        led.set_source_state("src_1", SourceState.moments_decided)

    server = make_server("127.0.0.1", 0, create_app(cfg), threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        page.goto(f"http://127.0.0.1:{server.server_port}/run")
        offered = page.get_by_role("region", name="More clips")
        expect(offered).to_contain_text("2 shares, better than 100% of the posts of a on instagram")
        offered.get_by_role("button", name="Find more clips").click()
        expect(offered).to_have_count(0)
    finally:
        server.shutdown()

    led = Ledger.load(cfg)
    assert [(m.start, m.end, m.hook) for m in led.moments.values() if m.id not in ("m_good", "m_seen")] == [
        (40.0, 49.0, "WAIT FOR IT")
    ]
    assert all(m.state is MomentState.clipped for m in led.moments.values())
