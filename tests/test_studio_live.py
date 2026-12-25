# tests/test_studio_live.py: the Make tab's status counts ask for themselves again. Review's strip is in test_review.py.
import json
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("flask")
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source

NOW = datetime.now(UTC).replace(microsecond=0)


def _z(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _seed(cfg, *, awaiting=1):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@a",
                        "account_id": "1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "persona": "hype",
                    }
                ]
            }
        )
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    for i in range(awaiting):
        cid = f"clip_{i}"
        led.add_clip(Clip(id=cid, parent_id="mom_1", path=f"/clips/{cid}.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id=f"p_{i}",
                parent_id=cid,
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption=f"C{i}",
                state=PostState.awaiting_approval,
                scheduled_time=_z(NOW + timedelta(hours=3)),
            )
        )
    led.save()


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def test_the_status_of_a_run_asks_for_itself_again(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    r = _client(cfg).get("/run/status")
    assert r.status_code == 200
    assert b'hx-trigger="every 5s"' in r.data and b"Clips ready" in r.data
