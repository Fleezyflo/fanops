"""Zernio API v2 (docs/design/zernio-switchover.md, "Zernio API v2"). Every FanOps call moved from v1: the create
payload's platformOptions, the Idempotency-Key header, the 202 publish job, the nested error envelope, the three-step
media upload, cursor paging and GET /metrics/posts. All offline (mocked requests); the shapes are the v2 spec's
(2.20261219.172856), the read ones also seen live with read-only calls on 2026-12-20."""

from datetime import UTC, datetime

import pytest
from tag_line_fakes import qualify_all

from fanops.config import Config
from fanops.errors import ZernioAuthError
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, ErrorKind, Moment, MomentState, Platform, Post, PostState
from fanops.post.run import publish_due
from fanops.post.zernio import (
    ZernioAccount,
    ZernioPoster,
    _request_id,
    build_zernio_payload,
    zernio_list_accounts,
    zernio_upload_media,
)
from fanops.timeutil import iso_z
from tests.conftest import on_zernio
from tests.fakes import FakeHost

_MEDIA = ["https://media.zernio.com/m/1752_abc_v.mp4"]


class _R:
    def __init__(self, code, body=None, headers=None):
        self.status_code = code
        self._b = body if body is not None else {}
        self.text = str(body)
        self.headers = headers or {}

    def json(self):
        return self._b


def _err(code, **details):
    return {
        "error": {
            "code": code,
            "type": "x",
            "message": "m",
            "param": None,
            "issues": [],
            "requestId": "r",
            "retryable": False,
            "docUrl": "https://docs.zernio.com",
            **({"details": details} if details else {}),
        }
    }


def _cfg(tmp_path):
    return Config(root=tmp_path, env={"ZERNIO_API_KEY": "sk_test"}, host=FakeHost())


def _led(cfg, platform=Platform.tiktok):
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="tk",
            account_id="acc_1",
            platform=platform,
            caption="fire",
            state=PostState.submitting,
            created_at="2026-12-20T10:00:00Z",
            media_urls=list(_MEDIA),
            scheduled_time="2099-01-01T00:00:00Z",
        )
    )
    return led


def _post_once(cfg, *responses):
    calls = []
    it = iter(responses)
    cfg.host.http.post = lambda url, **kw: calls.append((url, kw)) or next(it)
    return calls


# ---- base + payload ----
def test_the_default_base_is_v2(tmp_path):
    assert _cfg(tmp_path).zernio_url == "https://api.zernio.com/v2"


def test_tiktok_options_are_flat_camelcase_platform_options():
    """v2 answers 400 to `platformSpecificData`, a `tiktokSettings` wrapper or any snake_case name."""
    p = build_zernio_payload(account_id="acc_1", platform="tiktok", content="c", media_urls=_MEDIA, scheduled_time=None)
    plat = p["platforms"][0]
    assert "platformSpecificData" not in plat
    assert plat["platformOptions"] == {
        "privacyLevel": "PUBLIC_TO_EVERYONE",
        "allowComment": True,
        "allowDuet": True,
        "allowStitch": True,
        "contentPreviewConfirmed": True,
        "expressConsentGiven": True,
    }
    assert p["mediaItems"] == [{"type": "video", "url": _MEDIA[0]}] and p["publishNow"] is True


def test_instagram_sends_no_platform_options():
    p = build_zernio_payload(
        account_id="acc_ig", platform="instagram", content="c", media_urls=_MEDIA, scheduled_time=None
    )
    assert p["platforms"] == [{"platform": "instagram", "accountId": "acc_ig"}]


# ---- create ----
def test_create_sends_the_idempotency_key_and_reads_the_202_post(tmp_path):
    cfg = _cfg(tmp_path)
    led = _led(cfg)
    calls = _post_once(
        cfg,
        _R(
            202,
            {
                "id": "6a81de3c8179e4b45858390a",
                "status": "publishing",
                "platforms": [
                    {"platform": "tiktok", "status": "pending", "platformPostUrl": None, "platformPostId": None}
                ],
            },
        ),
    )
    post = ZernioPoster(cfg).publish(led, "p1").posts["p1"]
    url, kw = calls[0]
    assert url == "https://api.zernio.com/v2/posts"
    assert kw["headers"]["Idempotency-Key"] == _request_id(led.posts["p1"]) and "x-request-id" not in kw["headers"]
    assert post.state is PostState.submitted and post.submission_id == "6a81de3c8179e4b45858390a"


def test_a_key_still_in_flight_is_retried_and_its_replay_is_the_same_post(tmp_path):
    cfg = _cfg(tmp_path)
    led = _led(cfg)
    calls = _post_once(
        cfg,
        _R(409, _err("idempotency_conflict"), headers={"Retry-After": "1"}),
        _R(202, {"id": "z_1", "platforms": []}),
    )
    post = ZernioPoster(cfg).publish(led, "p1").posts["p1"]
    assert len(calls) == 2 and calls[0][1]["headers"]["Idempotency-Key"] == calls[1][1]["headers"]["Idempotency-Key"]
    assert post.state is PostState.submitted and post.submission_id == "z_1"


def test_a_key_reused_with_another_body_is_burnt_never_parked(tmp_path):
    """A 422 idempotency_key_reused means this post's key reached Zernio before with a different body, and this
    request created nothing: the key is burnt. Parked, the post was never sent again (21 Dec 2026). It fails
    transient at its next send generation, so its next send is a new create under a new key."""
    cfg = _cfg(tmp_path)
    led = _led(cfg)
    _post_once(cfg, _R(422, _err("idempotency_key_reused")))
    post = ZernioPoster(cfg).publish(led, "p1").posts["p1"]
    assert post.state is PostState.failed and post.error_kind is ErrorKind.transient and post.send_generation == 1


def test_another_422_is_a_terminal_failure(tmp_path):
    cfg = _cfg(tmp_path)
    led = _led(cfg)
    _post_once(cfg, _R(422, _err("platform_api_error")))
    post = ZernioPoster(cfg).publish(led, "p1").posts["p1"]
    assert post.state is PostState.failed and post.error_kind is ErrorKind.bad_payload


def test_duplicate_content_reads_its_candidate_from_the_error_envelope(tmp_path):
    cfg = _cfg(tmp_path)
    led = _led(cfg)
    _post_once(cfg, _R(409, _err("duplicate_content", existingPostId="z_old", accountId="acc_1", platform="tiktok")))
    post = ZernioPoster(cfg).publish(led, "p1").posts["p1"]
    assert post.state is PostState.needs_reconcile and post.reconcile_candidate_id == "z_old"
    assert post.submission_id != "z_old"  # a candidate is evidence, never an identity


def test_every_other_409_parks_too(tmp_path):
    cfg = _cfg(tmp_path)
    led = _led(cfg)
    _post_once(cfg, _R(409, _err("account_reconnect_required")))
    post = ZernioPoster(cfg).publish(led, "p1").posts["p1"]
    assert post.state is PostState.needs_reconcile and "conflict_409" in post.error_reason
    assert post.reconcile_candidate_id is None


@pytest.mark.parametrize(
    "status, body, login, repair",
    [
        (401, {}, "zernio", "check ZERNIO_API_KEY"),
        (401, _err("invalid_credentials"), "zernio", "check ZERNIO_API_KEY"),
        (402, _err("payment_required"), "zernio", "settle the payment in Zernio"),
        (403, _err("insufficient_permissions"), "zernio", "check the permissions of ZERNIO_API_KEY"),
        (401, _err("reconnect_required"), "tk/tiktok", "reconnect tk/tiktok in Zernio"),
        (403, _err("reconnect_required"), "tk/tiktok", "reconnect tk/tiktok in Zernio"),
        (401, _err("platform_api_error"), "tk/tiktok", "reconnect tk/tiktok in Zernio"),
        (422, _err("account_restricted"), "tk/tiktok", "reconnect tk/tiktok in Zernio"),
        (409, _err("account_parked"), "tk/tiktok", "reconnect tk/tiktok in Zernio"),
    ],
)
def test_a_refused_login_is_named_by_zernios_code(tmp_path, status, body, login, repair):
    """Zernio gives one code under several statuses, and one status to a refused key and to a refused account."""
    cfg = _cfg(tmp_path)
    led = _led(cfg)
    _post_once(cfg, _R(status, body))
    with pytest.raises(ZernioAuthError, match=repair) as refusal:
        ZernioPoster(cfg).publish(led, "p1")
    assert refusal.value.login == login


# ---- media ----
def test_media_upload_creates_puts_and_completes(tmp_path, mocker):
    cfg = _cfg(tmp_path)
    f = tmp_path / "v.mp4"
    f.write_bytes(b"VIDEO")
    posts = []

    def _post(url, **kw):
        posts.append((url, kw))
        if url.endswith("/media/uploads"):
            return _R(
                201,
                {
                    "id": "up_1",
                    "uploadUrl": "https://r2.example/put?X-Amz-Signature=s",
                    "url": _MEDIA[0],
                    "expiresIn": 3600,
                },
            )
        return _R(200, {"id": "up_1", "url": _MEDIA[0], "status": "completed"})

    cfg.host.http.post = mocker.Mock(side_effect=_post)
    cfg.host.http.put = put = mocker.Mock(return_value=_R(200))
    assert zernio_upload_media(cfg, f) == _MEDIA[0]
    (u1, k1), (u2, _k2) = posts
    assert u1 == "https://api.zernio.com/v2/media/uploads" and k1["headers"]["Idempotency-Key"]
    assert k1["json"] == {"filename": "v.mp4", "contentType": "video/mp4", "size": 5}
    assert u2 == "https://api.zernio.com/v2/media/uploads/up_1/complete"
    assert "Authorization" not in put.call_args.kwargs["headers"]


def test_a_failed_completion_fails_the_upload(tmp_path, mocker):
    cfg = _cfg(tmp_path)
    f = tmp_path / "v.mp4"
    f.write_bytes(b"VIDEO")
    cfg.host.http.post = mocker.Mock(
        side_effect=lambda url, **kw: (
            _R(201, {"id": "up_1", "uploadUrl": "https://r2.example/put", "url": _MEDIA[0], "expiresIn": 3600})
            if url.endswith("/media/uploads")
            else _R(404, _err("resource_not_found"))
        )
    )
    cfg.host.http.put = mocker.Mock(return_value=_R(200))
    with pytest.raises(RuntimeError, match="media complete failed"):
        zernio_upload_media(cfg, f)


# ---- accounts ----
def test_accounts_follow_the_cursor(tmp_path, mocker):
    cfg = _cfg(tmp_path)
    pages = [
        {
            "data": [{"id": "z1", "platform": "tiktok", "username": "wahed_bared"}],
            "pagination": {"nextCursor": "c2", "hasMore": True},
        },
        {
            "data": [{"id": "z2", "platform": "instagram", "username": "perca.late"}],
            "pagination": {"nextCursor": None, "hasMore": False},
        },
    ]
    cfg.host.http.get = get = mocker.Mock(side_effect=[_R(200, b) for b in pages])
    assert zernio_list_accounts(cfg) == [
        ZernioAccount("z1", "wahed_bared", "tiktok"),
        ZernioAccount("z2", "perca.late", "instagram"),
    ]
    assert get.call_args_list[0].kwargs["params"] == {"limit": 100}
    assert get.call_args_list[1].kwargs["params"] == {"limit": 100, "cursor": "c2"}


# ---- reads ----
def test_the_metrics_sweep_reads_v2_rows_by_post_id_or_platform_id(tmp_path, mocker):
    from fanops.post.metrics.zernio_read import ZernioMetricsClient

    cfg = _cfg(tmp_path)
    pages = [
        {
            "data": [
                {
                    "postId": "z1",
                    "platformPostId": "7674",
                    "syncStatus": "synced",
                    "metrics": {"likes": 4, "views": 321, "shares": 2, "reposts": None, "impressions": None},
                }
            ],
            "pagination": {"nextCursor": "c2", "hasMore": True},
            "meta": {},
        },
        {
            "data": [
                {
                    "postId": None,
                    "platformPostId": "18073328816754628",
                    "syncStatus": "synced",
                    "metrics": {"reach": 700, "saves": 12},
                }
            ],
            "pagination": {"nextCursor": None, "hasMore": False},
            "meta": {},
        },
    ]
    cfg.host.http.get = get = mocker.Mock(side_effect=[_R(200, b) for b in pages])
    rows = ZernioMetricsClient(cfg, keys=["z1", "18073328816754628"], since="2026-07-25").list_posts()
    assert get.call_args_list[0].args[0] == "https://api.zernio.com/v2/metrics/posts"
    assert get.call_args_list[0].kwargs["params"] == {"syncStatus": "synced", "limit": 100, "fromDate": "2026-07-25"}
    assert get.call_args_list[1].kwargs["params"]["cursor"] == "c2"
    assert [(r["postSubmissionId"], r["metrics"]) for r in rows] == [
        ("z1", {"likes": 4.0, "views": 321.0, "shares": 2.0}),
        ("18073328816754628", {"reach": 700.0, "saves": 12.0}),
    ]


def test_status_reads_the_v2_post_leg(tmp_path, mocker):
    from fanops.post.metrics.zernio_read import ZernioStatusClient

    cfg = _cfg(tmp_path)
    url = "https://www.tiktok.com/@wahed_bared/video/7674659756547640592"
    cfg.host.http.get = mocker.Mock(
        return_value=_R(
            200,
            {
                "id": "z1",
                "status": "published",
                "platforms": [
                    {
                        "platform": "tiktok",
                        "status": "published",
                        "accountId": "acc_1",
                        "username": "wahed_bared",
                        "platformPostId": "7674659756547640592",
                        "platformPostUrl": url,
                        "error": None,
                    }
                ],
            },
        )
    )
    out = ZernioStatusClient(cfg).get_status("z1")
    assert out["status"] == "published" and out["publicUrl"] == url and out["releaseId"] == "7674659756547640592"
    assert out["tiktokUsername"] == "wahed_bared" and out["tiktokAccounts"][0]["accountId"] == "acc_1"


def test_status_reads_a_failed_leg_message_and_keeps_an_open_instagram_outcome_parked(tmp_path, mocker):
    from fanops.post.metrics.zernio_read import ZernioStatusClient

    cfg = _cfg(tmp_path)
    leg = {
        "platform": "instagram",
        "status": "failed",
        "error": {"message": "Media type not supported.", "category": "user_content", "source": "platform"},
    }
    cfg.host.http.get = mocker.Mock(return_value=_R(200, {"id": "z1", "status": "failed", "platforms": [leg]}))
    assert ZernioStatusClient(cfg).get_status("z1") == {"status": "failed", "errorMessage": "Media type not supported."}
    leg["error"]["message"] = "Instagram did not confirm the publish; retrying."
    assert ZernioStatusClient(cfg).get_status("z1")["status"] == "scheduled"


def test_a_pending_or_deferred_leg_stays_parked(tmp_path, mocker):
    from fanops.post.metrics.zernio_read import ZernioStatusClient

    cfg = _cfg(tmp_path)
    for status, deferral in (
        ("pending", {"reason": "tiktok_daily_cap", "estimatedPublishAt": None, "queuePosition": 3}),
        ("processing", None),
        ("uploading", None),
    ):
        cfg.host.http.get = mocker.Mock(
            return_value=_R(
                200,
                {
                    "id": "z1",
                    "status": "publishing",
                    "platforms": [{"platform": "tiktok", "status": status, "deferral": deferral, "error": None}],
                },
            )
        )
        assert ZernioStatusClient(cfg).get_status("z1")["status"] == "scheduled"


def test_the_single_post_metrics_fallback_reads_the_row_url(tmp_path, mocker):
    from fanops.post.metrics.zernio_read import zernio_analytics_url_and_username

    cfg = _cfg(tmp_path)
    url = "https://www.tiktok.com/@wahed_bared/video/7674659756547640592"
    get = mocker.Mock(
        return_value=_R(
            200,
            {
                "data": [
                    {
                        "postId": "z1",
                        "platform": "tiktok",
                        "accountId": "acc_1",
                        "platformPostUrl": url,
                        "syncStatus": "synced",
                        "metrics": {},
                    }
                ],
                "pagination": {"nextCursor": None, "hasMore": False},
                "meta": {},
            },
        )
    )
    cfg.host.http.get = get
    assert zernio_analytics_url_and_username(cfg, "z1", "acc_1") == (url, None)
    assert get.call_args.args[0] == "https://api.zernio.com/v2/metrics/posts"
    assert get.call_args.kwargs["params"] == {"postId": "z1"}


def test_the_post_list_takes_date_times_and_a_cursor(tmp_path, mocker):
    from fanops.post.metrics.zernio_read import zernio_list_posts

    cfg = _cfg(tmp_path)
    cfg.host.http.get = get = mocker.Mock(
        return_value=_R(200, {"data": [{"id": "z1"}], "pagination": {"nextCursor": "c2", "hasMore": True}})
    )
    posts, pag = zernio_list_posts(
        cfg, account_id="acc_1", date_from="2026-12-01", date_to="2026-12-03", cursor="c1", limit=50
    )
    assert get.call_args.kwargs["params"] == {
        "accountId": "acc_1",
        "status": "published",
        "limit": 50,
        "fromDate": "2026-12-01T00:00:00Z",
        "toDate": "2026-12-03T23:59:59Z",
        "cursor": "c1",
    }
    assert posts == [{"id": "z1"}] and pag == {"nextCursor": "c2", "hasMore": True}


def test_the_health_probe_reads_one_account_because_the_bare_base_is_404(tmp_path, mocker):
    from fanops.health_probes import zernio_dep_health

    cfg = _cfg(tmp_path)
    cfg.host.http.get = get = mocker.Mock(return_value=_R(200, {"data": [], "pagination": {}}))
    assert zernio_dep_health(cfg).ok is True
    assert get.call_args.args[0] == "https://api.zernio.com/v2/accounts" and get.call_args.kwargs["params"] == {
        "limit": 1
    }
    get.return_value = _R(401, _err("invalid_credentials"))
    assert zernio_dep_health(cfg).ok is False


def test_a_send_is_one_create_and_one_upload(tmp_path, zernio):
    """From the queue to Zernio, with nothing of it replaced: the clip's file goes up once, and one post names it."""
    cfg = Config(tmp_path, env=zernio.env, host=FakeHost(now=datetime.now(UTC)))
    on_zernio(cfg, "a/tiktok", account_id="acc_1")
    (tmp_path / "clip.mp4").write_bytes(b"the clip")
    with Ledger.transaction(cfg) as led:
        led.add_moment(Moment(id="m1", parent_id="s1", start=0, end=7, reason="r", state=MomentState.clipped))
        led.add_clip(Clip(id="c1", parent_id="m1", path=str(tmp_path / "clip.mp4"), state=ClipState.queued))
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="acc_1",
                platform=Platform.tiktok,
                caption="fire",
                created_at=iso_z(cfg.host.now()),
                scheduled_time=iso_z(cfg.host.now()),
                state=PostState.queued,
            )
        )
    qualify_all(cfg)
    publish_due(cfg)
    assert [name.split("/")[0].strip() for name in zernio.asked if name.startswith("P")] == [
        "POST",
        "PUT",
        "POST",
        "POST",
    ]
    ((address, video),) = zernio.videos.items()
    (created,) = zernio.created
    assert video == b"the clip"
    assert created["mediaItems"] == [{"type": "video", "url": address}]
    assert created["content"].startswith("fire") and [p["accountId"] for p in created["platforms"]] == ["acc_1"]
    assert Ledger.load(cfg).posts["p1"].state is PostState.submitted
