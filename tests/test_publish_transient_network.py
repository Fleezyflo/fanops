# tests/test_publish_transient_network.py — MOL-125: DNS/read-timeout transients classify
# retryable; pre-send exhaustion stays queued (never-sent), not terminal on first blip; 4xx unchanged.
from datetime import UTC

import requests as _rq

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, ErrorKind, Moment, MomentState, Platform, Post, PostState
from fanops.post.publish_errors import _is_transient_publish_error
from fanops.post.publish_requeue import _requeue_rate_limited_for_daemon, _requeue_transient_failed_for_daemon
from fanops.post.run import _publish_one
from fanops.studio.views_common import is_transient_failure
from fanops.studio.views_posted import _RETRYABLE_FAILURES, classify_failure


def _live_zernio(monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    monkeypatch.setenv("FANOPS_LIVE", "1")


def _queued(cfg, pid="p1", cid="c1", *, sub=None):
    f = cfg.clips / f"{cid}.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_clip(Clip(id=cid, parent_id="mom_1", path=str(f), state=ClipState.queued))
        led.add_post(
            Post(
                id=pid,
                parent_id=cid,
                account="tk",
                account_id="z1",
                platform=Platform.tiktok,
                caption="c",
                scheduled_time="2020-01-01T00:00:00Z",
                state=PostState.queued,
                media_urls=["https://cdn/v.mp4"],
                public_url="dryrun://p1",
                submission_id=sub,
            )
        )


def _fail_post(pid, reason, *, kind=None):
    return Post(
        id=pid,
        parent_id="c1",
        account="a",
        account_id="1",
        platform=Platform.tiktok,
        caption="x",
        state=PostState.failed,
        error_reason=reason,
        error_kind=kind,
    )


def test_is_transient_publish_error_dns_and_read_timeout():
    dns = _rq.exceptions.ConnectionError(
        "HTTPSConnectionPool(host='zernio.com', port=443): Max retries exceeded with url: /posts "
        "(Caused by NameResolutionError(\"Failed to resolve 'zernio.com'\"))"
    )
    assert _is_transient_publish_error(dns) is True
    assert (
        _is_transient_publish_error(_rq.exceptions.ReadTimeout("zernio.com Read timed out (read timeout=30)")) is True
    )
    assert (
        _is_transient_publish_error(RuntimeError("publish failed: zernio.com Read timed out (read timeout=30)")) is True
    )


def test_is_transient_failure_reads_typed_error_kind():
    assert (
        is_transient_failure(
            _fail_post("to", "publish failed: zernio.com Read timed out (read timeout=30)", kind=ErrorKind.transient)
        )
        is True
    )
    assert (
        is_transient_failure(
            _fail_post("dns", "publish failed: NameResolutionError for zernio.com", kind=ErrorKind.transient)
        )
        is True
    )
    assert (
        classify_failure(
            _fail_post("dns", "publish failed: NameResolutionError for zernio.com", kind=ErrorKind.transient)
        )
        == "transient"
    )
    assert (
        classify_failure(
            _fail_post("to", "publish failed: zernio.com Read timed out (read timeout=30)", kind=ErrorKind.transient)
        )
        == "transient"
    )
    # Untyped legacy row: no prose fallback — unknown
    assert classify_failure(_fail_post("legacy", "publish failed: NameResolutionError for zernio.com")) == "unknown"
    assert "transient" in _RETRYABLE_FAILURES


class _R:
    def __init__(self, code, body=None, text=""):
        self.status_code = code
        self._b = {} if body is None else body
        self.text = text

    def json(self):
        return self._b


def test_transient_pre_send_not_failed_on_first_failure(tmp_path, monkeypatch, mocker):
    _live_zernio(monkeypatch)
    cfg = Config(root=tmp_path)
    _queued(cfg)
    with Ledger.transaction(cfg) as led:
        led.posts["p1"].media_urls = []
        led.posts["p1"].created_at = "2026-07-16T13:31:00Z"
    n = {"presign": 0}

    def _post(url, **kw):
        u = str(url)
        if u.endswith("/media/uploads"):
            n["presign"] += 1
            if n["presign"] == 1:
                raise _rq.exceptions.ReadTimeout("api.zernio.com Read timed out (read timeout=30)")
            return _R(
                200, {"id": "up_1", "uploadUrl": "https://signed.example/u", "url": "https://media.zernio.com/x.mp4"}
            )
        if u.endswith("/media/uploads/up_1/complete"):
            return _R(200, {"id": "up_1", "url": "https://media.zernio.com/x.mp4", "status": "completed"})
        if u.endswith("/posts"):
            return _R(202, {"id": "z_1", "status": "publishing"})
        raise AssertionError(u)

    mocker.patch("requests.post", side_effect=_post)
    mocker.patch("requests.put", return_value=_R(200, {}))
    mocker.patch(
        "requests.get", return_value=_R(200, {"data": [], "pagination": {"nextCursor": None, "hasMore": False}})
    )
    _publish_one(cfg, "p1", "zernio")
    p = Ledger.load(cfg).posts["p1"]
    assert n["presign"] == 2
    assert p.state is not PostState.failed
    assert p.state is not PostState.published


def test_transient_pre_send_exhausted_stays_queued(tmp_path, monkeypatch, mocker):
    _live_zernio(monkeypatch)
    cfg = Config(root=tmp_path)
    _queued(cfg)
    with Ledger.transaction(cfg) as led:
        led.posts["p1"].media_urls = []
        led.posts["p1"].created_at = "2026-07-16T13:31:00Z"

    def _post(url, **kw):
        raise _rq.exceptions.ConnectionError("NameResolutionError zernio.com")

    mocker.patch("requests.post", side_effect=_post)
    _publish_one(cfg, "p1", "zernio")
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.queued
    assert p.error_kind is None
    assert not p.submission_id
    assert p.daemon_transient_retry == 0
    assert (p.error_reason or "").startswith("publish deferred:")


def test_permanent_4xx_still_fails_immediately(tmp_path, monkeypatch, mocker):
    _live_zernio(monkeypatch)
    cfg = Config(root=tmp_path)
    _queued(cfg)
    calls = {"n": 0}
    with Ledger.transaction(cfg) as led:
        led.posts["p1"].media_urls = []
        led.posts["p1"].created_at = "2026-07-16T13:31:00Z"

    def boom(url, **kw):
        calls["n"] += 1
        return _R(422, {}, text="bad")

    mocker.patch("requests.post", side_effect=boom)
    _publish_one(cfg, "p1", "zernio")
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.failed
    assert calls["n"] == 1
    assert p.error_kind is not ErrorKind.transient
    assert classify_failure(p) != "transient"


def test_daemon_transient_requeue_bounded_then_stays_failed(tmp_path, monkeypatch):
    _live_zernio(monkeypatch)
    cfg = Config(root=tmp_path)
    _queued(cfg)
    from fanops.post import publish_requeue

    with Ledger.transaction(cfg) as led:
        led.posts["p1"] = led.posts["p1"].model_copy(
            update={
                "state": PostState.failed,
                "error_kind": ErrorKind.transient,
                "error_reason": "publish failed: NameResolutionError zernio.com",
                "daemon_transient_retry": publish_requeue._DAEMON_TRANSIENT_MAX,
            }
        )
    assert _requeue_transient_failed_for_daemon(cfg) == 1
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.queued
    assert p.error_kind is None
    assert p.error_reason is None
    assert p.daemon_transient_retry == publish_requeue._DAEMON_TRANSIENT_MAX


def test_recover_posts_retries_transient_failed(tmp_path):
    from fanops.models import Moment, MomentState, Source
    from fanops.studio.actions_recover import recover_posts

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    # The `c1`/`mom_1` rows this seed always NAMED but never created: T3.4's re-arm guard reads lineage via
    # `Ledger.is_suppressed`, which fails CLOSED — a post whose parent clip row is missing is suppressed.
    led.add_source(Source(id="src_1", source_path="/v.mp4", duration=10.0))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="c1", parent_id="mom_1", path="/c1.mp4", state=ClipState.captioned))
    led.add_post(
        _fail_post("dns", "publish failed: zernio.com Read timed out (read timeout=30)", kind=ErrorKind.transient)
    )
    led.save()
    res = recover_posts(cfg, ["dns"], action="retry", reason="studio_retry_transient")
    assert res.ok and res.detail["retried"] == 1
    assert Ledger.load(cfg).posts["dns"].state is PostState.queued


def _rate_fail(cfg, pid, *, account_id="ig1", sub=None, retry=0):
    from fanops.models import Moment, MomentState, Source

    f = cfg.clips / f"{pid}.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        if "src_1" not in led.sources:
            led.add_source(Source(id="src_1", source_path="/v.mp4", duration=10.0))
        if "mom_1" not in led.moments:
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
        if pid not in led.clips:
            led.add_clip(Clip(id=pid, parent_id="mom_1", path=str(f), state=ClipState.captioned))
        led.add_post(
            Post(
                id=pid,
                parent_id=pid,
                account="a",
                account_id=account_id,
                platform=Platform.instagram,
                caption="c",
                state=PostState.failed,
                error_kind=ErrorKind.rate_limit,
                error_reason="429 (body withheld)",
                submission_id=sub,
                daemon_transient_retry=retry,
                scheduled_time="2026-08-31T07:00:00Z",
            )
        )


def test_requeue_rate_limit_one_per_account_id(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    cfg = Config(root=tmp_path)
    _rate_fail(cfg, "r1", account_id="ig1")
    _rate_fail(cfg, "r2", account_id="ig1")
    assert _requeue_rate_limited_for_daemon(cfg) == 1
    led = Ledger.load(cfg)
    queued = [p.id for p in led.posts.values() if p.state is PostState.queued]
    failed = [p.id for p in led.posts.values() if p.state is PostState.failed]
    assert len(queued) == 1 and len(failed) == 1
    assert led.posts[queued[0]].error_kind is None
    assert led.posts[failed[0]].error_kind is ErrorKind.rate_limit


def test_requeue_rate_limit_skips_real_submission_id(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    cfg = Config(root=tmp_path)
    _rate_fail(cfg, "real", account_id="ig1", sub="cmtgxb3ma000ep87wxbmawjms")
    assert _requeue_rate_limited_for_daemon(cfg) == 0
    assert Ledger.load(cfg).posts["real"].state is PostState.failed


def test_a_platform_limit_never_uses_up_a_posts_tries(tmp_path, monkeypatch):
    """A limit says nothing about the post, and YouTube's quota lasts all day: a post refused more often than the retry
    cap goes back to the queue once its hour has passed, instead of staying `failed` for good."""
    from datetime import datetime

    from fanops.post.publish_requeue import _DAEMON_TRANSIENT_MAX, _RATE_LIMIT_COOL_OFF
    from fanops.timeutil import iso_z

    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    cfg = Config(root=tmp_path)
    _rate_fail(cfg, "r1", retry=_DAEMON_TRANSIENT_MAX)
    with Ledger.transaction(cfg) as led:
        led.posts["r1"].submission_started_at = iso_z(datetime.now(UTC) - 2 * _RATE_LIMIT_COOL_OFF)
    assert _requeue_rate_limited_for_daemon(cfg, cool_off=_RATE_LIMIT_COOL_OFF) == 1
    assert Ledger.load(cfg).posts["r1"].state is PostState.queued


def test_a_failed_429_is_not_resent_in_its_pass_and_returns_after_the_hour(tmp_path, monkeypatch, mocker):
    """One `fanops run` pass calls publish_due once per advance. Main re-queued a 429 on the next call and
    sent it again on the call after. The daemon requeue now waits out an hour, counted from the claim that
    took the 429 (submission_started_at); after it the post comes back on the cadence owner's next slot and
    is sent there, with no operator action. Zernio parks a 429 needs_reconcile, so the `failed` rate_limit
    row is seeded: the shape older rows carry."""
    from datetime import datetime, timedelta

    import fanops.post.publish_requeue as requeue
    import fanops.post.run as run
    from fanops.models import Source
    from fanops.timeutil import iso_z, parse_iso

    t0 = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    clock = {"now": t0}

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr(run, "datetime", _Clock)  # the claim stamp (submission_started_at)
    monkeypatch.setattr(requeue, "datetime", _Clock)  # the requeue's cool-off clock
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path)
    f = cfg.clips / "c1.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v.mp4", duration=10.0))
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
        led.add_clip(Clip(id="c1", parent_id="mom_1", path=str(f), state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="ig1",
                platform=Platform.instagram,
                caption="c",
                post_type="post",
                state=PostState.failed,
                created_at=iso_z(t0),
                error_kind=ErrorKind.rate_limit,
                error_reason="429 (body withheld)",
                submission_started_at=iso_z(t0),  # the claim that took the 429
                scheduled_time=iso_z(t0),
                media_urls=["https://h/v.mp4"],
            )
        )
    from tag_line_fakes import qualify

    led = Ledger.load(cfg)
    qualify(cfg, led, led.posts["p1"], now=t0)  # U3: a complete tag line on this clock, else it is held unsent
    sent = []

    def _post(url, **kw):  # Zernio accepts the create once the post is sent again
        sent.append(clock["now"])
        return _R(202, {"id": "z_2", "status": "publishing"})

    mocker.patch("requests.post", side_effect=_post)

    def publish_at(minutes):
        clock["now"] = t0 + timedelta(minutes=minutes)
        run.publish_due(cfg, now=iso_z(clock["now"]))
        return Ledger.load(cfg).posts["p1"]

    publish_at(1)  # main re-queued it here ...
    p = publish_at(2)  # ... and sent it again here, in the same pass
    assert sent == []
    assert p.state is PostState.failed and p.error_kind is ErrorKind.rate_limit
    p = publish_at(61)  # the hour has passed: re-queued on the cadence owner's slot
    assert sent == [] and p.state is PostState.queued and p.daemon_transient_retry == 1
    slot = parse_iso(p.scheduled_time)
    assert slot > clock["now"]
    p = publish_at(int((slot - t0).total_seconds() // 60) + 1)  # sent at that slot
    assert len(sent) == 1
    assert p.state is PostState.needs_reconcile and p.submission_id == "z_2" and p.daemon_transient_retry == 1


# submission_id idempotency is owned by
# test_publish_transient_retry.py::test_idempotency_skips_resubmit_when_submission_id_exists
# (an identical copy lived here; that one seeds created_at, so it is the stronger seed).
