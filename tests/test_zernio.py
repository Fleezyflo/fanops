# tests/test_zernio.py — Slice 1: the Zernio poster backend (FANOPS_POSTER=zernio). All offline
# (mocked requests). REST contract, Zernio API v2 (OpenAPI 2.20261219.172856): Authorization: Bearer <sk_…>, base
# https://api.zernio.com/v2, POST /posts {content, publishNow, platforms:[{platform, accountId, platformOptions}]}
# -> the Post itself (201 not yet due, 202 due now) with its root `id`; GET /accounts -> {data:[{id, platform,
# username}], pagination:{nextCursor, hasMore}}. The create-post response id key + accounts shape are
# INTEGRATION CHECKPOINTS (locked by SHAPE here); the accounts shape was read live 2026-12-20.
# publishNow:true because FanOps already gated the schedule.
import json
from pathlib import Path

import pytest
from tag_line_fakes import line, qualify

from fanops.config import Config
from fanops.errors import AuthError, ZernioAuthError
from fanops.ledger import Ledger
from fanops.models import Platform, Post, PostState
from fanops.post import get_poster
from fanops.post.zernio import (
    ZernioAccount,
    ZernioPoster,
    build_zernio_payload,
    zernio_check_auth,
    zernio_list_accounts,
)


class _R:
    def __init__(s, code, body=None, text=""):
        s.status_code = code
        s._b = body if body is not None else {}
        s.text = text

    def json(s):
        return s._b


def _cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    monkeypatch.delenv("ZERNIO_API_URL", raising=False)
    return Config(root=tmp_path)


def _post(pid="p1", acct_id="acc_abc"):
    # created_at is REQUIRED to publish (report 11 §8.4): it is the per-incarnation discriminator in the
    # Idempotency-Key, and a post without one is refused BEFORE the network rather than sent with a fabricated
    # key. Every production mint site stamps it (crosspost / repost / crosspost_to_account) and the live
    # ledger has 0 posts without one, so a fixture lacking it was never a shape production could produce.
    return Post(
        id=pid,
        parent_id="c1",
        account="tk",
        account_id=acct_id,
        platform=Platform.tiktok,
        caption="fire",
        state=PostState.submitting,
        created_at="2026-07-16T13:31:00Z",
        media_urls=["https://media.zernio.com/x.mp4"],
        scheduled_time="2099-01-01T00:00:00Z",
        public_url="dryrun://c1",
    )


def _led(cfg, post):
    led = Ledger.load(cfg)
    led.add_post(post)
    return led


# ---- config: zernio is a recognized backend; default base URL; live needs the key ----
def test_poster_backend_accepts_zernio(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    assert Config(root=tmp_path).poster_backend == "zernio"


def test_zernio_url_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.delenv("ZERNIO_API_URL", raising=False)
    assert Config(root=tmp_path).zernio_url == "https://api.zernio.com/v2"
    monkeypatch.setenv("ZERNIO_API_URL", "https://eu.zernio.com/v2/")
    assert Config(root=tmp_path).zernio_url == "https://eu.zernio.com/v2/"


def test_is_live_backend_true_only_with_key(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    assert Config(root=tmp_path).is_live_backend is False
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_x")
    assert Config(root=tmp_path).is_live_backend is True


def test_zernio_auth_error_is_fatal_autherror():
    assert issubclass(ZernioAuthError, AuthError)


def test_preflight_blocks_zernio_without_creds(tmp_path, monkeypatch):
    from fanops.cli import _check_preflight

    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    assert _check_preflight(Config(root=tmp_path)) == 2


# ---- payload shape (offline lock) ----
def test_payload_shape():
    p = build_zernio_payload(
        account_id="acc_abc",
        platform="tiktok",
        content="fire",
        media_urls=["https://media.zernio.com/x.mp4"],
        scheduled_time="2099-01-01T00:00:00Z",
    )
    assert p["content"] == "fire" and p["publishNow"] is True
    plat = p["platforms"][0]
    assert plat["platform"] == "tiktok" and plat["accountId"] == "acc_abc"
    assert p["mediaItems"] == [{"type": "video", "url": "https://media.zernio.com/x.mp4"}]
    assert plat["platformOptions"]["contentPreviewConfirmed"] is True and "platformSpecificData" not in plat


def test_recorded_http_body_matches_fixture():
    fixture = json.loads((Path(__file__).resolve().parent / "fixtures/wire/zernio_tiktok_create.body.json").read_text())
    built = build_zernio_payload(
        account_id="acc_abc",
        platform="tiktok",
        content="fire",
        media_urls=["https://media.zernio.com/x.mp4"],
        scheduled_time="2099-01-01T00:00:00Z",
    )
    assert built == fixture


def test_payload_omits_media_when_none():
    with pytest.raises(ValueError, match="no media"):
        build_zernio_payload(account_id="acc_abc", platform="tiktok", content="c", media_urls=[], scheduled_time=None)


# ---- factory wiring ----
def test_get_poster_returns_zernio(tmp_path, monkeypatch):
    assert isinstance(get_poster(_cfg(tmp_path, monkeypatch)), ZernioPoster)


def test_zernio_content_is_posted_text_for(tmp_path, monkeypatch, mocker):
    import json

    from fanops.caption_compose import posted_text_for
    from fanops.models import Clip, ClipState, Moment, MomentState, Source
    from fanops.source_tags_sidecar import source_tag_locks_path

    cfg = _cfg(tmp_path, monkeypatch)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    led.add_clip(Clip(id="c1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "src_1": {
                    "pile": ["#keep", "#also"],
                    "lock": ["#keep", "#also"],
                    "researched_at": "2026-08-17T00:00:00Z",
                },
            }
        )
    )
    post = _post()
    post.caption = "hello there #invented"
    post.hashtags = ["#keep", "#invented"]
    led.add_post(post)
    qualify(cfg, led, post)  # U3: the line is tag_line's three, never the lock's or the post's
    want = posted_text_for(cfg, led, led.posts["p1"])
    assert want == "hello there\n" + line()
    cap = {}
    mocker.patch(
        "fanops.post.zernio.requests.post",
        side_effect=lambda *a, **kw: cap.update(json=kw.get("json")) or _R(202, {"id": "z_1"}),
    )
    ZernioPoster(cfg).publish(led, "p1")
    assert cap["json"]["content"] == want
    assert led.posts["p1"].sent_content == want and led.posts["p1"].caption == "hello there #invented"


# ---- publish state machine ----
def test_publish_submitted_on_2xx_with_id(tmp_path, monkeypatch, mocker):
    from fanops.caption_compose import posted_text_for

    cfg = _cfg(tmp_path, monkeypatch)
    led = _led(cfg, _post())
    cap = {}

    def _p(url, **kw):
        cap["json"] = kw.get("json")
        return _R(202, {"id": "z_1", "status": "publishing"})

    mocker.patch("requests.post", side_effect=_p)
    led = ZernioPoster(cfg).publish(led, "p1")
    want = posted_text_for(cfg, led, led.posts["p1"])
    assert want
    assert cap["json"]["content"] == want
    assert led.posts["p1"].state is PostState.submitted and led.posts["p1"].submission_id == "z_1"


def test_publish_reads_a_201_post_like_a_202(tmp_path, monkeypatch, mocker):
    # v2 answers 201 when the post is not yet due and 202 when it is: both are the Post, both carry its root id.
    cfg = _cfg(tmp_path, monkeypatch)
    led = _led(cfg, _post())
    mocker.patch("fanops.post.zernio.requests.post", return_value=_R(201, {"id": "z_9", "status": "scheduled"}))
    out = ZernioPoster(cfg).publish(led, "p1").posts["p1"]
    assert out.state is PostState.submitted and out.submission_id == "z_9"


def test_publish_401_is_typed_auth_redacted(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    led = _led(cfg, _post())
    mocker.patch(
        "fanops.post.zernio.requests.post", return_value=_R(401, {"e": "denied SENTINEL"}, text="denied SENTINEL")
    )
    with pytest.raises(ZernioAuthError) as ei:
        ZernioPoster(cfg).publish(led, "p1")
    assert "SENTINEL" not in str(ei.value)


def test_publish_5xx_parks_needs_reconcile(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    led = _led(cfg, _post())
    mocker.patch("fanops.post.zernio.requests.post", return_value=_R(503, {}, text="boom"))
    led = ZernioPoster(cfg).publish(led, "p1")
    assert led.posts["p1"].state is PostState.needs_reconcile


def test_publish_5xx_error_reason_withholds_body(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    led = _led(cfg, _post())
    mocker.patch("fanops.post.zernio.requests.post", return_value=_R(500, {}, text="SENTINEL-BODY"))
    er = ZernioPoster(cfg).publish(led, "p1").posts["p1"].error_reason or ""
    assert "SENTINEL-BODY" not in er and "500" in er


def test_publish_2xx_no_id_parks_needs_reconcile(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    led = _led(cfg, _post())
    mocker.patch("fanops.post.zernio.requests.post", return_value=_R(200, {"ok": True}))
    assert ZernioPoster(cfg).publish(led, "p1").posts["p1"].state is PostState.needs_reconcile


def test_publish_v1_id_shapes_are_not_a_v2_post_id(tmp_path, monkeypatch, mocker):
    # NEGATIVE CONTROL: v1's `_id` and `{post:{_id}}` are not the v2 Post. Reading them as an id would record a
    # submission_id v2 never issued; unreadable, the create parks, never fails (it may be live).
    cfg = _cfg(tmp_path, monkeypatch)
    for pid, body in (("pa", {"_id": "z_1"}), ("pb", {"post": {"_id": "z_9"}})):
        mocker.patch("fanops.post.zernio.requests.post", return_value=_R(202, body))
        out = ZernioPoster(cfg).publish(_led(cfg, _post(pid=pid)), pid).posts[pid]
        assert out.state is PostState.needs_reconcile and out.submission_id is None


def test_publish_other_4xx_fails(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    led = _led(cfg, _post())
    mocker.patch("fanops.post.zernio.requests.post", return_value=_R(422, {}, text="bad"))
    assert ZernioPoster(cfg).publish(led, "p1").posts["p1"].state is PostState.failed


def test_publish_207_parks_while_422_still_fails(tmp_path, monkeypatch, mocker):
    # v2 has no 207 (v1's partial-success answer): a 2xx without the Post's id is Zernio accepting something we
    # cannot name, so it parks for reconcile — never `failed`, which would re-queue a post that may be live.
    cfg = _cfg(tmp_path, monkeypatch)
    mocker.patch("fanops.post.zernio.requests.post", return_value=_R(207, {"partial": "SENTINEL"}, text="partial"))
    led = _led(cfg, _post(pid="p207"))
    out = ZernioPoster(cfg).publish(led, "p207").posts["p207"]
    assert out.state is PostState.needs_reconcile
    assert "success_no_id" in (out.error_reason or "")
    assert "SENTINEL" not in (out.error_reason or "")
    mocker.patch("fanops.post.zernio.requests.post", return_value=_R(422, {}, text="bad"))
    led2 = _led(cfg, _post(pid="p422"))
    assert ZernioPoster(cfg).publish(led2, "p422").posts["p422"].state is PostState.failed


def test_publish_network_error_parks_needs_reconcile(tmp_path, monkeypatch, mocker):
    import requests as _rq

    cfg = _cfg(tmp_path, monkeypatch)
    led = _led(cfg, _post())
    mocker.patch("fanops.post.zernio.requests.post", side_effect=_rq.exceptions.ConnectionError("dropped"))
    assert ZernioPoster(cfg).publish(led, "p1").posts["p1"].state is PostState.needs_reconcile


def test_publish_429_then_success(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    led = _led(cfg, _post())
    mocker.patch("fanops.post.zernio.requests.post", side_effect=[_R(429, {}, text="rate"), _R(202, {"id": "z_2"})])
    led = ZernioPoster(cfg).publish(led, "p1")
    assert led.posts["p1"].state is PostState.submitted and led.posts["p1"].submission_id == "z_2"


# ---- construction guard ----
def test_missing_key_raises_typed_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    with pytest.raises(ZernioAuthError):
        ZernioPoster(Config(root=tmp_path))


# ---- list accounts (Go-Live picklist): GET /accounts -> {data:[{id, platform, username}], pagination} ----
_LAST_PAGE = {"nextCursor": None, "hasMore": False}


def test_list_accounts_parses_id_platform(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    mocker.patch(
        "fanops.post.zernio.requests.get",
        return_value=_R(
            200, {"data": [{"id": "acc_abc", "platform": "tiktok", "username": "fan1"}], "pagination": _LAST_PAGE}
        ),
    )
    out = zernio_list_accounts(cfg)
    assert out == [ZernioAccount("acc_abc", "fan1", "tiktok")]


def test_list_accounts_skips_malformed_items(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    mocker.patch(
        "fanops.post.zernio.requests.get",
        return_value=_R(
            200,
            {
                "data": [{"displayName": "no id"}, "garbage", {"_id": "v1 key"}, {"id": "ok", "platform": "tiktok"}],
                "pagination": _LAST_PAGE,
            },
        ),
    )
    assert zernio_list_accounts(cfg) == [ZernioAccount("ok", "tiktok", "tiktok")]


def test_list_accounts_401_typed_redacted(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    mocker.patch("fanops.post.zernio.requests.get", return_value=_R(401, {}, text="denied SENTINEL"))
    with pytest.raises(ZernioAuthError) as ei:
        zernio_list_accounts(cfg)
    assert "SENTINEL" not in str(ei.value)


# ---- cheap auth probe (Go-Live "Save & test") ----
def test_check_auth_true_on_2xx(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    mocker.patch("fanops.post.zernio.requests.get", return_value=_R(200, {"data": [], "pagination": _LAST_PAGE}))
    assert zernio_check_auth(cfg) is True


def test_check_auth_raises_on_401(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    mocker.patch("fanops.post.zernio.requests.get", return_value=_R(401, {}, text="x"))
    with pytest.raises(ZernioAuthError):
        zernio_check_auth(cfg)


def test_check_auth_false_on_other_failure(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    mocker.patch("fanops.post.zernio.requests.get", return_value=_R(500, {}, text="boom"))
    assert zernio_check_auth(cfg) is False
