# tests/test_render_stage_e.py — (1) Schedule + Posted read-models carry variant_hook so the operator SEES which
# hook each account got and can correlate hook->lift; (2) the durable archive records the hook and the file, so
# "what shipped for @a" survives a lost ledger.
import json
from datetime import UTC, datetime

import pytest

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    Clip,
    ClipState,
    Fmt,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
    Source,
)

NOW = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)
FUTURE = "2099-01-01T00:00:00Z"


def _base(cfg, *, hook=None):
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4"))
    mom_kw = {
        "id": "mom_1",
        "parent_id": "src_1",
        "content_token": "0-7",
        "start": 0,
        "end": 7,
        "reason": "r",
        "state": MomentState.clipped,
    }
    if hook:
        mom_kw["hook"] = hook
    led.add_moment(Moment(**mom_kw))
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
    return led


# ---- E1: the read-models surface the per-account hook ----
def test_schedule_row_carries_variant_hook(tmp_path):
    from fanops.studio import views_schedule

    cfg = Config(root=tmp_path)
    led = _base(cfg, hook="watch his face")
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="c",
            state=PostState.queued,
            scheduled_time=FUTURE,
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    led.save()
    rows = views_schedule.schedule_rows(Ledger.load(cfg), cfg, now=NOW)
    assert rows and rows[0].variant_hook == "watch his face"


def test_posted_row_carries_variant_hook(tmp_path):
    from fanops.studio import views_posted

    cfg = Config(root=tmp_path)
    led = _base(cfg, hook="the smile gives it away")
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="c",
            state=PostState.published,
            scheduled_time="2026-06-01T00:00:00Z",
            public_url="https://www.instagram.com/p/x/",
        )
    )
    led.save()
    rows = views_posted.posted_library(Ledger.load(cfg), cfg)
    assert rows and rows[0].variant_hook == "the smile gives it away"


# ---- E2: the durable archive records what was sent ----
def test_archive_records_the_hook_and_the_file(tmp_path):
    from fanops.post.publish_archive import _archive_published

    cfg = Config(root=tmp_path)
    led = _base(cfg, hook="he wrote this for one person")
    led.save()
    p = Post(
        id="p_pub",
        parent_id="clip_1",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="c",
        state=PostState.published,
        published_at="2026-06-05T10:00:00Z",
        media_urls=["file:///clips/clip_1.mp4"],
        public_url="https://www.instagram.com/p/x/",
    )
    _archive_published(cfg, p)
    rec = json.loads((cfg.published / "2026-06-05" / "p_pub.json").read_text())
    assert rec["hook"] == "he wrote this for one person"
    assert rec["media"] == "file:///clips/clip_1.mp4"


# ---- E1 (UI): the rendered Schedule panel shows the per-account hook ----
def test_schedule_panel_renders_hook_column(tmp_path):
    pytest.importorskip("flask")
    from fanops.studio.app import create_app

    cfg = Config(root=tmp_path)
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
                        "integrations": {"instagram": "ig1"},
                    }
                ]
            }
        )
    )
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/s.mp4"))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="r",
                state=MomentState.clipped,
                hook="watch his face",
            )
        )
        led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="clip_1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="c",
                state=PostState.queued,
                scheduled_time="2099-06-06T12:00:00Z",
                public_url="https://www.instagram.com/p/p1/",
            )
        )
    app = create_app(cfg)
    app.config.update(TESTING=True)
    html = app.test_client().get("/schedule?account=a").data
    assert b"sched-caption" in html and b"watch his face" in html and b"\xe2\x9c\xa6" in html
