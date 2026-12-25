# tests/test_studio_views.py — CREATE
import json
from datetime import UTC, datetime, timedelta

import pytest

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    Clip,
    ClipState,
    ErrorKind,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
    Source,
)
from fanops.models import PostState as PS
from fanops.schedule import imminent
from fanops.studio.views_home import build_spine, home_status
from fanops.studio.views_posted import (
    classify_failure,
    classify_post_delivery,
    failure_rollup,
)
from fanops.studio.views_schedule import schedule_lanes, schedule_rows

NOW = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)


def _z(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


@pytest.mark.parametrize(
    "when",
    [
        pytest.param(None, id="none_is_true"),
        pytest.param("garbage", id="unparseable_is_true"),
        # naive time can't be safely compared / would fail publish_due -> treat as non-editable
        pytest.param("2026-06-06T13:00:00", id="naive_is_true"),
    ],
)
def test_imminent_is_true_for_an_unusable_time(when):
    assert imminent(when, NOW) is True


def test_imminent_past_is_true():
    assert imminent(_z(NOW - timedelta(minutes=1)), NOW) is True


def test_imminent_within_threshold_is_true():
    assert imminent(_z(NOW + timedelta(minutes=4)), NOW) is True


def test_not_imminent_when_far_future():
    assert imminent(_z(NOW + timedelta(hours=2)), NOW) is False


# (the former test_dataclasses_construct lived here — deleted in the stage-7 clean: it asserted
# only that dataclass construction echoes its inputs, which cannot fail meaningfully; the view
# dataclasses are exercised through real code paths by the behavioral tests below)


def _seed_accounts(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def _lineage(led):
    led.add_source(Source(id="src_1", source_path="/videos/show.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="big drop",
            transcript_excerpt="here we go",
            state=MomentState.clipped,
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/clips/clip_1.mp4", state=ClipState.queued))


def test_schedule_rows_sorted_with_recent_and_imminent_flags(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    _lineage(led)
    led.add_post(
        Post(
            id="p_far",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="far",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=5)),
        )
    )
    led.add_post(
        Post(
            id="p_soon",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="soon",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=1)),
        )
    )
    led.add_post(
        Post(
            id="p_imm",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="imm",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(minutes=2)),
        )
    )
    led.add_post(
        Post(
            id="p_done",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="done",
            state=PostState.published,
            scheduled_time=_z(NOW - timedelta(hours=1)),
            public_url="https://www.instagram.com/p/p_done/",
        )
    )
    rows = schedule_rows(led, cfg, now=NOW)
    ids = [r.post_id for r in rows]
    # chronological by scheduled_time (recent published first since it is earliest)
    assert ids == ["p_done", "p_imm", "p_soon", "p_far"]
    by_id = {r.post_id: r for r in rows}
    assert by_id["p_far"].editable is True and by_id["p_far"].imminent is False
    assert by_id["p_imm"].editable is False and by_id["p_imm"].imminent is True
    assert by_id["p_done"].editable is False  # published -> read-only
    assert by_id["p_far"].clip_id == "clip_1" and by_id["p_far"].platform == "instagram"


def test_schedule_row_blocked_reason_for_planned_account(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@b", "account_id": "2", "platforms": ["instagram"], "status": "planned"}])
    led = Ledger.load(cfg)
    _lineage(led)
    led.add_post(
        Post(
            id="p_planned",
            parent_id="clip_1",
            account="b",
            account_id="2",
            platform=Platform.instagram,
            caption="c",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=3)),
        )
    )
    rows = schedule_rows(led, cfg, now=NOW)
    by_id = {r.post_id: r for r in rows}
    assert by_id["p_planned"].blocked_reason == "account not active — activate in Go Live"


def test_group_posted_by_day_publish_day(tmp_path):
    from fanops.studio.views_posted import PostedRow, group_posted_by_day

    rows = [
        PostedRow(
            post_id="p1",
            clip_id="c",
            account="a",
            platform="instagram",
            caption="x",
            public_url=None,
            scheduled_time="2026-06-01T00:00:00Z",
            standing=None,
            published_at="2026-06-05T10:00:00Z",
        ),
        PostedRow(
            post_id="p2",
            clip_id="c",
            account="a",
            platform="instagram",
            caption="y",
            public_url=None,
            scheduled_time="2026-06-05T00:00:00Z",
            standing=None,
            published_at="2026-06-05T20:00:00Z",
        ),
        # no published_at -> falls back to scheduled_time day
        PostedRow(
            post_id="p3",
            clip_id="c",
            account="a",
            platform="instagram",
            caption="z",
            public_url=None,
            scheduled_time="2026-06-02T00:00:00Z",
            standing=None,
            published_at=None,
        ),
        # neither aware time -> undated, sorts last
        PostedRow(
            post_id="p4",
            clip_id="c",
            account="a",
            platform="instagram",
            caption="w",
            public_url=None,
            scheduled_time=None,
            standing=None,
            published_at=None,
        ),
    ]
    groups = group_posted_by_day(rows)
    days = [d for d, _ in groups]
    assert days == ["2026-06-05", "2026-06-02", "undated"]  # publish day groups, undated last
    by_day = dict(groups)
    assert [r.post_id for r in by_day["2026-06-05"]] == ["p1", "p2"]  # within-day order preserved
    assert [r.post_id for r in by_day["2026-06-02"]] == ["p3"]  # scheduled_time fallback
    assert [r.post_id for r in by_day["undated"]] == ["p4"]


def test_group_posted_by_day_naive_is_undated(tmp_path):
    from fanops.studio.views_posted import PostedRow, group_posted_by_day

    rows = [
        PostedRow(
            post_id="pn",
            clip_id="c",
            account="a",
            platform="instagram",
            caption="x",
            public_url=None,
            scheduled_time="2026-06-05T00:00:00",
            standing=None,
            published_at=None,
        )
    ]  # NAIVE scheduled_time -> undated (no local-tz guess)
    groups = group_posted_by_day(rows)
    assert [d for d, _ in groups] == ["undated"]


def test_group_posted_by_day_operator_tz_shifts_day(tmp_path):
    # MOL-83: a 23:30Z ts falls on 2026-01-02 in Asia/Dubai (+04) but 2026-01-01 in UTC.
    # With cfg carrying that operator_tz, the row groups under the LOCAL day, not the UTC day.
    from fanops.studio.views_posted import PostedRow, group_posted_by_day

    cfg = Config(root=tmp_path, env={"FANOPS_OPERATOR_TZ": "Asia/Dubai"})
    rows = [
        PostedRow(
            post_id="p1",
            clip_id="c",
            account="a",
            platform="instagram",
            caption="x",
            public_url=None,
            scheduled_time=None,
            standing=None,
            published_at="2026-01-01T23:30:00Z",
        )
    ]
    assert [d for d, _ in group_posted_by_day(rows)] == ["2026-01-01"]  # cfg omitted -> UTC day (unchanged)
    assert [d for d, _ in group_posted_by_day(rows, cfg=cfg)] == ["2026-01-02"]  # cfg -> operator-local day


def test_posted_library_row_carries_published_at(tmp_path):
    # PostedRow must expose published_at so the grouper keys on the TRUE publish day.
    from fanops.studio.views_posted import posted_library

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_clip(Clip(id="clip_1", parent_id="m1", path="/c.mp4", state=ClipState.queued))
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            scheduled_time="2026-06-01T00:00:00Z",
            published_at="2026-06-05T10:00:00Z",
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    rows = posted_library(led, cfg)
    assert rows[0].published_at == "2026-06-05T10:00:00Z"


def _post(account="a", platform=Platform.instagram, parent_id="clip_1"):
    return Post(
        id="p",
        parent_id=parent_id,
        account=account,
        account_id="1",
        platform=platform,
        caption="x",
        state=PostState.awaiting_approval,
        public_url="https://www.instagram.com/p/p/",
    )


# ---- Sprint 0: ops truth (home failed/live_trackable + spine recovery CTA) ----


def _spine_counts(**kw):
    base = {"sources": 0, "batches": 0, "awaiting": 0, "scheduled": 0, "posted": 0, "failed": 0, "live_trackable": 0}
    base.update(kw)
    return base


def test_build_spine_failed_blocks_caught_up():
    spine = build_spine(
        counts=_spine_counts(sources=2, posted=3, live_trackable=2, failed=9), has_accounts=True, here=None
    )
    assert spine.next_endpoint == "posted"
    assert "9" in spine.next_label and "failed" in spine.next_label.lower()


def test_build_spine_caught_up_only_when_live_trackable_and_clean():
    spine = build_spine(counts=_spine_counts(sources=2, live_trackable=4, failed=0), has_accounts=True, here=None)
    assert spine.next_endpoint is None
    assert "caught up" in spine.next_label.lower()


# ---- Face 2: home_status / golive_accounts (status home + per-account metrics) ----


def _seed_home(cfg):
    _seed_accounts(
        cfg,
        [
            {"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
            {"handle": "@b", "account_id": "2", "platforms": ["instagram"], "status": "active"},
        ],
    )
    led = Ledger.load(cfg)
    _lineage(led)
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.awaiting_approval,
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    led.add_post(
        Post(
            id="p2",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.queued,
            public_url="https://www.instagram.com/p/p2/",
        )
    )
    led.add_post(
        Post(
            id="p3",
            parent_id="clip_1",
            account="b",
            account_id="2",
            platform=Platform.instagram,
            caption="x",
            state=PostState.awaiting_approval,
            public_url="file://p3",
        )
    )
    led.save()
    return led


def test_home_status_counts(tmp_path):
    from pydantic import ValidationError

    cfg = Config(root=tmp_path)
    _seed_home(cfg)
    st = home_status(cfg)
    assert st.counts["sources"] == 1
    assert st.counts["awaiting"] == 1 and st.counts["scheduled"] == 1
    assert st.counts["posted"] == 0  # no https published row; leftover published+file:// cannot rest
    with pytest.raises(ValidationError):
        Post(
            id="p3_ghost",
            parent_id="clip_1",
            account="b",
            account_id="2",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            public_url="file://p3",
        )


def test_home_status_failed_and_live_trackable(tmp_path):
    from pydantic import ValidationError

    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    _lineage(led)
    led.add_post(
        Post(
            id="plive",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="live",
            state=PostState.published,
            public_url="https://www.instagram.com/reel/abc/",
        )
    )
    led.add_post(
        Post(
            id="pdry",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="dry",
            state=PostState.queued,
            public_url="file://pdry",
        )
    )
    led.add_post(
        Post(
            id="pfail",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="fail",
            state=PostState.failed,
            error_reason="zernio 429",
        )
    )
    led.add_post(
        Post(
            id="pinfl",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="wait",
            state=PostState.needs_reconcile,
            submission_id="cmqzabc",
        )
    )
    led.save()
    c = home_status(cfg).counts
    assert c["failed"] == 1
    assert c["live_trackable"] == 1
    assert c["inflight"] == 1
    assert c["posted"] == 1  # https live only; file:// is not posted
    with pytest.raises(ValidationError):
        Post(
            id="pdry_ghost",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="dry",
            state=PostState.published,
            public_url="file://pdry",
        )


def test_home_awaiting_counts_moments_not_posts(tmp_path):
    # Root fix: Home 'Awaiting' is the MOMENT count (size of the Review approve-worklist), NOT the raw
    # awaiting-POST count — a clip fans out to many per-account surface posts, so counting posts overstates
    # the worklist (the live '57 posts vs 17 moments' bug).
    cfg = Config(root=tmp_path)
    _seed_accounts(
        cfg,
        [
            {"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
            {"handle": "@b", "account_id": "2", "platforms": ["instagram"], "status": "active"},
            {"handle": "@c", "account_id": "3", "platforms": ["instagram"], "status": "active"},
        ],
    )
    led = Ledger.load(cfg)
    _lineage(led)
    for i, h in enumerate(["a", "b", "c"]):  # 3 awaiting SURFACE posts, ONE moment (clip_1)
        led.add_post(
            Post(
                id=f"pa{i}",
                parent_id="clip_1",
                account=h,
                account_id=str(i + 1),
                platform=Platform.instagram,
                caption="x",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )
    led.save()
    st = home_status(cfg)
    assert st.counts["awaiting"] == 1  # ONE moment, not three posts


def test_home_awaiting_matches_review_worklist(tmp_path):
    # Home counts clips: this one waits on two accounts' feeds and is one clip to decide on.
    from fanops.studio.views_review import waiting

    cfg = Config(root=tmp_path)
    _seed_accounts(
        cfg,
        [
            {"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
            {"handle": "@b", "account_id": "2", "platforms": ["instagram"], "status": "active"},
        ],
    )
    led = Ledger.load(cfg)
    _lineage(led)
    led.add_post(
        Post(
            id="pa",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.awaiting_approval,
            public_url="https://www.instagram.com/p/pa/",
        )
    )
    led.add_post(
        Post(
            id="pb",
            parent_id="clip_1",
            account="b",
            account_id="2",
            platform=Platform.instagram,
            caption="x",
            state=PostState.awaiting_approval,
            public_url="https://www.instagram.com/p/pb/",
        )
    )
    led.save()
    shown = [p for posts in waiting(led).values() for p in posts]
    assert home_status(cfg).counts["awaiting"] == len({p.parent_id for p in shown}) == 1


def test_home_status_fail_open(tmp_path):
    from fanops.errors import ControlFileError

    cfg = Config(root=tmp_path)
    cfg.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.ledger_path.write_bytes(b"not-a-sqlite-database")
    with pytest.raises(ControlFileError):
        home_status(cfg)


# ---- Production redesign: classify_post_delivery + schedule inflight lane ----


def test_classify_post_delivery_states(tmp_path):
    p_await = Post(
        id="pa",
        parent_id="c1",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        state=PS.awaiting_approval,
    )
    p_q = Post(
        id="pq", parent_id="c1", account="a", account_id="1", platform=Platform.instagram, caption="x", state=PS.queued
    )
    p_inf = Post(
        id="pi",
        parent_id="c1",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        state=PS.needs_reconcile,
        submission_id="cmqz_real_123",
    )
    p_live = Post(
        id="pl",
        parent_id="c1",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        state=PS.published,
        public_url="https://instagram.com/reel/abc/",
    )
    p_ret = Post(
        id="pd",
        parent_id="c1",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        state=PS.retired,
        public_url="file://pd",
    )
    assert classify_post_delivery(p_await) == "awaiting"
    assert classify_post_delivery(p_q) == "queued"
    assert classify_post_delivery(p_inf) == "inflight"
    assert classify_post_delivery(p_live) == "live"
    assert classify_post_delivery(p_ret) == "retired"


def test_schedule_rows_inflight_lane(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    _lineage(led)
    led.add_post(
        Post(
            id="p_inf",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="inf",
            state=PS.needs_reconcile,
            submission_id="cmqz_abc",
            scheduled_time=_z(NOW + timedelta(hours=1)),
        )
    )
    led.add_post(
        Post(
            id="p_q",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="q",
            state=PS.queued,
            scheduled_time=_z(NOW + timedelta(hours=2)),
        )
    )
    rows = schedule_rows(led, cfg, now=NOW)
    lanes = schedule_lanes(rows)
    assert len(lanes.inflight) == 1 and lanes.inflight[0].post_id == "p_inf"
    assert lanes.inflight[0].lane == "inflight"
    assert len(lanes.upcoming) == 1


def test_posted_library_delivery_filter(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="pl",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="live",
            state=PS.published,
            public_url="https://instagram.com/x/",
        )
    )
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Post(
            id="pd",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="dry",
            state=PS.published,
            public_url="file://pd",
        )
    from fanops.studio.views_posted import posted_library

    assert len(posted_library(led, cfg, delivery="live")) == 1
    assert posted_library(led, cfg, delivery="live")[0].post_id == "pl"
    assert {r.post_id for r in posted_library(led, cfg)} == {"pl"}  # default Posted library is live only


# ---- Sprint 1: failure classification + recovery cockpit ----


def _fail_post(pid, reason, *, kind=None):
    return Post(
        id=pid,
        parent_id="c1",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        state=PS.failed,
        error_reason=reason,
        error_kind=kind,
    )


def test_classify_failure_buckets():
    assert classify_failure(_fail_post("r1", "zernio 429 too many requests", kind=ErrorKind.rate_limit)) == "rate_limit"
    assert (
        classify_failure(_fail_post("r2", "zernio upload 413 entity too large", kind=ErrorKind.oversize)) == "oversize"
    )
    assert classify_failure(_fail_post("r3", "zernio 400 bad media url", kind=ErrorKind.bad_payload)) == "bad_payload"
    assert (
        classify_failure(_fail_post("r4", "reconcile poll error: connection refused", kind=ErrorKind.transient))
        == "transient"
    )
    assert (
        classify_failure(
            _fail_post("r5", "publish failed: zernio.com Read timed out (read timeout=30)", kind=ErrorKind.transient)
        )
        == "transient"
    )
    assert classify_failure(_fail_post("r6", "something weird")) == "unknown"


def test_failure_rollup_counts_failed_posts(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(_fail_post("f429", "zernio 429", kind=ErrorKind.rate_limit))
    led.add_post(_fail_post("f413", "zernio 413", kind=ErrorKind.oversize))
    led.add_post(_fail_post("f400", "zernio 400", kind=ErrorKind.bad_payload))
    led.save()
    roll = failure_rollup(led)
    assert roll["total"] == 3
    assert roll["buckets"]["rate_limit"] == 1
    assert roll["buckets"]["oversize"] == 1
    assert roll["buckets"]["bad_payload"] == 1


def test_posted_library_stamps_failure_kind(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(_fail_post("fx", "zernio 429", kind=ErrorKind.rate_limit))
    from fanops.studio.views_posted import posted_library

    row = posted_library(led, cfg, delivery="failed")[0]
    assert row.failure_kind == "rate_limit"


def test_error_kind_ignores_digits_in_error_reason():
    """MOL-781 negative control: prose containing 400/429 cannot override typed error_kind."""
    from fanops.post.publish_errors import is_transient_failure
    from fanops.studio.views_posted import operator_error

    p = _fail_post("neg", "operator note mentions 400 and 429 deliberately", kind=ErrorKind.transient)
    assert classify_failure(p) == "transient"
    assert is_transient_failure(p) is True
    assert operator_error(p.error_reason, kind=classify_failure(p)) == "Network blip"


def test_inflight_headline_from_token_provenance():
    from fanops.studio.views_schedule import inflight_headline

    fake = _fail_post("f", "x")
    fake.submission_id = "fanops_abc"
    assert inflight_headline(fake) == "No backend id — cannot fetch a link"
    real = _fail_post("r", "x")
    real.submission_id = "cmtgxb3ma000ep87wxbmawjms"
    assert inflight_headline(real) == "Waiting for link"
    none = _fail_post("n", "x")
    none.submission_id = None
    assert inflight_headline(none) == "No backend id — cannot fetch a link"


def test_posted_library_failure_kind_filter(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(_fail_post("a", "zernio 429", kind=ErrorKind.rate_limit))
    led.add_post(_fail_post("b", "zernio 413", kind=ErrorKind.oversize))
    from fanops.studio.views_posted import posted_library

    assert len(posted_library(led, cfg, delivery="failed", failure_kind="rate_limit")) == 1
    assert posted_library(led, cfg, delivery="failed", failure_kind="rate_limit")[0].post_id == "a"


def test_auth_failures_are_labeled_and_never_retryable():
    # The auth kind exists so a dead channel credential (a channel needing a reconnect) stops masquerading as
    # a retryable "unknown": recover_posts consumes _RETRYABLE_FAILURES directly, so this pin is the
    # behavior "retry skips auth-dead posts instead of re-burning them until reconnect".
    from fanops.studio.views_posted import _FAILURE_KINDS, _RETRYABLE_FAILURES, failure_label

    assert "auth" in _FAILURE_KINDS
    assert "auth" not in _RETRYABLE_FAILURES
    assert failure_label("auth") == "Reconnect account"


# ---- the counting-stop alert on every page (Unit: tag-source-health) ----


def _counting_stop(cfg, **stop):
    import json

    p = cfg.control / "tag_activity.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "holds": {
                    "tiktok": {
                        "until": "2026-12-17T12:00:00Z",
                        "reason": "blocked",
                        "since": "2026-12-16T12:00:00Z",
                        **stop,
                    }
                }
            }
        )
    )
    return p


def test_strip_alerts_a_counting_stop_that_failed_its_retry_or_changed_shape(tmp_path):
    """The strip reads tag_activity.json only. A first stop clears itself and raises no alert; a stop whose retry
    failed too, or an answer whose shape changed, does. A torn file raises none and is logged (fail-open)."""
    from fanops.config import Config
    from fanops.studio.views import build_system_strip

    cfg = Config(root=tmp_path)
    _counting_stop(cfg, streak=1)
    assert build_system_strip(cfg)["counting_stopped"] == []
    _counting_stop(cfg, streak=2)
    assert build_system_strip(cfg)["counting_stopped"] == [
        {"platform": "tiktok", "name": "TikTok", "reason": "blocked", "since": "2026-12-16T12:00:00Z"}
    ]
    _counting_stop(cfg, streak=1, reason="shape")
    assert [a["reason"] for a in build_system_strip(cfg)["counting_stopped"]] == ["shape"]
    _counting_stop(cfg).write_text("{torn")
    assert build_system_strip(cfg)["counting_stopped"] == []
    assert '"outcome":"read_failed"' in cfg.log_path.read_text()


def test_every_page_carries_the_counting_stop_alert(tmp_path):
    from fanops.config import Config
    from fanops.studio.app import create_app

    cfg = Config(root=tmp_path)
    _counting_stop(cfg, streak=2)
    app = create_app(cfg)
    app.config.update(TESTING=True)
    body = app.test_client().get("/golive").get_data(as_text=True)
    assert '<a class="strip-alert danger" href="/golive"' in body
    assert "TikTok counting stopped (blocked) since 2026-12-16" in body
