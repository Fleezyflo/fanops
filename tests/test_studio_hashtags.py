"""The Hashtags page: which posts wait for which name, and why the name does not count."""

import json
import re

import pytest

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import PostState
from fanops.studio.app import create_app
from fanops.tag_line import log_waiting
from tests.conftest import post_waits
from tests.fakes import FakeHost
from tests.tag_line_fakes import measure, qualify

SOON = "2026-01-07T12:00:00Z"
NAMES = ("#syrianrap", "#arabrap", "#homs")


def _queued(cfg: Config, pid: str, platform: str = "tiktok", slot: str = SOON, start: float = 0.0):
    post_waits(cfg, pid, platform=platform, start=start, state=PostState.queued, scheduled_time=slot)
    led = Ledger.load(cfg)
    return led, led.posts[pid]


def _rows(cfg: Config) -> dict[str, str]:
    """Each waiting post of the page, as the text of its row."""
    page = create_app(cfg).test_client().get("/hashtags").get_data(as_text=True)
    rows = re.findall(r'<tr data-post="([^"]+)">(.*?)</tr>', page, re.S)
    return {post: " ".join(re.sub(r"<[^>]+>", " ", row).split()) for post, row in rows}


def test_a_held_post_names_what_it_waits_for(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    led, post = _queued(cfg, "p1")
    qualify(cfg, led, post, tags=NAMES, values=[300, 200, None], now=cfg.host.now())
    row = _rows(cfg)["p1"]
    assert "About src_1" in row and row.endswith("not counted yet)" + " #homs not counted yet")
    assert "#syrianrap" not in row and "#arabrap" not in row
    measure(cfg, "tiktok", "#homs", 100, now=cfg.host.now())
    assert _rows(cfg) == {}


@pytest.mark.parametrize(
    ("record", "said"),
    [
        ({"measured_at": "2025-12-20T12:00:00Z", "views": 9}, "its count is too old (last counted"),
        (
            {"measured_at": "2026-01-05T11:00:00Z", "absent": True, "videos": 0.0, "views": 0.0},
            "nobody uses it (last counted",
        ),
        ({"failed": {"at": "2026-01-05T11:00:00Z", "reason": "refused"}}, "its last count failed"),
    ],
    ids=["old", "unused", "failed"],
)
def test_a_name_says_why_it_does_not_count(tmp_path, record, said):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    led, post = _queued(cfg, "p1")
    qualify(cfg, led, post, tags=NAMES, values=[300, 200, None], now=cfg.host.now())
    path = cfg.control / "tag_activity.json"
    store = json.loads(path.read_text())
    store["tiktok"]["#homs"] = record
    path.write_text(json.dumps(store))
    assert f"#homs {said}" in _rows(cfg)["p1"]


def test_the_page_counts_the_posts_that_the_log_counts(tmp_path):
    """Due within seven days, on every platform; a post that has its three tags or is due later is not among them."""
    cfg = Config(tmp_path, env={}, host=FakeHost())
    led, post = _queued(cfg, "ready")
    qualify(cfg, led, post, now=cfg.host.now())
    _queued(cfg, "waits", start=20)
    _queued(cfg, "later", slot="2026-01-20T12:00:00Z", start=40)
    _queued(cfg, "reel", platform="instagram", start=60)
    log_waiting(cfg)
    [line] = [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["outcome"] == "waiting"]
    assert {k: line[k] for k in ("tiktok", "tiktok_due", "instagram")} == {
        "tiktok": "1",
        "tiktok_due": "2",
        "instagram": "1",
    }
    assert sorted(_rows(cfg)) == ["reel", "waits"]
    page = create_app(cfg).test_client().get("/hashtags").get_data(as_text=True)
    assert "tiktok: 1 of 2 wait" in page and "instagram: 1 of 1 wait" in page
    assert "every view a name ever had" in page
