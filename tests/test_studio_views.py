# tests/test_studio_views.py — CREATE
import json
from datetime import UTC, datetime, timedelta

import pytest

from fanops.batches import create_batch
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
    LiftRow,
    account_median_deltas,
    classify_failure,
    classify_post_delivery,
    failure_rollup,
    lift_rows,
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


def test_lift_empty_no_analyzed_posts(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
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
            state=PostState.queued,
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    view = lift_rows(led)
    assert view.variant_rows == []
    assert "No results yet" in view.variant_empty_reason


def test_lift_empty_state_names_zernio(tmp_path):
    # M2: the empty-state names the scheduler that brings analytics back (Zernio), not some other backend's key.
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"})
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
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
            state=PostState.queued,
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    reason = lift_rows(led).variant_empty_reason
    assert "zernio" in reason.lower() and "ZERNIO_API_KEY" in reason  # no key value rendered, just the env var name


def _lift_post(led, pid, hook, lift, *, degraded=False):
    cid, mid = f"clip_{pid}", f"mom_{pid}"
    if not led.sources.get("src_1"):
        led.add_source(Source(id="src_1", source_path="/videos/show.mp4", language="en"))
    led.add_moment(
        Moment(
            id=mid,
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            state=MomentState.clipped,
            hook=hook,
        )
    )
    led.add_clip(Clip(id=cid, parent_id=mid, path=f"/clips/{cid}.mp4", state=ClipState.queued))
    m = {"lift_score": lift}
    if degraded:
        m |= {"lift_degraded": True, "lift_missing_keys": ["saves", "retention"]}
    led.add_post(
        Post(
            id=pid,
            parent_id=cid,
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.analyzed,
            metrics=m,
            public_url=f"https://www.instagram.com/p/{pid}/",
        )
    )


def test_lift_analyzed_but_no_hook(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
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
            state=PostState.analyzed,
            metrics={"lift_score": 50.0},
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    view = lift_rows(led)
    assert view.variant_rows == []
    assert "hook" in (view.variant_empty_reason or "").lower()


def test_lift_ranks_variants_by_lift_score(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    _lift_post(led, "p_lo", "CALM", 10.0)
    _lift_post(led, "p_hi", "HYPE", 90.0)
    view = lift_rows(led)
    assert view.variant_empty_reason is None
    assert [r.variant_hook for r in view.variant_rows] == ["HYPE", "CALM"]
    assert view.variant_rows[0].lift_score == 90.0


def test_lift_row_carries_degraded_marker(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    _lift_post(led, "p_deg", "HYPE", 50.0, degraded=True)
    _lift_post(led, "p_ok", "CALM", 40.0, degraded=False)
    rows = {r.variant_hook: r for r in lift_rows(led).variant_rows}
    assert rows["HYPE"].lift_degraded is True and "saves" in (rows["HYPE"].lift_missing or [])
    assert rows["CALM"].lift_degraded is False


def _deg_post(led, pid, hook, lift, degraded):
    _lift_post(led, pid, hook, lift, degraded=degraded)


def test_lift_all_degraded_reports_table_level_fact(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    for i in range(4):
        _deg_post(led, f"p{i}", f"H{i}", 10.0 * i, degraded=True)  # 4/4 degraded
    view = lift_rows(led)
    assert view.degraded_count == 4 and view.degraded_total == 4
    assert view.degraded_mostly is True  # 100% > 50% -> table-level


def test_lift_majority_degraded_is_mostly(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    for i in range(3):
        _deg_post(led, f"p{i}", f"H{i}", 10.0 * i, degraded=True)  # 3 degraded
    _deg_post(led, "pok", "OK", 99.0, degraded=False)  # 1 clean -> 3/4 = 75%
    view = lift_rows(led)
    assert view.degraded_count == 3 and view.degraded_total == 4
    assert view.degraded_mostly is True  # 75% > 50% -> table-level


def test_lift_minority_degraded_is_not_mostly(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    _deg_post(led, "pdeg", "DEG", 10.0, degraded=True)  # 1 degraded
    for i in range(3):
        _deg_post(led, f"pok{i}", f"OK{i}", 20.0 + i, degraded=False)  # 3 clean -> 1/4 = 25%
    view = lift_rows(led)
    assert view.degraded_count == 1 and view.degraded_total == 4
    assert view.degraded_mostly is False  # 25% <= 50% -> loud per-row badge stays


def test_lift_no_degraded_is_not_mostly(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    for i in range(3):
        _deg_post(led, f"pok{i}", f"OK{i}", 10.0 + i, degraded=False)
    view = lift_rows(led)
    assert view.degraded_count == 0 and view.degraded_mostly is False


def test_lift_empty_view_degraded_summary_safe(tmp_path):
    # no analyzed variant posts -> the summary fields must be well-defined (no note, not mostly)
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    _lineage(led)
    view = lift_rows(led)
    assert view.variant_rows == []
    assert view.degraded_count == 0 and view.degraded_total == 0 and view.degraded_mostly is False


# ── T-15 (MOL-102): Δ-vs-account-MEDIAN annotator (additive sibling of lineage_stats' Δ-vs-best) ──────


def _lr(account, lift, hook="h"):
    return LiftRow(variant_hook=hook, account=account, platform="instagram", lift_score=lift)


def test_account_median_deltas_stamps_delta_vs_group_median():
    # median of [10, 30, 50] = 30 -> deltas -20 / 0 / +20 for the same account.
    rows = [_lr("a", 10.0), _lr("a", 30.0), _lr("a", 50.0)]
    out = account_median_deltas(rows)
    assert [r.delta_vs_account_median for r in out] == [-20.0, 0.0, 20.0]


def test_account_median_deltas_even_count_uses_mean_of_middle_two():
    # statistics.median of [10, 20, 30, 40] = 25 -> matches stdlib semantics, not a pick-one.
    rows = [_lr("a", 10.0), _lr("a", 20.0), _lr("a", 30.0), _lr("a", 40.0)]
    out = account_median_deltas(rows)
    assert [r.delta_vs_account_median for r in out] == [-15.0, -5.0, 5.0, 15.0]


def test_account_median_deltas_single_row_account_stays_none():
    # a median vs a single data point is degenerate -> no chip (mirrors lineage_stats' measured guard).
    rows = [_lr("solo", 42.0)]
    out = account_median_deltas(rows)
    assert out[0].delta_vs_account_median is None


def test_account_median_deltas_groups_are_per_account():
    # @a has 2 rows (median 15), @b has 1 row -> @b stays None, @a is deltated against ITS own median.
    a1, a2, b1 = _lr("a", 10.0), _lr("a", 20.0), _lr("b", 99.0)
    out = account_median_deltas([a1, a2, b1])
    oa1, oa2, ob1 = out
    assert [oa1.delta_vs_account_median, oa2.delta_vs_account_median] == [-5.0, 5.0]
    assert ob1.delta_vs_account_median is None


def test_account_median_deltas_excludes_unmeasured_rows_from_median_and_delta():
    # a None lift_score is excluded from the median AND never stamped; a group needs >=2 MEASURED rows.
    measured1, measured2 = _lr("a", 10.0), _lr("a", 30.0)
    unmeasured = LiftRow(variant_hook="u", account="a", platform="instagram", lift_score=None)  # type: ignore[arg-type]
    out = account_median_deltas([measured1, unmeasured, measured2])
    om1, ou, om2 = out
    assert [om1.delta_vs_account_median, om2.delta_vs_account_median] == [-10.0, 10.0]  # median 20
    assert ou.delta_vs_account_median is None


def test_account_median_deltas_one_measured_plus_unmeasured_stays_none():
    # only ONE measured row in the group (the other is None) -> degenerate, no delta.
    measured = _lr("a", 50.0)
    unmeasured = LiftRow(variant_hook="u", account="a", platform="instagram", lift_score=None)  # type: ignore[arg-type]
    out = account_median_deltas([measured, unmeasured])
    assert out[0].delta_vs_account_median is None


def test_account_median_deltas_returns_new_rows_originals_untouched():
    originals = [_lr("a", 10.0), _lr("a", 30.0), _lr("a", 50.0)]
    out = account_median_deltas(originals)
    assert all(r.delta_vs_account_median is None for r in originals)
    assert [r.delta_vs_account_median for r in out] == [-20.0, 0.0, 20.0]
    assert all(o is not n for o, n in zip(originals, out, strict=True))


def test_account_median_deltas_fail_open_on_bad_input():
    with pytest.raises(TypeError):
        account_median_deltas(None)


def test_lift_row_carries_account_median_delta_field():
    # the additive field exists and defaults None WITHOUT disturbing the existing delta_vs_best.
    r = _lr("a", 5.0)
    assert r.delta_vs_account_median is None and r.delta_vs_best is None


def test_lift_page_renders_delta_arrow_glyphs(tmp_path):
    # end-to-end: /lift shows a green ▲ for the above-median row and a red ▼ for the below-median one.
    # The ledger is PERSISTED (the /lift route does a fresh Ledger.load), so seed via a transaction.
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/videos/show.mp4", language="en"))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="big drop",
                state=MomentState.clipped,
                hook="SHARED",
            )
        )
        led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/clips/clip_1.mp4", state=ClipState.queued))
        for pid, lift in (("p_lo", 10.0), ("p_mid", 30.0), ("p_hi", 50.0)):
            led.add_post(
                Post(
                    id=pid,
                    parent_id="clip_1",
                    account="a",
                    account_id="1",
                    platform=Platform.instagram,
                    caption="x",
                    state=PostState.analyzed,
                    metrics={"lift_score": lift},
                    public_url=f"https://www.instagram.com/p/{pid}/",
                )
            )
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    h = app.test_client().get("/posted").data.decode()  # U10: the Lift lens is folded onto /posted
    assert "delta-arrow" in h and "delta-up" in h and "delta-down" in h  # median 30 -> HYPE +20 up, CALM -20 down
    assert "▲" in h and "▼" in h


def test_lift_compound_row_demotes_delta_vs_best_when_arrow_shows(tmp_path):
    # MOL-111 item 1: a row with BOTH the T-15 delta-arrow (vs account median) AND a lineage Δ-vs-best
    # must not render two parallel visible comparatives. The T-15 arrow stays visible; the Δ-vs-best
    # figure is demoted into a title= attribute (no visible "vs best" text on that row).
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/videos/show.mp4", language="en"))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="big drop",
                state=MomentState.clipped,
                hook="SHARED",
            )
        )
        led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/clips/clip_1.mp4", state=ClipState.queued))
        for pid, lift in (("p_lo", 10.0), ("p_mid", 30.0), ("p_hi", 50.0)):
            led.add_post(
                Post(
                    id=pid,
                    parent_id="clip_1",
                    account="a",
                    account_id="1",
                    platform=Platform.instagram,
                    caption="x",
                    state=PostState.analyzed,
                    metrics={"lift_score": lift},
                    public_url=f"https://www.instagram.com/p/{pid}/",
                )
            )
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    h = app.test_client().get("/posted").data.decode()  # U10: the Lift lens is folded onto /posted
    # U10: MOL-111 is a LIFT-LENS-row guarantee. Scope the assertion to the lens slice (everything from the
    # "Lift by variant" heading down) — the Posted LIBRARY above it legitimately renders its own Δ-vs-best
    # via lineage_delta for the same clip's siblings, which is unrelated to the lens's arrow/best demotion.
    lens = h.split("Lift by variant", 1)[1]
    assert "delta-arrow" in lens  # the T-15 arrow still renders (visible comparative)
    assert "delta-best" not in lens  # the Δ-vs-best figure is NOT a visible cell span in the lens
    assert "vs best" in h  # ...but its value survives, in a title= attribute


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
            lift_score=None,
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
            lift_score=None,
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
            lift_score=None,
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
            lift_score=None,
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
            lift_score=None,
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
            lift_score=None,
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
    assert st.mode == "off" and st.is_live is False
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
    # the worklist (the live '57 posts vs 17 moments' bug). awaiting_posts retains the raw count for the tip.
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
    assert st.counts["awaiting_posts"] == 3  # raw surface count retained (Home tooltip)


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


def test_home_status_by_account(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_home(cfg)
    assert home_status(cfg).by_account == {"a": 2, "b": 1}  # on-disk post facts, never fabricated


def test_home_status_batches_count(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    led = Ledger.load(cfg)
    create_batch(led, name="Launch", target_accounts=["a"], now_iso="2026-06-22T00:00:00.000001Z")
    led.save()
    assert home_status(cfg).counts["batches"] == 1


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
