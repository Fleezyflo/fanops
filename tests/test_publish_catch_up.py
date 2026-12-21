"""publish_due re-slots rows past the doctor's grace window instead of sending them.

The window is backlog_grace_s (two daemon ticks). The slotting owner is
suggest_times_for_batch — the same function Approve's re-spread and Schedule's
Reschedule call. A just-due post still publishes. Dryrun is not a send.
"""
from datetime import datetime, timedelta, timezone

from fanops.config import Config
from fanops.doctor import backlog_grace_s
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState
from fanops.post.run import publish_due as _publish_due
from fanops.timeutil import iso_z, parse_iso
from tag_line_fakes import qualify_all

NOW = datetime(2026, 6, 2, 18, 0, tzinfo=timezone.utc)
NOW_Z = iso_z(NOW)
_LIVE_URL = "https://www.instagram.com/reel/AAA/"


def _live(monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY", "2")


def _tick(monkeypatch, seconds=600):
    monkeypatch.setattr("fanops.daemon.installed_interval", lambda cfg: seconds)


def _seed(cfg, pid, when, *, account="a", cid=None):
    cid = cid or f"c_{pid}"
    f = cfg.clips / f"{cid}.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_moment(Moment(id="mom_1", parent_id="src_1", start=0.0, end=7.0, reason="worth posting",
                              state=MomentState.clipped))
        led.add_clip(Clip(id=cid, parent_id="mom_1", path=str(f), state=ClipState.queued))
        led.add_post(Post(id=pid, parent_id=cid, account=account, account_id="98432",
                          platform=Platform.instagram, caption="ship it", post_type="post",
                          scheduled_time=when, state=PostState.queued,
                          media_urls=["https://h/v.mp4"], public_url="dryrun://x"))


def publish_due(cfg, **kw):
    """The real publish_due over posts that each carry a complete tag line (U3): a held post keeps its slot,
    so the re-slot is only observable on posts that would ship (tests/test_tag_line.py owns the hold)."""
    qualify_all(cfg, now=kw.get("now"))              # measured on the clock this call reads
    return _publish_due(cfg, **kw)


class _Ok:
    def publish(self, led, post_id):
        led.posts[post_id] = led.posts[post_id].model_copy(update={
            "state": PostState.submitted, "submission_id": "s", "public_url": _LIVE_URL})
        return led


def _stub_poster(monkeypatch):
    import fanops.post.run as run
    monkeypatch.setattr(run, "_ensure_media", lambda *a, **k: None)
    monkeypatch.setattr(run, "get_poster", lambda cfg, backend=None: _Ok())


def test_backlog_grace_is_two_ticks():
    assert backlog_grace_s(600) == 1200
    assert backlog_grace_s(100) == 200


def test_within_grace_publishes_and_past_grace_is_respread(tmp_path, monkeypatch):
    _live(monkeypatch)
    _tick(monkeypatch, 100)                                 # grace = 200s
    _stub_poster(monkeypatch)
    cfg = Config(root=tmp_path)
    _seed(cfg, "edge", iso_z(NOW - timedelta(seconds=200)))  # age == grace: still sent
    _seed(cfg, "over", iso_z(NOW - timedelta(seconds=201)))  # one second past the window
    _seed(cfg, "later", iso_z(NOW + timedelta(days=3)))      # not due
    import fanops.studio.views_common as vc
    seen = []
    real = vc.suggest_times_for_batch

    def _spy(cfg, posts, *, now, led):
        seen.append([p.id for p in posts])
        return real(cfg, posts, now=now, led=led)

    monkeypatch.setattr(vc, "suggest_times_for_batch", _spy)
    summary = publish_due(cfg, now=NOW_Z)
    led = Ledger.load(cfg)
    assert summary["published"] == 1 and summary["respread"] == 1 and summary["due"] == 1
    assert led.posts["edge"].state is PostState.published
    assert led.posts["over"].state is PostState.queued
    assert parse_iso(led.posts["over"].scheduled_time) > NOW
    assert led.posts["later"].scheduled_time == iso_z(NOW + timedelta(days=3))
    assert seen == [["over"]]


def test_past_grace_batch_obeys_the_daily_cap_and_does_not_send(tmp_path, monkeypatch):
    _live(monkeypatch)
    _tick(monkeypatch, 600)
    import fanops.post.run as run

    def _no_send(*_a, **_k):
        raise AssertionError("past-grace rows must not be sent")

    monkeypatch.setattr(run, "get_poster", _no_send)
    cfg = Config(root=tmp_path)
    old = iso_z(NOW - timedelta(days=4))
    for i in range(5):
        _seed(cfg, f"p{i}", old)
    summary = publish_due(cfg, now=NOW_Z)
    led = Ledger.load(cfg)
    assert summary["published"] == 0 and summary["due"] == 0 and summary["respread"] == 5
    times = [parse_iso(led.posts[f"p{i}"].scheduled_time) for i in range(5)]
    assert all(t > NOW for t in times)
    assert all(led.posts[f"p{i}"].state is PostState.queued for i in range(5))
    by_day: dict = {}
    for t in times:
        by_day[t.date()] = by_day.get(t.date(), 0) + 1
    assert max(by_day.values()) <= 2


def test_dryrun_past_grace_still_previews(tmp_path, monkeypatch):
    monkeypatch.delenv("FANOPS_LIVE", raising=False)
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    _tick(monkeypatch, 600)
    cfg = Config(root=tmp_path)
    old = iso_z(NOW - timedelta(days=4))
    _seed(cfg, "dry", old)
    summary = publish_due(cfg, now=NOW_Z)
    post = Ledger.load(cfg).posts["dry"]
    assert summary["respread"] == 0 and summary["not_distributed"] >= 1 and summary["published"] == 0
    assert post.state is PostState.queued
    assert post.scheduled_time == old
    assert (cfg.scheduled / "dry.json").exists()


def _cadence(monkeypatch):
    monkeypatch.setenv("FANOPS_REALISTIC_CADENCE", "1")   # the live band: 120-minute floor plus up to 60 of jitter


def _assert_cadence(times, *, gap_min=120, cap=2):
    times = sorted(times)
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(times, times[1:])]
    assert all(g >= gap_min for g in gaps), [iso_z(t) for t in times]
    by_day: dict = {}
    for t in times:
        by_day[t.date()] = by_day.get(t.date(), 0) + 1
    assert max(by_day.values()) <= cap, [iso_z(t) for t in times]


def test_one_row_per_tick_still_keeps_the_gap_and_the_daily_cap(tmp_path, monkeypatch):
    """21 Dec 2026: each tick re-slotted the one to three rows that had just gone past grace, and each
    call walked from `now` blind to the slots earlier ticks had laid. Every tick's rows landed on the
    same open hour: 14 sends per TikTok account in a day against a cap of 2."""
    _live(monkeypatch)
    _cadence(monkeypatch)
    _tick(monkeypatch, 600)
    import fanops.post.run as run

    def _no_send(*_a, **_k):
        raise AssertionError("past-grace rows must not be sent")

    monkeypatch.setattr(run, "get_poster", _no_send)
    cfg = Config(root=tmp_path)
    old = iso_z(NOW - timedelta(days=4))
    for i in range(6):
        _seed(cfg, f"p{i}", old)                     # one row goes past grace per tick
        assert publish_due(cfg, now=NOW_Z)["respread"] == 1
    led = Ledger.load(cfg)
    times = [parse_iso(led.posts[f"p{i}"].scheduled_time) for i in range(6)]
    assert all(t > NOW for t in times)
    _assert_cadence(times)


def _sent(cfg, pid, at, *, account="a"):
    _seed(cfg, pid, iso_z(at), account=account)
    with Ledger.transaction(cfg) as led:
        led.posts[pid] = led.posts[pid].model_copy(update={
            "state": PostState.published, "submission_id": f"s_{pid}", "public_url": _LIVE_URL,
            "submission_started_at": iso_z(at), "published_at": iso_z(at)})


def test_respread_counts_the_sends_the_account_already_made_today(tmp_path, monkeypatch):
    _live(monkeypatch)
    _cadence(monkeypatch)
    _tick(monkeypatch, 600)
    _stub_poster(monkeypatch)
    cfg = Config(root=tmp_path)
    _sent(cfg, "s1", NOW - timedelta(hours=5))
    _sent(cfg, "s2", NOW - timedelta(minutes=30))          # "a" has used today's two
    old = iso_z(NOW - timedelta(days=4))
    _seed(cfg, "a_late", old)
    _seed(cfg, "b_late", old, account="b")                  # "b" sent nothing today
    assert publish_due(cfg, now=NOW_Z)["respread"] == 2
    led = Ledger.load(cfg)
    a_slot = parse_iso(led.posts["a_late"].scheduled_time)
    b_slot = parse_iso(led.posts["b_late"].scheduled_time)
    assert a_slot.date() > NOW.date()
    assert b_slot.date() == NOW.date()


def test_respread_lands_clear_of_the_send_this_tick_made(tmp_path, monkeypatch):
    """The re-slot runs after the tick's sends, so it sees their claims. The claim is stamped from the
    wall clock, so this test runs on it too."""
    _live(monkeypatch)
    _cadence(monkeypatch)
    _tick(monkeypatch, 600)
    _stub_poster(monkeypatch)
    cfg = Config(root=tmp_path)
    now = datetime.now(timezone.utc)
    _seed(cfg, "due", iso_z(now - timedelta(minutes=1)))
    _seed(cfg, "late", iso_z(now - timedelta(days=4)))
    summary = publish_due(cfg, now=iso_z(now))
    assert summary["published"] == 1 and summary["respread"] == 1
    led = Ledger.load(cfg)
    claimed = parse_iso(led.posts["due"].submission_started_at)
    assert parse_iso(led.posts["late"].scheduled_time) >= claimed + timedelta(minutes=120)
