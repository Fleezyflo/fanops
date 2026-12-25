"""A refused login stops the posts behind it and nothing else. Zernio's key stands before every channel it publishes, a
connected account before its own channel only. The posts wait at their time with the provider's answer on them, and every
surface names the login until it is accepted again."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeHost
from tag_line_fakes import qualify
from youtube_fakes import DEAD_GRANT, TOKEN, google, grant, items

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
    SourceState,
)
from fanops.pipeline_run import set_paused
from fanops.post.metrics.youtube_read import YouTubeMetricsClient
from fanops.post.publish_errors import refused_logins
from fanops.post.run import publish_due
from fanops.reconcile import reconcile_due
from fanops.timeutil import iso_z, parse_iso
from tests.conftest import run_cli

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
CHANNEL = "UCaaaaaaaaaaaaaaaaaaaaaa"
WAITING = PostState.queued, ErrorKind.auth
KEY = 401, {"error": {"code": "invalid_credentials", "message": "BODY TEXT"}}
BILL = 402, {"error": {"code": "payment_required", "message": "BODY TEXT"}}
ACCOUNT = 401, {"error": {"code": "reconnect_required", "message": "BODY TEXT"}}


def _live(tmp_path, zernio, *channels):
    """Publishing is on, and each of `channels` ("account/platform") is connected: YouTube itself, the others at Zernio."""
    env = zernio.env | {"YOUTUBE_CLIENT_ID": "client-id", "YOUTUBE_CLIENT_SECRET": "client-secret"}
    cfg = Config(tmp_path, env=env, host=FakeHost())
    rows = []
    for account, platform in (c.split("/") for c in channels):
        rows.append(
            {
                "handle": account,
                "account_id": "",
                "platforms": [platform],
                "status": "active",
                "integrations": {platform: CHANNEL if platform == "youtube" else f"int_{account}"},
                "backends": {platform: "youtube" if platform == "youtube" else "zernio"},
            }
        )
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": rows}))
    return cfg


def _post(cfg, pid, channel, *, now=NOW, due=timedelta(minutes=1), **more):
    """One approved post with its clip file and three tags, `due` ago on the clock `now`. Nothing is left to make: a pass
    asks no question and runs no program."""
    account, platform = channel.split("/")
    file = cfg.clips / f"{pid}.mp4"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"clip of " + pid.encode())
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id=f"src_{pid}", source_path="/s.mp4", language="en", state=SourceState.moments_decided))
        led.add_moment(
            Moment(
                id=f"mom_{pid}", parent_id=f"src_{pid}", start=0, end=7, reason="r", state=MomentState.clipped, hook="h"
            )
        )
        captions = {channel: {"caption": "He said it first."}}
        led.add_clip(
            Clip(
                id=f"clip_{pid}", parent_id=f"mom_{pid}", path=str(file), state=ClipState.queued, meta_captions=captions
            )
        )
        row = {
            "account_id": CHANNEL if platform == "youtube" else f"int_{account}",
            "platform": Platform(platform),
            "caption": "He said it first.",
            "state": PostState.queued,
            "created_at": iso_z(now - timedelta(days=1)),
            "scheduled_time": iso_z(now - due),
        }
        led.add_post(Post(id=pid, parent_id=f"clip_{pid}", account=account, **(row | more)))
        qualify(cfg, led, led.posts[pid], now=now)


def _posts(cfg):
    return Ledger.load(cfg).posts


def _stands(post):
    return post.state, post.error_kind


def _lines(cfg, *outcomes):
    """The run.log lines with one of these outcomes."""
    return [line for line in map(json.loads, cfg.log_path.read_text().splitlines()) if line["outcome"] in outcomes]


# ---- sending ----


def test_a_dead_youtube_grant_does_not_stop_tiktok(tmp_path, monkeypatch, zernio):
    cfg = _live(tmp_path, zernio, "yt/youtube", "tk/tiktok")
    grant(monkeypatch, CHANNEL)
    asked = google(monkeypatch, DEAD_GRANT)
    _post(cfg, "a_video", "yt/youtube")  # the ledger lists by id, so this one is tried first
    _post(cfg, "b_video", "yt/youtube")
    _post(cfg, "c_tiktok", "tk/tiktok")
    result = publish_due(cfg, now=iso_z(NOW))
    posts = _posts(cfg)
    assert posts["c_tiktok"].submission_id == "z1" and len(zernio.created) == 1
    assert _stands(posts["a_video"]) == _stands(posts["b_video"]) == WAITING
    assert "`fanops youtube connect yt`" in posts["b_video"].error_reason
    assert len(asked.sent) == 1  # the second video is not tried behind the refusal
    assert list(result["auth_refused"]) == ["yt/youtube"]


@pytest.mark.parametrize("answer, repair", [(KEY, "ZERNIO_API_KEY"), (BILL, "settle the payment in Zernio")])
def test_a_refused_zernio_key_leaves_no_post_submitting(tmp_path, monkeypatch, zernio, answer, repair):
    cfg = _live(tmp_path, zernio, "ig/instagram", "tk/tiktok", "yt/youtube")
    grant(monkeypatch, CHANNEL)
    google(monkeypatch, TOKEN, ({"status": "200", "location": "https://upload.test/s"}, ""), _video("vid1"))
    zernio.answers["POST /media/uploads"] = answer
    _post(cfg, "a_reel", "ig/instagram")
    _post(cfg, "b_tiktok", "tk/tiktok")
    _post(cfg, "c_short", "yt/youtube")
    result = publish_due(cfg, now=iso_z(NOW))
    posts = _posts(cfg)
    assert _stands(posts["a_reel"]) == _stands(posts["b_tiktok"]) == WAITING
    assert repair in posts["b_tiktok"].error_reason and "BODY TEXT" not in posts["b_tiktok"].error_reason
    assert posts["a_reel"].submission_started_at is None  # nothing went out, so no slot of the account is used up
    assert posts["c_short"].submission_id == "vid1"
    assert zernio.asked == ["POST /media/uploads"]
    assert list(result["auth_refused"]) == ["zernio"]
    (line,) = _lines(cfg, "auth_refused")
    assert (line["level"], line["stage"], line["unit_id"], line["waiting"]) == ("error", "publish", "zernio", "2")


def test_an_account_to_reconnect_stops_only_its_own_posts(tmp_path, zernio):
    cfg = _live(tmp_path, zernio, "one/tiktok", "two/tiktok")

    def refuses_the_first():
        del zernio.answers["POST /posts"]
        return ACCOUNT

    zernio.answers["POST /posts"] = refuses_the_first
    _post(cfg, "a", "one/tiktok")
    _post(cfg, "b", "one/tiktok")
    _post(cfg, "c", "two/tiktok")
    result = publish_due(cfg, now=iso_z(NOW))
    posts = _posts(cfg)
    assert _stands(posts["a"]) == _stands(posts["b"]) == WAITING
    assert "reconnect one/tiktok in Zernio" in posts["a"].error_reason
    assert [sent["platforms"][0]["accountId"] for sent in zernio.created] == ["int_two"]
    assert list(result["auth_refused"]) == ["one/tiktok"]


def test_a_refusal_after_an_answer_that_may_mean_sent_parks_the_post(tmp_path, zernio):
    """The first answer was a 429, so the create may have landed. Back in the queue it could go out twice."""
    cfg = _live(tmp_path, zernio, "tk/tiktok")

    def then_refuses():
        zernio.answers["POST /posts"] = KEY
        return 429, {}

    zernio.answers["POST /posts"] = then_refuses
    _post(cfg, "p", "tk/tiktok")
    publish_due(cfg, now=iso_z(NOW))
    post = _posts(cfg)["p"]
    assert (post.state, zernio.asked.count("POST /posts")) == (PostState.needs_reconcile, 2)
    assert post.error_reason.startswith("zernio refused_after_send:")


def test_the_first_send_after_a_reconnect_frees_the_posts_that_waited(tmp_path, zernio):
    cfg = _live(tmp_path, zernio, "tk/tiktok")
    for minute, pid in enumerate("abc", start=1):
        _post(cfg, pid, "tk/tiktok", due=timedelta(minutes=minute))
    planned = {p.id: p.scheduled_time for p in _posts(cfg).values()}
    zernio.answers["POST /media/uploads"] = KEY
    publish_due(cfg, now=iso_z(NOW))
    night = NOW + timedelta(hours=9)
    publish_due(cfg, now=iso_z(night))  # long past the time after which an overdue post gets a new slot
    waiting = _posts(cfg)
    assert {p.id: p.scheduled_time for p in waiting.values()} == planned
    assert [_stands(p) for p in waiting.values()] == [WAITING] * 3
    assert zernio.asked == ["POST /media/uploads"] * 2  # one post asks in each pass

    zernio.answers.clear()
    result = publish_due(cfg, now=iso_z(night))
    sent, *others = _posts(cfg).values()
    assert sent.submission_id == "z1" and len(zernio.created) == 1  # the rest does not go out in one burst
    for post in others:
        assert post.state is PostState.queued and parse_iso(post.scheduled_time) > night
        assert (post.error_kind, post.error_reason) == (None, None)
    assert result["auth_refused"] == {}


# ---- reading back ----


def test_a_refused_key_does_not_stop_the_reads_of_youtube(tmp_path, monkeypatch, zernio):
    cfg = _live(tmp_path, zernio, "tk/tiktok", "yt/youtube")
    grant(monkeypatch, CHANNEL)
    google(monkeypatch, TOKEN, items({"status": {"uploadStatus": "processed", "privacyStatus": "public"}}))
    zernio.answers["GET /posts/z7"] = zernio.answers["GET /posts/z8"] = KEY
    parked = {"state": PostState.needs_reconcile, "submission_started_at": iso_z(datetime.now(UTC))}
    _post(cfg, "a", "tk/tiktok", submission_id="z7", **parked)
    _post(cfg, "b", "tk/tiktok", submission_id="z8", **parked)
    _post(cfg, "c", "yt/youtube", submission_id="vid1", **parked)
    result = reconcile_due(cfg)
    posts = _posts(cfg)
    assert posts["c"].state is PostState.published
    assert posts["a"].state is posts["b"].state is PostState.needs_reconcile
    assert zernio.asked.count("GET /posts/z7") + zernio.asked.count("GET /posts/z8") == 1
    assert list(result["auth_refused"]) == ["zernio"]
    (line,) = _lines(cfg, "auth_refused", "poll-error")
    assert (line["level"], line["stage"], line["unit_id"], line["waiting"]) == ("error", "reconcile", "zernio", "2")


def test_a_dead_youtube_grant_does_not_stop_the_reads_of_zernio(tmp_path, monkeypatch, zernio):
    cfg = _live(tmp_path, zernio, "yt/youtube", "ig/instagram")
    grant(monkeypatch, CHANNEL)
    google(monkeypatch, DEAD_GRANT)
    zernio.answers["GET /posts/z7"] = 200, {"id": "z7", "status": "failed", "error": "vendor says no"}
    parked = {"state": PostState.needs_reconcile, "submission_started_at": iso_z(datetime.now(UTC))}
    _post(cfg, "a", "yt/youtube", submission_id="vid1", **parked)
    _post(cfg, "b", "ig/instagram", submission_id="z7", **parked)
    result = reconcile_due(cfg)
    posts = _posts(cfg)
    assert (posts["a"].state, posts["b"].state) == (PostState.needs_reconcile, PostState.failed)
    assert list(result["auth_refused"]) == ["yt/youtube"]


def test_an_account_to_reconnect_does_not_stop_the_reads_of_another(tmp_path, zernio):
    cfg = _live(tmp_path, zernio, "one/instagram", "two/instagram")
    zernio.answers["GET /posts/z7"] = ACCOUNT
    zernio.answers["GET /posts/z8"] = 200, {"id": "z8", "status": "failed", "error": "vendor says no"}
    parked = {"state": PostState.needs_reconcile, "submission_started_at": iso_z(datetime.now(UTC))}
    _post(cfg, "a", "one/instagram", submission_id="z7", **parked)
    _post(cfg, "b", "two/instagram", submission_id="z8", **parked)
    result = reconcile_due(cfg)
    posts = _posts(cfg)
    assert (posts["a"].state, posts["b"].state) == (PostState.needs_reconcile, PostState.failed)
    assert result["auth_refused"] == {}  # the key is fine
    (line,) = _lines(cfg, "poll-error")
    assert line["unit_id"] == "a" and "reconnect_required" in line["err"]


def test_a_dead_grant_does_not_stop_the_numbers_of_another_channel(tmp_path, monkeypatch, zernio):
    other = "UCbbbbbbbbbbbbbbbbbbbbbb"
    cfg = _live(tmp_path, zernio, "one/youtube", "two/youtube")
    grant(monkeypatch, CHANNEL, other)
    google(monkeypatch, DEAD_GRANT, TOKEN, items({"id": "vid2", "statistics": {"viewCount": "7"}}))
    live = {"state": PostState.published, "public_url": "https://youtu.be/x"}
    _post(cfg, "a", "one/youtube", submission_id="vid1", **live)
    _post(cfg, "b", "two/youtube", submission_id="vid2", account_id=other, **live)
    (row,) = YouTubeMetricsClient(cfg, _posts(cfg).values()).list_posts()
    assert row == {"postSubmissionId": "vid2", "metrics": {"views": 7}}


def test_a_post_without_an_id_waits_until_zernio_can_be_searched_for_it(tmp_path, zernio):
    """A day after its send it goes back into the queue, but only when the search for it found nothing."""
    cfg = _live(tmp_path, zernio, "tk/tiktok")
    sent = datetime.now(UTC) - timedelta(days=2)
    _post(cfg, "p", "tk/tiktok", state=PostState.needs_reconcile, submission_started_at=iso_z(sent), sent_content="x")
    zernio.answers["GET /posts"] = KEY
    reconcile_due(cfg)
    assert _posts(cfg)["p"].state is PostState.needs_reconcile
    zernio.answers["GET /posts"] = 200, {"data": [], "hasMore": False}
    reconcile_due(cfg)
    assert _posts(cfg)["p"].state is PostState.queued


# ---- the pass, and what the operator sees ----


@pytest.fixture
def refused(tmp_path, zernio):
    """A live system on the real clock, one post due, and Zernio refuses the key."""
    cfg = _live(tmp_path, zernio, "tk/tiktok")
    _post(cfg, "p", "tk/tiktok", now=datetime.now(UTC))
    zernio.answers["POST /media/uploads"] = KEY
    return cfg


def test_every_page_that_asks_zernio_shows_its_refusal_and_not_a_guess(tmp_path, zernio):
    from fanops.doctor import doctor_report
    from fanops.studio.actions_publish import publish_now
    from fanops.studio.golive import discover_channels

    cfg = _live(tmp_path, zernio, "tk/tiktok")
    _post(cfg, "p", "tk/tiktok", now=datetime.now(UTC))
    zernio.answers["GET /accounts"] = BILL
    (row,) = [c for c in doctor_report(cfg)["checks"] if c["label"].startswith("Zernio backend auth ok")]
    said = [row["hint"], publish_now(cfg, "p", confirmed=True).error, *discover_channels(cfg).detail["notes"]]
    assert len(said) == 3
    for text in said:
        assert "settle the payment in Zernio" in text and "BODY TEXT" not in text


@pytest.mark.parametrize("verb", ["run", "advance"])
def test_a_pass_with_a_refused_login_runs_to_its_end_and_exits_1(refused, zernio, verb):
    assert run_cli(refused, verb) == 1
    assert _stands(_posts(refused)["p"]) == WAITING
    assert _lines(refused, "failed") == [] == _lines(refused, "skipped")
    assert [r["stage"] for r in _lines(refused, "ok") if r["stage"] != "step"] == ["heartbeat"]
    zernio.answers.clear()
    assert run_cli(refused, verb) == 0
    assert len(zernio.created) == 1


def test_a_paused_pass_asks_nobody_and_exits_0(refused, zernio):
    set_paused(refused, True)
    assert run_cli(refused, "run") == 0
    assert zernio.asked == []


def test_a_refused_read_of_the_numbers_exits_1_too(tmp_path, zernio):
    cfg = _live(tmp_path, zernio, "tk/tiktok")
    now = datetime.now(UTC)
    url = "https://www.tiktok.com/@tk/video/1"
    _post(cfg, "p", "tk/tiktok", now=now, state=PostState.published, submission_id="z1", public_url=url)
    assert run_cli(cfg, "run") == 0
    zernio.answers["GET /metrics/posts"] = KEY
    assert run_cli(cfg, "run") == 1
    (line,) = _lines(cfg, "auth_refused")
    assert (line["level"], line["stage"], line["unit_id"]) == ("error", "learn", "zernio")


def test_a_refused_read_of_an_open_post_exits_1_too(tmp_path, zernio):
    cfg = _live(tmp_path, zernio, "tk/tiktok")
    now = datetime.now(UTC)
    zernio.answers["GET /posts/z7"] = KEY
    _post(cfg, "p", "tk/tiktok", now=now, state=PostState.needs_reconcile, submission_id="z7")
    assert run_cli(cfg, "advance") == 1


def test_every_page_and_the_doctor_name_the_login_until_it_is_accepted(refused, zernio):
    from fanops.doctor import doctor_report
    from fanops.health import refresh_strip_metrics
    from fanops.studio.app import create_app

    home = create_app(refused).test_client()

    def seen():
        refresh_strip_metrics(refused)  # the pump writes it after every pass
        (row,) = [c for c in doctor_report(refused)["checks"] if "login" in c["label"] and "accepts" in c["label"]]
        return "1 post waits" in home.get("/").data.decode(), row["ok"], row["hint"]

    assert seen()[:2] == (False, True)
    publish_due(refused)
    shown, ok, hint = seen()
    assert (shown, ok) == (True, False) and "1 post waits" in hint and "ZERNIO_API_KEY" in hint
    zernio.answers.clear()
    publish_due(refused)
    assert len(zernio.created) == 1 and seen()[:2] == (False, True)


def test_a_post_that_cannot_go_out_anyway_waits_for_no_login(refused):
    def waiting():
        return sum(refused_logins(refused, Ledger.load(refused)).values())

    publish_due(refused)
    assert waiting() == 1
    in_use = refused.accounts_path.read_text()
    refused.accounts_path.write_text(in_use.replace('"active"', '"retired"'))  # by hand: its posts stay queued
    assert waiting() == 0
    refused.accounts_path.write_text(in_use)
    with Ledger.transaction(refused) as led:
        led.set_clip_state("clip_p", ClipState.retired)
    assert waiting() == 0


def test_a_post_held_for_another_reason_no_longer_waits_for_the_login(refused):
    """A post keeps one reason. Left behind, the old kind would have Home say that the login is still refused."""
    publish_due(refused)
    assert _stands(_posts(refused)["p"]) == WAITING
    (refused.control / "clip_tag_relevance.json").write_text("{}")
    publish_due(refused)
    post = _posts(refused)["p"]
    assert (post.state, post.error_kind) == (PostState.queued, None) and "tags_incomplete" in post.error_reason
    assert not refused_logins(refused, Ledger.load(refused))


def test_the_backlog_row_leaves_the_refused_posts_to_their_own_row(tmp_path, zernio):
    from fanops.doctor import _daemon_liveness_check

    cfg = _live(tmp_path, zernio, "tk/tiktok")
    _post(cfg, "p", "tk/tiktok", now=datetime.now(UTC), due=timedelta(hours=9))

    def drains():
        return _daemon_liveness_check(cfg, status_reader=lambda *_: {"heartbeat_age_s": 5})["ok"]

    assert not drains()
    with Ledger.transaction(cfg) as led:
        led.set_post_state("p", PostState.queued, error_reason="Zernio 401", error_kind=ErrorKind.auth)
    assert drains()


def test_a_post_moved_to_another_time_no_longer_counts_as_waiting(refused):
    from fanops.studio.actions_schedule import reschedule_bucket, reschedule_post

    publish_due(refused)
    assert reschedule_bucket(refused).ok
    assert _posts(refused)["p"].error_kind is None
    with Ledger.transaction(refused) as led:
        led.posts["p"].scheduled_time = iso_z(datetime.now(UTC) - timedelta(minutes=1))
    publish_due(refused)
    assert _posts(refused)["p"].error_kind is ErrorKind.auth
    with Ledger.transaction(refused) as led:
        led.posts["p"].scheduled_time = iso_z(datetime.now(UTC) + timedelta(days=1))
    assert reschedule_post(refused, "p", iso_z(datetime.now(UTC) + timedelta(days=2))).ok
    assert _posts(refused)["p"].error_kind is None


def test_the_schedule_page_says_which_login_a_post_waits_for(refused):
    from fanops.studio.views_schedule import schedule_rows

    publish_due(refused)
    (row,) = schedule_rows(Ledger.load(refused), refused, now=datetime.now(UTC))
    assert "ZERNIO_API_KEY" in row.blocked_reason


def test_the_studio_answers_with_the_refusal(refused):
    from fanops.studio.actions_run import run_advance

    ran = run_advance(refused, confirmed=True)
    assert not ran.ok and "ZERNIO_API_KEY" in ran.error


def test_make_clips_answers_with_the_refusal(refused):
    from fanops.studio.actions_run import run_prepare

    ran = run_prepare(refused, confirmed=True)
    assert not ran.ok and "ZERNIO_API_KEY" in ran.error


def test_publish_now_answers_with_the_refusal_and_keeps_the_post(refused):
    from fanops.studio.actions_publish import publish_now

    sent = publish_now(refused, "p", confirmed=True)
    assert not sent.ok and sent.error.startswith("not sent, the post stays queued: ") and "ZERNIO_API_KEY" in sent.error
    assert _stands(_posts(refused)["p"]) == WAITING
    (line,) = _lines(refused, "auth_refused")
    assert (line["level"], line["unit_id"], line["waiting"]) == ("error", "zernio", "1")


def test_check_now_answers_with_the_refusal(tmp_path, zernio):
    from fanops.studio.actions_publish import reconcile_inflight

    cfg = _live(tmp_path, zernio, "tk/tiktok")
    zernio.answers["GET /posts/z7"] = KEY
    _post(cfg, "p", "tk/tiktok", state=PostState.needs_reconcile, submission_id="z7")
    checked = reconcile_inflight(cfg)
    assert not checked.ok and "ZERNIO_API_KEY" in checked.error


def test_reconcile_on_the_command_line_names_the_login(tmp_path, zernio, capsys):
    cfg = _live(tmp_path, zernio, "tk/tiktok")
    zernio.answers["GET /posts/z7"] = KEY
    _post(cfg, "p", "tk/tiktok", state=PostState.needs_reconcile, submission_id="z7")
    assert run_cli(cfg, "reconcile") == 1
    assert "ZERNIO_API_KEY" in capsys.readouterr().out


def _video(video_id):
    return {"status": "200"}, json.dumps({"id": video_id})
