"""What the heartbeat says about a pass."""

from datetime import UTC, datetime, timedelta

from fanops.ledger import Ledger
from fanops.models import PostState
from fanops.timeutil import iso_z
from tests.conftest import run_cli
from tests.tag_line_fakes import TAGS, measure
from tests.test_cli_run import _lines, _live, _post


def test_the_last_publish_counts_measured_posts(tmp_path, zernio):
    """One pass sends a post, the next finds its link and its numbers. The platform put it out three hours ago."""
    now = datetime.now(UTC)
    cfg = _live(tmp_path, zernio, now=now)
    _post(cfg, "p", "i/instagram")
    for name in TAGS:
        measure(cfg, "tiktok", name, 1.0)  # nothing is left to count
    run_cli(cfg, "run")
    leg = {
        "platform": "instagram",
        "accountId": "z",
        "status": "published",
        "platformPostUrl": "https://www.instagram.com/reel/x/",
        "publishedAt": iso_z(now - timedelta(hours=3)),
    }
    zernio.answers["GET /posts/z1"] = 200, {"id": "z1", "platforms": [leg]}
    numbers = {"postId": "z1", "platform": "instagram", "syncStatus": "synced", "metrics": {"views": 300}}
    zernio.answers["GET /metrics/posts"] = 200, {"data": [numbers], "pagination": {"hasMore": False}}
    run_cli(cfg, "run")
    assert Ledger.load(cfg).posts["p"].state is PostState.analyzed
    beats = [(r["published_in_run"], r["last_published_age_hours"]) for r in _lines(cfg, stage="heartbeat")]
    assert beats == [("0", "None"), ("1", "3.0")]
