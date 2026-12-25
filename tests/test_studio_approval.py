# tests/test_studio_approval.py — Studio batch approval actions (checkpoint 1): multi-select,
# idempotent, never a 500. Posts born
# awaiting_approval are promoted/rejected here; publish_now stays queued-only (the gate).
import pytest

pytest.importorskip("flask")
import json
from datetime import UTC, datetime, timedelta

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio import actions_approve, actions_publish, actions_schedule

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_FUTURE = "2099-01-01T00:00:00Z"


def _c1_lineage(led):
    """Give `c1` the moment/source rows every post below already names. It never had them — harmless while
    the approve guard read `clip is not None and (...)`, which failed OPEN on a missing clip row; the guard
    now asks `Ledger.can_promote`, which fails CLOSED, so a fixture must describe a lineage that could exist."""
    if "src_1" in led.sources:
        return
    led.add_source(Source(id="src_1", source_path="/v/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_c1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="c1", parent_id="mom_c1", path="/c/c1.mp4", state=ClipState.queued))


def _seed(cfg, pid, state=PostState.awaiting_approval, when=_FUTURE):
    with Ledger.transaction(cfg) as led:
        _c1_lineage(led)
        led.add_post(
            Post(
                id=pid,
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="fire",
                state=state,
                scheduled_time=when,
                public_url="https://www.instagram.com/p/c1/",
            )
        )


def test_approve_posts_only_selected(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, "p1")
    _seed(cfg, "p2")
    r = actions_approve.approve_posts(cfg, ["p1"], now=_NOW)
    assert r.ok and r.detail["approved"] == 1
    led = Ledger.load(cfg)
    assert led.posts["p1"].state is PostState.queued
    assert led.posts["p2"].state is PostState.awaiting_approval


def test_approve_posts_empty_ids_is_ok_noop(tmp_path):
    cfg = Config(root=tmp_path)
    r = actions_approve.approve_posts(cfg, [], now=_NOW)
    assert r.ok and r.detail["approved"] == 0


def test_approve_posts_repeat_does_not_respread(tmp_path):
    # approve_post no-ops once the post is queued. A second approve of that id must not
    # report a promotion or re-spread the account — including a sibling already queued.
    cfg = Config(root=tmp_path)
    _seed(cfg, "p1")
    with Ledger.transaction(cfg) as led:
        led.add_post(
            Post(
                id="q1",
                parent_id="c1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="queued",
                state=PostState.queued,
                scheduled_time="2099-06-01T00:00:00Z",
                public_url="file://q1",
            )
        )
    r1 = actions_approve.approve_posts(cfg, ["p1"], now=_NOW)
    assert r1.ok and r1.detail["approved"] == 1
    led = Ledger.load(cfg)
    p_time, q_time = led.posts["p1"].scheduled_time, led.posts["q1"].scheduled_time
    r2 = actions_approve.approve_posts(cfg, ["p1"], now=_NOW + timedelta(hours=3))
    assert r2.ok and r2.detail["approved"] == 0
    led = Ledger.load(cfg)
    assert led.posts["p1"].state is PostState.queued
    assert led.posts["p1"].scheduled_time == p_time
    assert led.posts["q1"].scheduled_time == q_time


def test_reject_posts_marks_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, "p1")
    r = actions_approve.reject_posts(cfg, ["p1"])
    assert r.ok and Ledger.load(cfg).posts["p1"].state is PostState.rejected


def test_reject_posts_reports_only_what_it_discarded(tmp_path):
    # MOL-834: banner count must match audit — Ledger.reject_post no-ops on queued/unknown ids,
    # so detail["rejected"] is len(audited_ids), not the offered selection size.
    cfg = Config(root=tmp_path)
    _seed(cfg, "p1", state=PostState.awaiting_approval)
    _seed(cfg, "p2", state=PostState.queued)
    r = actions_approve.reject_posts(cfg, ["p1", "p2", "nope"])
    assert r.ok and r.detail["rejected"] == 1
    led = Ledger.load(cfg)
    assert led.posts["p1"].state is PostState.rejected
    assert led.posts["p2"].state is PostState.queued
    r2 = actions_approve.reject_posts(cfg, ["p2", "nope"])
    assert r2.ok and r2.detail["rejected"] == 0


def test_unapprove_post_sends_back_to_review(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, "p1", state=PostState.queued)
    r = actions_approve.unapprove_post(cfg, "p1")
    assert r.ok and Ledger.load(cfg).posts["p1"].state is PostState.awaiting_approval


def test_publish_now_rejects_awaiting_approval(tmp_path):
    # The gate at the publish boundary: an unapproved post cannot be force-published from the UI.
    cfg = Config(root=tmp_path)
    _seed(cfg, "p1")
    r = actions_publish.publish_now(cfg, "p1", confirmed=True)
    assert not r.ok and "queued" in r.error


# ---- checkpoint 2: Review approval UI (views + routes) ----


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _seed_review(cfg, *, state=PostState.awaiting_approval, pid="p1", when=_FUTURE):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}]})
    )
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/show.mp4", language="en"))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="drop",
                transcript_excerpt="go",
                state=MomentState.clipped,
            )
        )
        led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c/clip_1.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id=pid,
                parent_id="clip_1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="EDIT ME",
                state=state,
                scheduled_time=when,
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )


def _seed_day_lineage(cfg, *, source_day, mint):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}]})
    )
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/show.mp4", language="en", created_at=source_day))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="drop",
                transcript_excerpt="go",
                state=MomentState.clipped,
            )
        )
        led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c/clip_1.mp4", state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="clip_1",
                account="a",
                account_id="1",
                created_at=mint,
                platform=Platform.instagram,
                caption="x",
                state=PostState.awaiting_approval,
                scheduled_time=_FUTURE,
                public_url="https://www.instagram.com/p/p1/",
            )
        )


def test_post_approve_route_promotes_and_drops_from_review(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_review(cfg, pid="p1")
    r = _client(cfg).post("/posts/approve", data={"ids": ["p1"]})
    assert r.status_code == 200
    assert Ledger.load(cfg).posts["p1"].state is PostState.queued
    # the approved post is no longer in the review worklist
    assert b'value="p1"' not in r.data


def test_post_reject_route_marks_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_review(cfg, pid="p1")
    r = _client(cfg).post("/posts/reject", data={"ids": ["p1"]})
    assert r.status_code == 200 and Ledger.load(cfg).posts["p1"].state is PostState.rejected


def test_awaiting_post_is_editable_before_approval(tmp_path):
    # the operator edits/reschedules BEFORE approving — the editable guard must accept awaiting_approval.
    cfg = Config(root=tmp_path)
    _seed_review(cfg, pid="p1", when=_FUTURE)
    r = actions_schedule.reschedule_post(cfg, "p1", "2099-06-06T12:00:00Z", now=_NOW)
    assert r.ok and Ledger.load(cfg).posts["p1"].scheduled_time == "2099-06-06T12:00:00Z"


# ---- P1: an approval gives each post a time ahead (no silent publish-now) ----
def _approval_now():
    return datetime(2026, 6, 20, 12, 0, 0, tzinfo=UTC)


def test_approve_posts_untimed_gets_suggestion_not_now(tmp_path):
    from datetime import timedelta

    from fanops.timeutil import iso_z, parse_iso

    cfg = Config(root=tmp_path)
    now = _approval_now()
    now_iso = iso_z(now)
    _seed_review(cfg, pid="p_untimed", when=None)  # born with NO time
    far = iso_z(now + timedelta(hours=9))
    with Ledger.transaction(cfg) as led:  # a sibling with a still-future operator time
        led.add_post(
            Post(
                id="p_future",
                parent_id="clip_1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.awaiting_approval,
                scheduled_time=far,
                public_url="https://www.instagram.com/p/p_future/",
            )
        )
    r = actions_approve.approve_posts(cfg, ["p_untimed", "p_future"], now=now)
    assert r.ok
    led = Ledger.load(cfg)
    pu = led.posts["p_untimed"]
    pf = led.posts["p_future"]
    assert pu.state is PostState.queued and pf.state is PostState.queued
    assert pu.scheduled_time and pf.scheduled_time
    assert parse_iso(pu.scheduled_time) > now and pu.scheduled_time != now_iso  # strictly-future, not now
    assert parse_iso(pf.scheduled_time) > now
    # MOL-869: post-promote respread — same-account batch is pairwise-distinct (keep-future would lockstep)
    assert pu.scheduled_time != pf.scheduled_time
    gap_min = abs((parse_iso(pu.scheduled_time) - parse_iso(pf.scheduled_time)).total_seconds()) / 60.0
    assert gap_min >= 30.0, f"per-account cadence floor violated: gap_min={gap_min}"


# ---- M3b: bulk approve at two scopes — all-accounts-of-a-moment + one-account-across-the-video ----
def _seed_two_accounts(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
                    {"handle": "@b", "account_id": "2", "platforms": ["instagram"], "status": "active"},
                ]
            }
        )
    )


def _awaiting(led, pid, *, clip="clip_1", acct="a", aid="1", batch=None, when=_FUTURE):
    led.add_post(
        Post(
            id=pid,
            parent_id=clip,
            account=acct,
            account_id=aid,
            platform=Platform.instagram,
            caption="x",
            state=PostState.awaiting_approval,
            scheduled_time=when,
            batch_id=batch,
            public_url="https://www.instagram.com/p/sweep/",
        )
    )


def _seed_review_lineage(cfg):  # two clips on one moment so the route tests render real cards
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/s.mp4", language="en"))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="r",
                state=MomentState.clipped,
            )
        )
        for cid in ("clip_1", "clip_2"):
            led.add_clip(Clip(id=cid, parent_id="mom_1", path=f"/c/{cid}.mp4", state=ClipState.queued))


def test_approve_posts_large_batch_requires_confirm(tmp_path):
    from fanops.studio.actions_approve import BULK_APPROVE_CONFIRM_AT

    cfg = Config(root=tmp_path)
    ids = [f"p{i}" for i in range(BULK_APPROVE_CONFIRM_AT + 1)]
    with Ledger.transaction(cfg) as led:
        _c1_lineage(led)
        for pid in ids:
            led.add_post(
                Post(
                    id=pid,
                    parent_id="c1",
                    account="a",
                    account_id="x",
                    platform=Platform.instagram,
                    caption="c",
                    state=PostState.awaiting_approval,
                )
            )
    res = actions_approve.approve_posts(cfg, ids, confirmed=False)
    assert not res.ok and "approved" in (res.error or "").lower()
    res2 = actions_approve.approve_posts(cfg, ids, confirmed=True)
    assert res2.ok and res2.detail["approved"] == len(ids)


# ---- MOL-797: the platform-cap drop in bulk approve is COUNTED and SHOWN, never silent ----
# _approve_ids_with_render refuses a post whose realized cut exceeds PLATFORM_MAX_SECONDS. The refusal is
# right — the platform would reject the upload — but it used to `continue` with no counter and no detail
# key, so ticking N came back "Approved N-1" with nothing accounting for the missing one. These lock the
# REPORTING; the cap's value, its policy and when it fires are deliberately untouched.
_OVER_IG_CAP_S = 120.0  # Instagram's cap is 90s (models.PLATFORM_MAX_SECONDS)
_CAP_COPY = "longer than the platform allows"


def _seed_cap_lineage(cfg, *, hook_removed=None):
    """clip_fits: no cut_seconds -> the 7s moment envelope, under every cap. clip_long: a realized 120s cut."""
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/s.mp4", language="en"))
        led.add_moment(
            Moment(
                id="mom_1",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="r",
                state=MomentState.clipped,
                hook_removed=hook_removed,
            )
        )
        led.add_clip(Clip(id="clip_fits", parent_id="mom_1", path="/c/clip_fits.mp4", state=ClipState.queued))
        led.add_clip(
            Clip(
                id="clip_long",
                parent_id="mom_1",
                path="/c/clip_long.mp4",
                state=ClipState.queued,
                cut_seconds=_OVER_IG_CAP_S,
            )
        )


def test_approve_counts_the_post_the_platform_cap_dropped(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_two_accounts(cfg)
    _seed_cap_lineage(cfg)
    with Ledger.transaction(cfg) as led:
        _awaiting(led, "p_fits", clip="clip_fits", acct="a", aid="1")
        _awaiting(led, "p_long", clip="clip_long", acct="a", aid="1")
    r = actions_approve.approve_posts(cfg, ["p_fits", "p_long"], now=_NOW)
    assert r.ok and r.detail["approved"] == 1 and r.detail["cut_over_cap"] == 1
    led = Ledger.load(cfg)
    assert led.posts["p_fits"].state is PostState.queued
    assert led.posts["p_long"].state is PostState.awaiting_approval  # the cap's BEHAVIOUR is unchanged


def test_approve_reports_zero_dropped_when_nothing_is_over_cap(tmp_path):
    # negative control: the counter must not fire on an ordinary approve, or the banner cries wolf forever.
    cfg = Config(root=tmp_path)
    _seed_two_accounts(cfg)
    _seed_cap_lineage(cfg)
    with Ledger.transaction(cfg) as led:
        _awaiting(led, "p_fits", clip="clip_fits", acct="a", aid="1")
    r = actions_approve.approve_posts(cfg, ["p_fits"], now=_NOW)
    assert r.ok and r.detail["approved"] == 1 and r.detail["cut_over_cap"] == 0


def test_approve_route_tells_the_operator_the_cap_dropped_one(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_two_accounts(cfg)
    _seed_cap_lineage(cfg)
    with Ledger.transaction(cfg) as led:
        _awaiting(led, "p_fits", clip="clip_fits", acct="a", aid="1")
        _awaiting(led, "p_long", clip="clip_long", acct="a", aid="1")
    html = _client(cfg).post("/posts/approve", data={"ids": ["p_fits", "p_long"]}).data.decode()
    assert "Approved 1" in html and "1 skipped" in html and _CAP_COPY in html
    led = Ledger.load(cfg)
    assert led.posts["p_fits"].state is PostState.queued
    assert led.posts["p_long"].state is PostState.awaiting_approval


def test_approve_route_still_reports_a_drop_that_took_the_whole_tick(tmp_path):
    """The branch that would otherwise stay silent: `approved_scheduled` is only set when >=1 post promoted,
    so an all-dropped tick falls to the plain `approved is defined` copy — which read 'Approved 0 — on
    schedule.' and named nothing at all."""
    cfg = Config(root=tmp_path)
    _seed_two_accounts(cfg)
    _seed_cap_lineage(cfg)
    with Ledger.transaction(cfg) as led:
        _awaiting(led, "p_long", clip="clip_long", acct="a", aid="1")
    html = _client(cfg).post("/posts/approve", data={"ids": ["p_long"]}).data.decode()
    assert "1 skipped" in html and _CAP_COPY in html
    assert Ledger.load(cfg).posts["p_long"].state is PostState.awaiting_approval


def test_approve_route_says_nothing_about_a_cap_when_nothing_was_dropped(tmp_path):
    # the negative control at the SURFACE: a clean approve renders no skip clause (a clause that always
    # renders proves nothing about the one that matters).
    cfg = Config(root=tmp_path)
    _seed_two_accounts(cfg)
    _seed_cap_lineage(cfg)
    with Ledger.transaction(cfg) as led:
        _awaiting(led, "p_fits", clip="clip_fits", acct="a", aid="1")
    html = _client(cfg).post("/posts/approve", data={"ids": ["p_fits"]}).data.decode()
    assert "Approved 1" in html and _CAP_COPY not in html


# ---- a non-active row and a retired lineage are COUNTED and SHOWN, same as the cap drop ----
# The approve gate already refuses both and puts the counts on the result. The review POST
# re-renders this panel, which named only the cap, so a planned account came back 200 with the
# same posts. Who is active, and who may be approved, stay as they were.
_NOT_ACTIVE = "skipped — the account is not active"
_RETIRED_SKIP = "skipped — retired, not eligible for approval"


def _seed_active_and(cfg, status):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
                    {"handle": "@b", "account_id": "2", "platforms": ["instagram"], "status": status},
                ]
            }
        )
    )


def test_approve_route_names_a_planned_skip_beside_an_approval(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_active_and(cfg, "planned")
    _seed_review_lineage(cfg)
    with Ledger.transaction(cfg) as led:
        _awaiting(led, "p_ok", clip="clip_1", acct="a", aid="1")
        _awaiting(led, "p_planned", clip="clip_2", acct="b", aid="2")
    html = _client(cfg).post("/posts/approve", data={"ids": ["p_ok", "p_planned"]}).data.decode()
    assert "Approved 1" in html and f"1 {_NOT_ACTIVE} (planned)." in html
    led = Ledger.load(cfg)
    assert led.posts["p_ok"].state is PostState.queued
    assert led.posts["p_planned"].state is PostState.awaiting_approval


def test_approve_route_names_every_planned_skip_when_none_promote(tmp_path):
    """Nothing promoted: the banner would otherwise read 'Approved 0 — on schedule.' and stop."""
    cfg = Config(root=tmp_path)
    _seed_active_and(cfg, "planned")
    _seed_review_lineage(cfg)
    with Ledger.transaction(cfg) as led:
        _awaiting(led, "p1", clip="clip_1", acct="b", aid="2")
        _awaiting(led, "p2", clip="clip_2", acct="b", aid="2")
    html = _client(cfg).post("/posts/approve", data={"ids": ["p1", "p2"]}).data.decode()
    assert f"2 {_NOT_ACTIVE} (planned)." in html
    led = Ledger.load(cfg)
    assert led.posts["p1"].state is PostState.awaiting_approval
    assert led.posts["p2"].state is PostState.awaiting_approval


def test_approve_route_names_the_status_the_row_has(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_active_and(cfg, "retired")
    _seed_review_lineage(cfg)
    with Ledger.transaction(cfg) as led:
        _awaiting(led, "p_rest", clip="clip_1", acct="b", aid="2")
    html = _client(cfg).post("/posts/approve", data={"ids": ["p_rest"]}).data.decode()
    assert f"1 {_NOT_ACTIVE} (retired)." in html and "(planned)" not in html
    assert Ledger.load(cfg).posts["p_rest"].state is PostState.awaiting_approval


def test_approve_route_names_a_retired_lineage_skip(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_two_accounts(cfg)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/s.mp4", language="en"))
        led.add_moment(
            Moment(
                id="mom_dead",
                parent_id="src_1",
                content_token="0-7",
                start=0,
                end=7,
                reason="r",
                state=MomentState.retired,
            )
        )
        led.add_clip(Clip(id="clip_dead", parent_id="mom_dead", path="/c/clip_dead.mp4", state=ClipState.queued))
        _awaiting(led, "p_dead", clip="clip_dead", acct="a", aid="1")
    html = _client(cfg).post("/posts/approve", data={"ids": ["p_dead"]}).data.decode()
    assert f"1 {_RETIRED_SKIP}." in html
    assert Ledger.load(cfg).posts["p_dead"].state is PostState.awaiting_approval


def test_approve_route_stays_quiet_when_nothing_was_skipped(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_two_accounts(cfg)
    _seed_review_lineage(cfg)
    with Ledger.transaction(cfg) as led:
        _awaiting(led, "p_ok", clip="clip_1", acct="a", aid="1")
    html = _client(cfg).post("/posts/approve", data={"ids": ["p_ok"]}).data.decode()
    assert "Approved 1" in html and _NOT_ACTIVE not in html and _RETIRED_SKIP not in html
