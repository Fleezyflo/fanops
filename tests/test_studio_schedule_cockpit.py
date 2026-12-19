# tests/test_studio_schedule_cockpit.py — checkpoint 3: the Schedule tab is the APPROVED-posts bucket
# cockpit. It shows which Postiz integration each approved post will hit, and offers reschedule,
# publish-now, send-back-to-review, and a routine re-spread of the whole bucket.
import pytest
pytest.importorskip("flask")
import json
from datetime import datetime, timezone, timedelta
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Post, Platform, PostState, Clip, ClipState, Source, Moment, MomentState, Fmt
from fanops.studio import actions_schedule
from fanops.studio import views_schedule
from tag_line_fakes import qualify_all

_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _client(cfg):
    from fanops.studio.app import create_app
    app = create_app(cfg); app.config.update(TESTING=True); return app.test_client()

def _z(dt): from fanops.timeutil import iso_z; return iso_z(dt)

def _seed(cfg, *, pid="p1", state=PostState.queued, account_id="ig_integ_1", when=None):
    when = when or "2099-06-06T12:00:00Z"   # far future so the row is editable under the route's real wall-clock now
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [
        {"handle": "@a", "account_id": "shared", "platforms": ["instagram"], "status": "active",
         "integrations": {"instagram": "ig_integ_1"}}]}))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/s.mp4", language="en"))
        led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7,
                              reason="r", state=MomentState.clipped))
        led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c/clip_1.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
        led.add_post(Post(id=pid, parent_id="clip_1", account="a", account_id=account_id,
                          platform=Platform.instagram, caption="fire", state=state, scheduled_time=when, public_url="https://www.instagram.com/p/clip_1/"))


# ---- ScheduleRow carries the integration id ----
def test_schedule_row_exposes_integration_id(tmp_path):
    cfg = Config(root=tmp_path); _seed(cfg, account_id="ig_integ_1")
    rows = views_schedule.schedule_rows(Ledger.load(cfg), cfg, now=_NOW)
    r = [x for x in rows if x.post_id == "p1"][0]
    assert r.integration_id == "ig_integ_1"


# ---- routine re-spread ----
def test_reschedule_bucket_respreads_queued_skips_imminent(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, pid="far", state=PostState.queued, when=_z(_NOW + timedelta(hours=9)))
    with Ledger.transaction(cfg) as led:
        led.add_post(Post(id="imm", parent_id="clip_1", account="a", account_id="ig_integ_1",
                          platform=Platform.instagram, caption="x", state=PostState.queued,
                          scheduled_time=_z(_NOW + timedelta(seconds=30))))   # imminent
    r = actions_schedule.reschedule_bucket(cfg, now=_NOW)
    assert r.ok and r.detail["rescheduled"] == 1                              # only the far one
    led = Ledger.load(cfg)
    assert led.posts["far"].scheduled_time != _z(_NOW + timedelta(hours=9))   # moved
    assert led.posts["imm"].scheduled_time == _z(_NOW + timedelta(seconds=30))  # untouched

def test_reschedule_bucket_ignores_awaiting_and_published(tmp_path):
    cfg = Config(root=tmp_path); _seed(cfg, pid="await", state=PostState.awaiting_approval)
    r = actions_schedule.reschedule_bucket(cfg, now=_NOW)
    assert r.ok and r.detail["rescheduled"] == 0


# ---- routes ----
def test_get_schedule_shows_publish_sendback_respread(tmp_path):
    cfg = Config(root=tmp_path); _seed(cfg, pid="p1", account_id="ig_integ_1")
    html = _client(cfg).get("/schedule").data
    assert b"schedule-guard" in html
    assert b"ig_integ_1" not in html       # schedule HTML does not render the integration id
    assert b"Publish" in html              # ship from the bucket
    assert b"Review" in html                # un-approve
    assert b"Re-spread" in html           # routine respread

def test_schedule_row_renders_lazy_clip_preview(tmp_path):
    # U7: per-account bucket cockpit previews each clip with lazy thumbnails (replaces the flat scan-list).
    cfg = Config(root=tmp_path); _seed(cfg, pid="p1", account_id="ig_integ_1")
    html = _client(cfg).get("/schedule", query_string={"account": "a"}).data.decode()
    assert "/clip-thumb/clip_1" in html          # the poster frame for the row's clip
    assert 'loading="lazy"' in html              # the collapsed thumbnail never fetches off-screen


def test_schedule_respread_route_moves_posts(tmp_path):
    cfg = Config(root=tmp_path); _seed(cfg, pid="p1", when=_z(_NOW + timedelta(hours=9)))
    before = Ledger.load(cfg).posts["p1"].scheduled_time
    r = _client(cfg).post("/schedule/respread")
    assert r.status_code == 200
    after = Ledger.load(cfg).posts["p1"].scheduled_time
    assert after and after != before

def test_schedule_unapprove_route_sends_back_to_review(tmp_path):
    cfg = Config(root=tmp_path); _seed(cfg, pid="p1", state=PostState.queued)
    r = _client(cfg).post("/schedule/unapprove/p1")
    assert r.status_code == 200 and Ledger.load(cfg).posts["p1"].state is PostState.awaiting_approval

def test_schedule_move_route_reschedules_and_rerenders_panel(tmp_path):
    # Move re-renders the whole panel (calendar + bucket) so the operator sees the fresh time.
    cfg = Config(root=tmp_path); _seed(cfg, pid="p1")
    r = _client(cfg).post("/schedule/move/p1", data={"new_time": "2099-09-09T09:00:00Z"},
                          query_string={"account": "a", "month": "2099-09"})
    assert r.status_code == 200
    assert Ledger.load(cfg).posts["p1"].scheduled_time == "2099-09-09T09:00:00Z"
    assert b"09:00" in r.data


def test_due_publish_plan_ignores_planned_account(tmp_path):
    cfg = Config(root=tmp_path)
    past = _z(_NOW - timedelta(hours=1))
    _seed(cfg, pid="p1", when=past)
    raw = json.loads(cfg.accounts_path.read_text())
    raw["accounts"][0]["status"] = "planned"
    cfg.accounts_path.write_text(json.dumps(raw))
    plan = views_schedule.due_publish_plan(cfg, now=_NOW)
    assert plan.due == 0 and plan.postiz_due == 0


def test_due_publish_plan_estimates_postiz_rate(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "postiz")
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [
        {"handle": "@a", "account_id": "ig1", "platforms": ["instagram"], "status": "active",
         "integrations": {"instagram": "ig1"}, "provider": "postiz"}]}))
    past = _z(_NOW - timedelta(hours=1))
    _seed(cfg, pid="p0", when=past)
    with Ledger.transaction(cfg) as led:
        for i in range(1, 8):
            led.add_post(Post(id=f"p{i}", parent_id="clip_1", account="a", account_id="ig_integ_1",
                              platform=Platform.instagram, caption="fire", state=PostState.queued,
                              scheduled_time=past, public_url="https://www.instagram.com/p/clip_1/"))
    qualify_all(cfg, now=_NOW)                     # U3: a post held for tags is not due work; these send
    plan = views_schedule.due_publish_plan(cfg, now=_NOW)
    assert plan.due == 8 and plan.postiz_due == 8
    assert plan.rate_per_min == cfg.postiz_publish_per_min
    assert plan.est_minutes == 2  # 8 posts @ 4/min


def test_publish_due_bucket_live_requires_confirm(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "postiz")
    monkeypatch.setenv("POSTIZ_API_KEY", "sk_test")
    cfg = Config(root=tmp_path)
    past = _z(_NOW - timedelta(hours=1))
    _seed(cfg, pid="p1", when=past)
    qualify_all(cfg)                               # U3: due work is a post that sends (real clock: no now)
    res = actions_schedule.publish_due_bucket(cfg, confirmed=False)
    assert not res.ok and "tick" in (res.error or "").lower()


class _Probe:
    def __init__(self, code, body=None, text=""):
        self.status_code = code
        self._b = body if body is not None else {}
        self.text = text

    def json(self):
        return self._b


def test_publish_due_bucket_blocks_when_postiz_unhealthy(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("FANOPS_LIVE", "1")
    monkeypatch.setenv("FANOPS_POSTER", "postiz")
    monkeypatch.setenv("POSTIZ_API_KEY", "pk")
    monkeypatch.setenv("POSTIZ_URL", "https://postiz.example.com")
    cfg = Config(root=tmp_path)
    past = _z(_NOW - timedelta(hours=1))
    _seed(cfg, pid="p1", when=past)
    qualify_all(cfg, now=_NOW)                     # U3: due work is a post that sends
    mocker.patch("fanops.post.postiz.requests.get", return_value=_Probe(502, {}, text="Bad Gateway"))
    res = actions_schedule.publish_due_bucket(cfg, confirmed=True, now=_NOW)
    assert res.ok is False and "POSTIZ_OPS" in (res.error or "")
    assert Ledger.load(cfg).posts["p1"].state is PostState.queued


def test_schedule_due_lane_badges_due(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, pid="p1", when=_z(_NOW - timedelta(hours=1)))
    html = _client(cfg).get("/schedule", query_string={"account": "a"}).data.decode()
    row = html.split('class="schedule-bucket-row lane-due"', 1)[1].split("</li>", 1)[0]
    assert "state-badge state-due" in row
    assert "state-queued" not in row


def test_schedule_shows_approve_not_ship_and_publish_due(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path)
    past = _z(_NOW - timedelta(hours=1))
    _seed(cfg, pid="p1", when=past)
    qualify_all(cfg)                               # U3: "Publish due" counts posts that send (real clock)
    html = _client(cfg).get("/schedule").data.decode()
    assert "schedule-guard" in html
    monkeypatch.setenv("FANOPS_LIVE", "1"); monkeypatch.setenv("FANOPS_POSTER", "postiz"); monkeypatch.setenv("POSTIZ_API_KEY", "k")
    html_live = _client(cfg).get("/schedule").data.decode()
    assert "Publish due" in html_live
