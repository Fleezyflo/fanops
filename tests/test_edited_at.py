"""`Post.edited_at`: when a person last changed the caption."""

from datetime import UTC, datetime, timedelta

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    Clip,
    ClipState,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
    Source,
)
from fanops.studio.actions_edit import edit_caption
from fanops.timeutil import iso_z

NOW = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)


def _z(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def test_old_ledger_without_edited_at_loads():
    p = Post.model_validate(
        {
            "id": "p_old",
            "parent_id": "c0",
            "account": "a",
            "account_id": "1",
            "platform": "instagram",
            "caption": "x",
            "state": "queued",
        }
    )
    assert p.edited_at is None


def test_edit_caption_stamps_edited_at(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.queued))
    led.add_post(
        Post(
            id="p_edit",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="OLD",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=3)),
        )
    )
    led.save()
    assert edit_caption(cfg, "p_edit", "raw energy, all gas no brakes", now=NOW).ok
    assert Ledger.load(cfg).posts["p_edit"].edited_at == iso_z(NOW)
