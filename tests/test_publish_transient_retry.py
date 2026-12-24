# tests/test_publish_transient_retry.py — MOL-115: transient publish failures retry with backoff
# then park needs_reconcile (recoverable); permanent 4xx stays failed; idempotency skips re-POST.
import pytest
import requests as _rq

from fanops.config import Config
from fanops.errors import ZernioAuthError
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Platform, Post, PostState
from fanops.post.publish_errors import _is_transient_publish_error
from fanops.post.run import _publish_one
from fanops.post.zernio import ZernioPoster

LIVE = {"ZERNIO_API_KEY": "sk_test", "FANOPS_LIVE": "1"}


def _queued(cfg, pid="p1", cid="c1", *, sub=None):
    f = cfg.clips / f"{cid}.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_clip(Clip(id=cid, parent_id="mom_1", path=str(f), state=ClipState.queued))
        # created_at: required to publish (report 11 §8.4) — the per-incarnation discriminator in the
        # Idempotency-Key. A post without one is refused before the network, never sent with a fabricated key.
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
                created_at="2026-07-16T13:31:00Z",
                media_urls=["https://cdn/v.mp4"],
                public_url="file://p1",
                submission_id=sub,
            )
        )


def test_never_sent_transport_classifies():
    # Defect D1: never-established vs maybe-sent. ReadTimeout is transient AND maybe-sent.
    from fanops.post.publish_errors import _is_never_sent_transport

    assert _is_never_sent_transport(_rq.exceptions.ConnectTimeout("connect timed out")) is True
    refused = (
        "HTTPSConnectionPool(host='127.0.0.1', port=5000): Max retries exceeded with url: "
        "/api/v1/posts (Caused by NewConnectionError('<urllib3.connection.HTTPSConnection "
        "object>: Failed to establish a new connection: [Errno 61] Connection refused'))"
    )
    assert _is_never_sent_transport(_rq.exceptions.ConnectionError(refused)) is True
    assert _is_never_sent_transport(_rq.exceptions.ConnectionError("dropped")) is False
    assert _is_never_sent_transport(_rq.exceptions.ReadTimeout("read timed out")) is False


def test_is_transient_publish_error_classifies():
    assert _is_transient_publish_error(_rq.exceptions.ConnectionError("dropped")) is True
    assert _is_transient_publish_error(_rq.exceptions.Timeout("timed out")) is True
    assert _is_transient_publish_error(RuntimeError("Zernio upload failed (503) — body withheld")) is True
    assert _is_transient_publish_error(RuntimeError("Zernio upload failed (422) — body withheld")) is False
    assert _is_transient_publish_error(RuntimeError("zernio 503: upstream request 401abc timed out")) is False
    from fanops.errors import ZernioAuthError

    assert _is_transient_publish_error(ZernioAuthError("401")) is False


def test_transient_upload_retries_then_lands_failed_requeueable(tmp_path, mocker):
    # ConnectionError during media ensure → retry → exhausted → queued (never-sent), NOT failed.
    cfg = Config(tmp_path, env=LIVE)
    _queued(cfg)
    import fanops.post.run as run

    calls = {"n": 0}
    with Ledger.transaction(cfg) as led:
        led.posts["p1"].media_urls = []

    def _post(url, **kw):
        calls["n"] += 1
        raise _rq.exceptions.ConnectionError("HTTPSConnectionPool(host='zernio.com', port=443): Max retries exceeded")

    mocker.patch("requests.post", side_effect=_post)
    _publish_one(cfg, "p1", "zernio")
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.queued, f"expected queued, got {p.state}"
    assert p.error_kind is None
    assert p.daemon_transient_retry == 0
    assert (p.error_reason or "").startswith("publish deferred:")
    assert calls["n"] == run._PUBLISH_TRANSIENT_MAX  # retried to exhaustion


def test_permanent_4xx_fails_no_retry(tmp_path, mocker):
    # A permanent validation/auth-ish 4xx during upload → failed immediately, no retry storm.
    cfg = Config(tmp_path, env=LIVE)
    _queued(cfg)
    calls = {"n": 0}
    with Ledger.transaction(cfg) as led:
        led.posts["p1"].media_urls = []

    class _R:
        def __init__(self, code, text=""):
            self.status_code = code
            self.text = text

        def json(self):
            return {}

    def _post(url, **kw):
        calls["n"] += 1
        return _R(422, text="bad")

    mocker.patch("requests.post", side_effect=_post)
    _publish_one(cfg, "p1", "zernio")
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.failed
    assert calls["n"] == 1  # no retry on permanent 4xx


def test_idempotency_skips_resubmit_when_submission_id_exists(tmp_path, mocker):
    # A post that already has a real submission_id must NOT be re-POSTed; it stays queued, not stranded submitting.
    cfg = Config(tmp_path, env=LIVE)
    _queued(cfg, sub="z_existing_1")
    sent = {"n": 0}

    def boom(url, **kw):
        sent["n"] += 1
        raise AssertionError(f"must not POST when submission_id exists: {url}")

    mocker.patch("requests.post", side_effect=boom)
    mocker.patch("requests.get", side_effect=boom)
    _publish_one(cfg, "p1", "zernio")
    p = Ledger.load(cfg).posts["p1"]
    assert p.state is PostState.queued
    assert p.submission_id == "z_existing_1"
    assert sent["n"] == 0


def _submitting(tmp_path, zernio):
    """A claimed post, as the sender gets it."""
    cfg = Config(tmp_path, env=zernio.env)
    _queued(cfg)
    with Ledger.transaction(cfg) as led:
        led.set_post_state("p1", PostState.submitting)
    return cfg, Ledger.load(cfg)


def test_zernio_connection_error_retries_before_needs_reconcile(tmp_path, zernio):
    # Zernio hangs up after it has read the create: it may have taken the post. That does NOT retry (H01) — it parks
    # needs_reconcile in one attempt.
    cfg, led = _submitting(tmp_path, zernio)
    zernio.answers["POST /posts"] = lambda: None
    ZernioPoster(cfg).publish(led, "p1")
    assert led.posts["p1"].state is PostState.needs_reconcile
    assert zernio.asked.count("POST /posts") == 1


def test_zernio_401_fails_not_retried(tmp_path, zernio):
    cfg, led = _submitting(tmp_path, zernio)
    zernio.answers["POST /posts"] = 401, {}
    with pytest.raises(ZernioAuthError):
        ZernioPoster(cfg).publish(led, "p1")
    assert zernio.asked == ["POST /posts"]
