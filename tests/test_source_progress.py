# U2: per-source progress read-model + edited_at stamp (foundation; no UI).
from datetime import UTC, datetime, timedelta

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
    SourceState,
)
from fanops.studio.actions_edit import edit_caption, regenerate_caption
from fanops.studio.views_library import _APPROVED_STATES, SourceProgress, source_progress
from fanops.timeutil import iso_z

NOW = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)


def _z(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _seed_progress_matrix(tmp_path):
    """1 source → 3 clips → 6 posts: clips=3, approved=3, rejected=1, edited=1, published=1."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/inbox/vid.mp4", language="en", state=SourceState.moments_decided))
    for i, mid in enumerate(("m1", "m2", "m3"), start=1):
        led.add_moment(
            Moment(
                id=mid,
                parent_id="src_1",
                content_token=f"{i}-{i + 5}",
                start=i,
                end=i + 5,
                reason="r",
                state=MomentState.decided,
            )
        )
        led.add_clip(
            Clip(id=f"c{i}", parent_id=mid, path=f"/clips/c{i}.mp4", aspect=Fmt.r9x16, state=ClipState.captioned)
        )
    # approved lane: queued, submitted, published (published=1)
    led.add_post(
        Post(
            id="p_q",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="q",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=2)),
        )
    )
    led.add_post(
        Post(
            id="p_sub",
            parent_id="c1",
            account="b",
            account_id="2",
            platform=Platform.tiktok,
            caption="s",
            state=PostState.submitted,
            scheduled_time=_z(NOW + timedelta(hours=3)),
        )
    )
    led.add_post(
        Post(
            id="p_pub",
            parent_id="c2",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="pub",
            state=PostState.published,
            public_url="https://example.com/p",
            published_at=_z(NOW - timedelta(days=1)),
        )
    )
    # rejected + awaiting + edited (edited_at set on one approved-ish row)
    led.add_post(
        Post(
            id="p_rej",
            parent_id="c2",
            account="b",
            account_id="2",
            platform=Platform.tiktok,
            caption="rej",
            state=PostState.rejected,
        )
    )
    led.add_post(
        Post(
            id="p_await",
            parent_id="c3",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="await",
            state=PostState.awaiting_approval,
        )
    )
    led.add_post(
        Post(
            id="p_edit",
            parent_id="c3",
            account="b",
            account_id="2",
            platform=Platform.tiktok,
            caption="edited",
            state=PostState.awaiting_approval,
            edited_at=_z(NOW - timedelta(hours=1)),
        )
    )
    led.save()
    return cfg


def test_source_progress_count_matrix(tmp_path):
    cfg = _seed_progress_matrix(tmp_path)
    prog = source_progress(cfg)
    row = prog["src_1"]
    assert row.clips == 3
    assert row.posts == 6
    assert row.approved == 3
    assert row.rejected == 1
    assert row.edited == 1
    assert row.published == 1


def test_source_progress_field_defs(tmp_path):
    from fanops.pipeline_status import PendingIndex, _source_bucket

    cfg = _seed_progress_matrix(tmp_path)
    row = source_progress(cfg)["src_1"]
    assert isinstance(row, SourceProgress)
    assert row.title  # inbox basename or id
    assert row.state == "moments_decided"
    led = Ledger.load(cfg)
    idx = PendingIndex.build(cfg, led)
    # captioned clips + awaiting posts are operator work, not inventory/blocked/recoverable
    assert _source_bucket(led, "src_1", led.sources["src_1"], idx) == "actionable"
    assert row.bucket == "actionable"
    assert (
        frozenset(
            {
                PostState.queued,
                PostState.submitting,
                PostState.submitted,
                PostState.published,
                PostState.analyzed,
            }
        )
        == _APPROVED_STATES
    )


def test_source_progress_torn_ledger_returns_empty(tmp_path):
    cfg = Config(root=tmp_path)
    cfg.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.ledger_path.write_bytes(b"this is not a sqlite database")
    assert source_progress(cfg) == {}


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
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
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


def test_regenerate_caption_stamps_edited_at(tmp_path):
    from fanops.models import CaptionItem, CaptionSet
    from fanops.timeutil import parse_iso

    now = datetime.now(UTC)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
    led.add_post(
        Post(
            id="p_edit",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="OLD",
            state=PostState.queued,
            scheduled_time=_z(now + timedelta(hours=3)),
        )
    )
    led.save()

    def _model(_prompt, _schema):
        return CaptionSet(
            request_id="r", items=[CaptionItem(surface="a/instagram", caption="NEW", hashtags=[])]
        ).model_dump()

    assert regenerate_caption(cfg, "p_edit", "punchier", model=_model, now=now).ok
    stamped = Ledger.load(cfg).posts["p_edit"].edited_at
    assert stamped and parse_iso(stamped).tzinfo is not None
