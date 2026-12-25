# tests/test_studio_account_filter.py — P5: per-account cockpit. A pure read-model filter (?account=<handle>)
# + chips + Schedule account-grouping + Results time/metric breakdown columns. No mutation, no schema,
# no accounts.json/Post change; the account UNIVERSE is derived from the posts in each list, never from
# Accounts.active() (so a retired account's history stays filterable). The htmx-swap-after-mutation
# scope-preservation (R1) rides the account on the POST URL into request.args.
import json
from datetime import UTC, datetime, timedelta

import pytest

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from tests.conftest import at_72h

NOW = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)


def _z(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _seed_accounts(cfg, handles=("a", "b")):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": h, "account_id": "1", "platforms": ["instagram"], "status": "active"} for h in handles
                ]
            }
        )
    )


def _lineage(led, *, cid="clip_1", mid="mom_1", sid="src_1"):
    led.add_source(Source(id=sid, source_path="/v/show.mp4", language="en"))
    led.add_moment(
        Moment(id=mid, parent_id=sid, content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped)
    )
    led.add_clip(Clip(id=cid, parent_id=mid, path="/c/clip.mp4", state=ClipState.queued))


# ---- T1: accounts_in helper (dual row-shape) + Review account filter ----
# the card itself still carries BOTH surfaces (the fan-out is one card); only cards with NO @a surface drop


# ---- T2: Schedule filter + account grouping ----
def _queued(led, pid, account, hours):
    led.add_post(
        Post(
            id=pid,
            parent_id="clip_1",
            account=account,
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.queued,
            scheduled_time=_z(NOW + timedelta(hours=hours)),
        )
    )


def test_schedule_rows_filtered_by_account(tmp_path):
    from fanops.studio.views_schedule import schedule_rows

    cfg = Config(root=tmp_path)
    _seed_accounts(cfg)
    led = Ledger.load(cfg)
    _lineage(led)
    _queued(led, "p_a", "a", 3)
    _queued(led, "p_b", "b", 4)
    rows = schedule_rows(led, cfg, now=NOW, account="a")
    assert {r.post_id for r in rows} == {"p_a"}


def test_schedule_rows_none_account_unchanged(tmp_path):
    from fanops.studio.views_schedule import schedule_rows

    cfg = Config(root=tmp_path)
    _seed_accounts(cfg)
    led = Ledger.load(cfg)
    _lineage(led)
    _queued(led, "p_b", "b", 4)
    _queued(led, "p_a", "a", 1)
    base = [r.post_id for r in schedule_rows(led, cfg, now=NOW)]
    assert base == [r.post_id for r in schedule_rows(led, cfg, now=NOW, account=None)]  # identical
    assert base == ["p_a", "p_b"]  # still pure time-sort (1h before 4h), NOT account-grouped


# ---- T3: Posted filter + metric breakdown ----
def _published(led, pid, account, *, metrics, when="2026-06-01T00:00:00Z"):
    led.add_clip(
        Clip(id="clip_1", parent_id="m1", path="/c.mp4", state=ClipState.queued)
    ) if "clip_1" not in led.clips else None
    led.add_post(
        Post(
            id=pid,
            parent_id="clip_1",
            account=account,
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            scheduled_time=when,
            metrics=metrics,
            public_url="https://www.instagram.com/p/clip_1/",
        )
    )


def test_posted_library_filtered_by_account(tmp_path):
    from fanops.studio.views_posted import posted_library

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _published(led, "p_a", "a", metrics={})
    _published(led, "p_b", "b", metrics={})
    assert {r.post_id for r in posted_library(led, cfg, account="a")} == {"p_a"}
    assert {r.post_id for r in posted_library(led, cfg)} == {"p_a", "p_b"}  # None = all


def test_posted_row_carries_metric_breakdown(tmp_path):
    from fanops.studio.views_posted import posted_library

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _published(led, "p_a", "a", metrics={"saves": 5, "shares": 2, "reach": 1000})
    r = posted_library(led, cfg)[0]
    assert (r.saves, r.shares, r.reach) == (5, 2, 1000)


def test_posted_row_absent_metric_is_none(tmp_path):
    from fanops.studio.views_posted import posted_library

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _published(led, "p_a", "a", metrics={})
    r = posted_library(led, cfg)[0]
    assert r.saves is None and r.shares is None and r.reach is None


# ---- T4: Publish filter ----
def _manual(led, pid, account):
    led.add_post(
        Post(
            id=pid,
            parent_id="clip_1",
            account=account,
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.queued,
            scheduled_time="2020-01-01T00:00:00Z",
            public_url="https://www.instagram.com/p/clip_1/",
        )
    )


def test_publish_queue_filtered_by_account(tmp_path):
    from fanops.studio.views_run import publish_queue

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _lineage(led)
    _manual(led, "p_a", "a")
    _manual(led, "p_b", "b")
    led.save()
    assert {r["post_id"] for r in publish_queue(cfg, now=NOW, account="a")} == {"p_a"}


def test_publish_queue_none_account_unchanged(tmp_path):
    from fanops.studio.views_run import publish_queue

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _lineage(led)
    _manual(led, "p_a", "a")
    _manual(led, "p_b", "b")
    led.save()
    a = {r["post_id"] for r in publish_queue(cfg, now=NOW)}
    b = {r["post_id"] for r in publish_queue(cfg, now=NOW, account=None)}
    assert a == b == {"p_a", "p_b"}


# ---- the hooks that did best ----
def _variant(led, pid, account, hook, *, when="2026-06-01T00:00:00Z", **counts):
    cid, mid = f"clip_{pid}", f"mom_{pid}"
    if not led.sources.get("src_1"):
        led.add_source(Source(id="src_1", source_path="/v/show.mp4", language="en"))
    if not led.moments.get(mid):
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
        led.add_clip(Clip(id=cid, parent_id=mid, path="/c/clip.mp4", state=ClipState.queued))
    led.add_post(
        Post(
            id=pid,
            parent_id=cid,
            account=account,
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.analyzed,
            scheduled_time=when,
            **at_72h(**counts),
            public_url=f"https://www.instagram.com/p/{pid}/",
        )
    )


def test_lift_rows_filtered_by_account(tmp_path):
    from fanops.studio.views_posted import lift_rows

    cfg = Config(root=tmp_path)
    _seed_accounts(cfg)
    led = Ledger.load(cfg)
    _lineage(led)
    for account in ("a", "b"):
        for n in (1, 2):
            _variant(led, f"p_{account}{n}", account, f"H{account}{n}", views=n)
    assert [r.variant_hook for r in lift_rows(led, account="a")] == ["Ha2", "Ha1"]


def test_a_hook_comes_with_its_time_and_numbers(tmp_path):
    from fanops.studio.views_posted import lift_rows

    cfg = Config(root=tmp_path)
    _seed_accounts(cfg)
    led = Ledger.load(cfg)
    _lineage(led)
    _variant(led, "p_a", "a", "HA", when="2026-06-02T09:00:00Z", saves=7, shares=3, likes=5, views=5000)
    _variant(led, "p_a2", "a", "HB")
    r = lift_rows(led)[0]
    assert (r.at, r.saves, r.shares, r.likes, r.views) == ("2026-06-02T09:00:00Z", 7, 3, 5, 5000)


# ================= T6/T7: route wiring, param preservation, chips, a11y =================


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _seed_two_accounts_all_surfaces(cfg):
    # @a + @b each get their OWN clip (so Review's card-level filter cleanly drops the non-matching card) and
    # TWO awaiting posts (so approving one leaves the account in the chip universe), plus a queued (Schedule +
    # Publish), a published (Posted), and an analyzed variant (Results).
    # MOL-730: the queued posts keep their REAL-clock time (the Schedule/Publish lanes read `now`, so a fixed
    # past date would change what those surfaces show), but the clock is read ONCE here and RETURNED — a
    # caller that needs the calendar month those posts land in must not re-read it and risk straddling a
    # month boundary between the two reads.
    _seed_accounts(cfg)
    cfg.clips.mkdir(parents=True, exist_ok=True)
    base = cfg.clips / "c.mp4"
    base.write_bytes(b"\x00\x00\x00\x18ftypmp42CLIP")
    queued_at = _z(datetime.now(UTC) + timedelta(hours=3))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/show.mp4", language="en"))
        for acct in ("a", "b"):
            tag = acct.strip("@")
            led.add_moment(
                Moment(
                    id=f"mom_{tag}",
                    parent_id="src_1",
                    content_token="0-7",
                    start=0,
                    end=7,
                    reason="r",
                    state=MomentState.clipped,
                    hook=f"HOOK_{tag}",
                )
            )
            led.add_clip(Clip(id=f"clip_{tag}", parent_id=f"mom_{tag}", path=str(base), state=ClipState.queued))
            for n in ("", "2"):  # aw_a + aw_a2 (approve one, the other keeps @a in the universe)
                led.add_post(
                    Post(
                        id=f"aw_{tag}{n}",
                        parent_id=f"clip_{tag}",
                        account=acct,
                        account_id="1",
                        platform=Platform.instagram,
                        caption=f"await {tag}",
                        state=PostState.awaiting_approval,
                        scheduled_time=_z(NOW + timedelta(hours=3)),
                    )
                )
            led.add_post(
                Post(
                    id=f"q_{tag}",
                    parent_id=f"clip_{tag}",
                    account=acct,
                    account_id="1",
                    platform=Platform.instagram,
                    caption=f"queued {tag}",
                    state=PostState.queued,
                    scheduled_time=queued_at,
                )
            )
            led.add_post(
                Post(
                    id=f"pub_{tag}",
                    parent_id=f"clip_{tag}",
                    account=acct,
                    account_id="1",
                    platform=Platform.instagram,
                    caption=f"posted {tag}",
                    state=PostState.published,
                    scheduled_time="2026-06-01T00:00:00Z",
                    public_url=f"https://insta/{tag}",
                )
            )
            led.add_post(
                Post(
                    id=f"var_{tag}",
                    parent_id=f"clip_{tag}",
                    account=acct,
                    account_id="1",
                    platform=Platform.instagram,
                    caption=f"variant {tag}",
                    state=PostState.analyzed,
                    scheduled_time="2026-06-01T00:00:00Z",
                    **at_72h(saves=3),
                    public_url="https://www.instagram.com/p/1/",
                )
            )
    return queued_at


def _queued_month(cfg, queued_at):
    """MOL-730: the ?month= the queued posts fall in, resolved through the SAME operator zone the
    calendar buckets by — so the month is right under any FANOPS_OPERATOR_TZ, not just UTC."""
    from fanops.timeutil import _operator_zone, parse_iso

    local = parse_iso(queued_at).astimezone(_operator_zone(cfg) or UTC)
    return f"{local.year:04d}-{local.month:02d}"


@pytest.mark.parametrize(
    "path,present,absent",
    [
        ("/review?account=@a", b"await a", b"await b"),
        ("/schedule?account=@a", b"q_a", b"q_b"),
        ("/posted?account=@a", b"https://insta/a", b"https://insta/b"),
        ("/publish?account=@a", b"q_a", b"q_b"),
        ("/posted?account=@a", b"HOOK_a", b"HOOK_b"),  # U10: the Lift lens (variant hooks) is folded onto /posted
    ],
)
def test_surface_account_param_filters(tmp_path, path, present, absent):
    cfg = Config(root=tmp_path)
    _seed_two_accounts_all_surfaces(cfg)
    r = _client(cfg).get(path)
    assert r.status_code == 200 and present in r.data and absent not in r.data


def test_show_more_link_preserves_account_publish(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg)
    led = Ledger.load(cfg)
    _lineage(led)
    for i in range(30):
        led.add_post(
            Post(
                id=f"p{i}",
                parent_id="clip_1",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.queued,
                scheduled_time="2020-01-01T00:00:00Z",
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )
    led.save()
    html = _client(cfg).get("/publish?account=@a").data.decode()
    assert "Show more" in html and "account=" in html


def test_approve_keeps_account_scope(tmp_path):
    # U6: POST /posts/approve?account=@a re-renders the @a feed (active switcher chip + only @a).
    cfg = Config(root=tmp_path)
    _seed_two_accounts_all_surfaces(cfg)
    r = _client(cfg).post("/posts/approve?account=@a", data={"ids": ["aw_a"]})
    assert r.status_code == 200
    assert b"await b" not in r.data  # the swapped panel stays scoped to @a
    assert b"chip active" in r.data and b">a <" in r.data  # switcher marks @a active (not aria-current)


def test_schedule_move_keeps_account_scope(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_two_accounts_all_surfaces(cfg)
    new = _z(datetime.now(UTC) + timedelta(days=2))
    r = _client(cfg).post("/schedule/move/q_a?account=@a", data={"new_time": new})
    assert r.status_code == 200 and b"q_b" not in r.data  # re-rendered bucket stays @a-scoped


def test_posted_repost_keeps_account_scope(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_two_accounts_all_surfaces(cfg)
    r = _client(cfg).post("/posts/repost/pub_a?account=@a")
    assert r.status_code == 200 and b"https://insta/b" not in r.data  # re-rendered library stays @a-scoped


def test_account_filter_chips_rendered(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_two_accounts_all_surfaces(cfg)
    html = _client(cfg).get("/posted?account=all").data.decode()
    assert ">All<" in html or ">All " in html  # the All chip is always rendered
    assert "account=" in html and "account=" in html  # one chip per distinct account
    active = _client(cfg).get("/posted?account=@a").data.decode()
    assert 'aria-current="page"' in active and "active" in active  # active chip styled + a11y


def test_blank_account_param_is_all(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_two_accounts_all_surfaces(cfg)
    r = _client(cfg).get("/posted?account=")  # blank -> None (All), both accounts shown
    assert r.status_code == 200 and b"https://insta/a" in r.data and b"https://insta/b" in r.data


def test_schedule_all_view_renders_per_account_headers(tmp_path):
    # MOL-730: ask for the month the queued posts ACTUALLY fall in. The calendar is month-scoped and a bare
    # /schedule renders the CURRENT month, so in the last 3h of any month `now + 3h` slid into the next one,
    # every chip was dropped and this assertion failed on the wall clock instead of on the behavior under
    # test (it reddened five unrelated PRs on 2026-07-31). The assertion itself is unchanged.
    cfg = Config(root=tmp_path)
    queued_at = _seed_two_accounts_all_surfaces(cfg)
    html = _client(cfg).get(f"/schedule?month={_queued_month(cfg, queued_at)}").data.decode()
    assert ">a<" in html and ">b<" in html
    one = _client(cfg).get("/schedule?account=@a").data.decode()
    assert ">@b<" not in one and "q_b" not in one  # scoped, header suppressed
