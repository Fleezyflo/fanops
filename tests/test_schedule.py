"""The one scheduler: which posts get a slot, which keep their time, and what every slot keeps to."""

import json
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.crosspost import crosspost_clips
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.schedule import slots_for
from fanops.studio.app import create_app
from fanops.timeutil import iso_z, parse_iso

NOW = datetime(2026, 12, 24, 18, tzinfo=UTC)  # 13:00 on the operator's clock
NEW_YORK = {"FANOPS_OPERATOR_TZ": "America/New_York"}
WAITING, QUEUED = PostState.awaiting_approval, PostState.queued


def _cfg(root, **posts):
    """An account with these posts, {id: (state, time, what else)}."""
    cfg = Config(root, env=NEW_YORK)
    account = {"handle": "a", "account_id": "1", "platforms": ["tiktok"], "status": "active"}
    cfg.accounts_path.parent.mkdir(parents=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [account]}))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/s.mp4", state="moments_decided"))
        led.add_moment(Moment(id="m", parent_id="s", start=0, end=9, reason="r", state=MomentState.clipped))
        clip = Clip(id="c", parent_id="m", path="/c.mp4", state=ClipState.captioned, cut_seconds=9.0)
        clip.meta_captions = {"a/tiktok": {"caption": "One line."}}
        led.add_clip(clip)
        for pid, (state, at, *more) in posts.items():
            post = {"id": pid, "parent_id": "c", "account": "a", "account_id": "1", "platform": Platform.tiktok}
            led.add_post(Post(**post, caption="x", state=state, scheduled_time=at, **(more[0] if more else {})))
    return cfg


def _times(cfg):
    return {pid: p.scheduled_time for pid, p in Ledger.load(cfg).posts.items()}


def _press(cfg, address, **form):
    answer = create_app(cfg).test_client().post(address, data=form)
    assert answer.status_code == 200, answer.data
    return answer.data.decode()


def _lines(cfg, outcome):
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    return [r for r in rows if r["stage"] == "schedule" and r["outcome"] == outcome]


def test_an_approval_moves_no_other_post(tmp_path):
    """Not even by a second, and not when two of them stand closer than two of its own slots would."""
    queued = {"q1": "2099-06-06T12:00:00Z", "q2": "2099-06-06T12:07:31Z", "q3": "2099-06-09T23:59:00+00:00"}
    cfg = _cfg(tmp_path, new=(WAITING, None), **{pid: (QUEUED, at) for pid, at in queued.items()})
    _press(cfg, "/posts/approve", ids="new")
    times = _times(cfg)
    slot = times.pop("new")
    assert times == queued and parse_iso(slot) > datetime.now(UTC)
    assert Ledger.load(cfg).posts["new"].state is QUEUED
    (line,) = _lines(cfg, "slot")
    assert (line["unit_id"], line["account"], line["time"], line["by"]) == ("new", "a", slot, "approve")


def test_a_time_set_by_hand_survives_an_approval(tmp_path):
    """Its own, when it was set before the approval, and every later one of the account."""
    cfg = _cfg(tmp_path, mine=(WAITING, None), other=(WAITING, None))
    assert "Moved to 2099-07-01 09:30 EDT." in _press(cfg, "/schedule/move/mine", new_time="2099-07-01T09:30")
    at = _times(cfg)["mine"]
    assert parse_iso(at) == datetime(2099, 7, 1, 13, 30, tzinfo=UTC)  # typed on the operator's clock
    (line,) = _lines(cfg, "moved")
    assert (line["unit_id"], line["account"], line["time"]) == ("mine", "a", at)
    _press(cfg, "/posts/approve", ids="mine")
    _press(cfg, "/posts/approve", ids="other")
    assert _times(cfg)["mine"] == at and Ledger.load(cfg).posts["mine"].state is QUEUED
    assert [r["unit_id"] for r in _lines(cfg, "slot")] == ["other"]


def test_a_time_that_has_passed_before_the_approval_becomes_a_slot(tmp_path):
    cfg = _cfg(tmp_path, late=(WAITING, "2026-01-01T00:00:00Z"))
    _press(cfg, "/posts/approve", ids="late")
    assert parse_iso(_times(cfg)["late"]) > datetime.now(UTC)


def test_slots_keep_clear_of_a_time_set_by_hand_in_the_same_approval(tmp_path):
    cfg = _cfg(tmp_path, mine=(WAITING, None), other=(WAITING, None))
    now = datetime.now(UTC)
    first = slots_for(cfg, [Ledger.load(cfg).posts["other"]], now=now, led=Ledger.load(cfg))["other"]
    with Ledger.transaction(cfg) as led:
        led.posts["mine"].scheduled_time = first  # just where the other one would go
    _press(cfg, "/posts/approve", ids=["mine", "other"])
    times = _times(cfg)
    assert times["mine"] == first
    assert abs(parse_iso(times["other"]) - parse_iso(first)) >= timedelta(hours=2)


def test_a_minted_post_has_no_time(tmp_path):
    """Nor does it mention the artist: that was decided by the invented time."""
    cfg = _cfg(tmp_path)
    led = crosspost_clips(Ledger.load(cfg), cfg, Accounts.load(cfg))
    (post,) = led.posts.values()
    assert post.state is WAITING and post.scheduled_time is None and post.caption == "One line."


def test_a_post_sent_back_to_review_gives_up_its_slot(tmp_path):
    """So a time on an unapproved post is always one that was set by hand."""
    cfg = _cfg(tmp_path, p=(QUEUED, "2099-06-06T12:00:00Z"))
    _press(cfg, "/schedule/unapprove/p")
    post = Ledger.load(cfg).posts["p"]
    assert post.state is WAITING and post.scheduled_time is None


def test_gap_and_daily_limit_hold_for_a_partial_batch(tmp_path):
    """Around everything the account did or will do besides the batch: what it sent today, what is due and goes out with
    the next tick, and what is queued."""
    sent = {"submission_id": "s", "public_url": "https://www.tiktok.com/@a/video/1"}
    sent |= {"submission_started_at": iso_z(NOW - timedelta(hours=1))}
    cfg = _cfg(
        tmp_path,
        sent=(PostState.published, iso_z(NOW - timedelta(hours=1)), sent),
        due=(QUEUED, iso_z(NOW - timedelta(minutes=4))),
        tomorrow=(QUEUED, iso_z(NOW + timedelta(hours=20))),
        in_two_days=(QUEUED, iso_z(NOW + timedelta(hours=44))),
        **{f"new{i}": (WAITING, None) for i in range(5)},
    )
    led = Ledger.load(cfg)
    slots = slots_for(cfg, [p for pid, p in led.posts.items() if pid.startswith("new")], now=NOW, led=led)
    local = [parse_iso(at).astimezone(ZoneInfo("America/New_York")) for at in slots.values()]
    assert len(set(slots.values())) == 5 and min(local) > NOW
    assert min(local).date().isoformat() == "2026-12-25"  # today has its two
    taken = [NOW + timedelta(hours=h) for h in (-1, 20, 44)]
    everything = sorted([*taken, NOW - timedelta(minutes=4), *local])
    assert all(b - a >= timedelta(hours=2) for a, b in pairwise(everything[1:]))
    days = [at.astimezone(ZoneInfo("America/New_York")).date() for at in everything]
    assert max(days.count(day) for day in days) == 2


def test_a_slot_that_passed_without_its_post_takes_no_place(tmp_path):
    """A held post stays queued with its old time. Two of them used up the day of the account's other posts."""
    held = {f"held{h}": (QUEUED, iso_z(NOW - timedelta(hours=h))) for h in (3, 6)}
    cfg = _cfg(tmp_path, new=(WAITING, None), **held)
    led = Ledger.load(cfg)
    (slot,) = slots_for(cfg, [led.posts["new"]], now=NOW, led=led).values()
    assert parse_iso(slot).astimezone(ZoneInfo("America/New_York")).date().isoformat() == "2026-12-24"


def test_a_new_spread_says_so_for_each_post(tmp_path):
    cfg = _cfg(tmp_path, p=(QUEUED, "2026-01-01T00:00:00Z"), q=(QUEUED, "2099-06-06T12:00:00Z"), r=(WAITING, None))
    assert "Rescheduled 2 posts." in _press(cfg, "/schedule/respread")
    times = _times(cfg)
    assert {r["unit_id"]: (r["time"], r["by"]) for r in _lines(cfg, "slot")} == {
        "p": (times["p"], "respread"),
        "q": (times["q"], "respread"),
    }
