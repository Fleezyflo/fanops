"""Slice 5 — Zernio reconcile + metrics. ZernioMetricsClient reads per-post analytics into the
lift/learning loop; ZernioStatusClient resolves a parked post's live state +
TikTok permalink for reconcile (mirrors BlotatoStatusClient — Zernio HAS a real single-post lookup). The
analytics/status response SHAPES are INTEGRATION CHECKPOINTS: the maps accept the documented aliases +
common nestings, locked offline here, verified live by the operator. The headline proof is per-post
DISPATCH: with IG riding the global zernio and a per-account tiktok->zernio override, one metrics pull
routes EACH submission through its channel's route to the Zernio client."""

import json
from datetime import UTC, datetime

import pytest

from fanops.accounts import add_account, set_backend
from fanops.config import Config
from fanops.errors import ZernioAuthError
from fanops.ledger import Ledger
from fanops.models import Platform, Post, PostState
from fanops.post.metrics.zernio_read import (
    _ZERNIO_STATE_MAP,
    ZernioMetricsClient,
    ZernioStatusClient,
    _map_zernio_analytics,
    tiktok_permalink_verdict,
    verify_tiktok_permalink,
    zernio_permalink_from_analytics,
    zernio_reported_tiktok_username,
)
from fanops.reconcile import _capture_publish_fields, _tiktok_url_confirmed, reconcile_posts
from fanops.reconcile_mirror import _default_get_status
from fanops.timeutil import iso_z
from fanops.track import _default_list_posts, pull_metrics

_PUB = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)


class _R:
    def __init__(self, code, body):
        self.status_code = code
        self._b = body
        self.text = str(body)

    def json(self):
        if isinstance(self._b, Exception):
            raise self._b
        return self._b


def _zenv(monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    monkeypatch.delenv("ZERNIO_API_URL", raising=False)
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)


def _published(pid, sub, account="tt", platform=Platform.tiktok):
    url = "https://www.tiktok.com/@tt/video/1" if platform is Platform.tiktok else "https://www.instagram.com/reel/AAA/"
    return Post(
        id=pid,
        parent_id="c",
        account=account,
        account_id="z1",
        platform=platform,
        caption="x",
        state=PostState.published,
        submission_id=sub,
        published_at=iso_z(_PUB),
        public_url=url,
    )


# ---------------------------------------------------------------- analytics shape mapping ----
def test_map_analytics_flat_dict():
    out = _map_zernio_analytics({"likes": 7, "comments": 2, "shares": 3, "saves": 9, "reach": 1000, "views": 5000})
    assert out == {"likes": 7.0, "comments": 2.0, "shares": 3.0, "saves": 9.0, "reach": 1000.0, "views": 5000.0}


def test_map_analytics_labeled_array():
    arr = [{"label": "Likes", "value": "4"}, {"metric": "Shares", "count": 6}, {"name": "Saves", "total": "8"}]
    assert _map_zernio_analytics(arr) == {"likes": 4.0, "shares": 6.0, "saves": 8.0}


def test_map_analytics_nested_under_metrics_or_insights():
    assert _map_zernio_analytics({"metrics": {"saves": 11}}) == {"saves": 11.0}
    assert _map_zernio_analytics({"insights": {"views": 12}}) == {"views": 12.0}
    assert _map_zernio_analytics({"data": {"likes": 13}}) == {"likes": 13.0}


def test_map_analytics_tiktok_field_aliases():
    # TikTok's own field names: diggCount=likes, playCount=views, collectCount=saves, shareCount, commentCount.
    out = _map_zernio_analytics(
        {"diggCount": 100, "playCount": 9000, "collectCount": 12, "shareCount": 4, "commentCount": 7}
    )
    assert out == {"likes": 100.0, "views": 9000.0, "saves": 12.0, "shares": 4.0, "comments": 7.0}


def test_map_analytics_drops_unknown_and_uncoercible():
    out = _map_zernio_analytics({"saves": 5, "title": "hello", "weird": "NaN-ish", "nested": {"a": 1}})
    assert out == {"saves": 5.0}  # unknown labels + non-numeric dropped; lift_score whitelists anyway


def test_map_analytics_non_container_is_empty():
    assert _map_zernio_analytics(None) == {} and _map_zernio_analytics("oops") == {} and _map_zernio_analytics(7) == {}


# ---------------------------------------------------------------- ZernioMetricsClient ----
def _sweep(*rows, cursor=None):
    """One page of GET /metrics/posts (Zernio API v2 `getPostMetrics`): one row per publication, cursor-paged."""
    return {"data": list(rows), "pagination": {"nextCursor": cursor, "hasMore": cursor is not None}, "meta": {}}


def _row(post_id=None, platform_id=None, metrics=None, sync="synced", platform="tiktok", account="z1"):
    return {
        "postId": post_id,
        "platformPostId": platform_id,
        "platform": platform,
        "accountId": account,
        "syncStatus": sync,
        "metrics": metrics,
    }


def test_metrics_client_sweeps_the_list_once_not_per_post(tmp_path, monkeypatch, mocker):
    """NEGATIVE CONTROL. One GET per post (postId=) timed out 300 times a day on Dec 19; the client now pages the
    list once and matches each row to the posts asked for."""
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    spy = mocker.patch(
        "requests.get",
        return_value=_R(
            200, _sweep(_row("zid", metrics={"likes": 3, "saves": 30}), _row("other", metrics={"likes": 9}))
        ),
    )
    rows = ZernioMetricsClient(cfg, keys=["zid"], since="2026-07-25").list_posts("30d")
    assert spy.call_count == 1 and spy.call_args[0][0].endswith("/metrics/posts")
    assert spy.call_args[1]["params"] == {"syncStatus": "synced", "limit": 100, "fromDate": "2026-07-25"}
    assert rows == [
        {"postSubmissionId": "zid", "metrics": {"likes": 3.0, "saves": 30.0}, "_raw_labels": ["likes", "saves"]}
    ]


def test_metrics_client_reads_a_post_zernio_did_not_publish_by_its_platform_id(tmp_path, monkeypatch, mocker):
    """An Instagram reel published before Zernio has no Zernio post id (postId null); its row matches the
    post's media_id, the platform's own id. A null metric (v2 sends `impressions: null`) is no reading."""
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    mocker.patch(
        "requests.get",
        return_value=_R(
            200,
            _sweep(
                _row(None, "18073328816754628", {"reach": 500, "saves": 9, "impressions": None}, platform="instagram")
            ),
        ),
    )
    rows = ZernioMetricsClient(cfg, keys=["cmtj8awio0000p8i8t1np9728", "18073328816754628"]).list_posts()
    assert [(r["postSubmissionId"], r["metrics"]) for r in rows] == [
        ("18073328816754628", {"reach": 500.0, "saves": 9.0})
    ]


def test_metrics_client_pages_until_the_last_page(tmp_path, monkeypatch, mocker):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    pages = {
        None: _sweep(_row("a", metrics={"likes": 1}), cursor="c2"),
        "c2": _sweep(cursor="c3"),  # a short (empty) middle page
        "c3": _sweep(_row("b", metrics={"likes": 2})),
    }
    spy = mocker.patch("requests.get", side_effect=lambda url, **kw: _R(200, pages[kw["params"].get("cursor")]))
    rows = ZernioMetricsClient(cfg, keys=["a", "b"]).list_posts()
    assert spy.call_count == 3 and [r["postSubmissionId"] for r in rows] == ["a", "b"]
    assert [c[1]["params"].get("cursor") for c in spy.call_args_list] == [None, "c2", "c3"]


def test_metrics_client_never_records_an_unsynced_row(tmp_path, monkeypatch, mocker):
    """A pending or unavailable row reads 0 for every metric: recorded, it would zero the post."""
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    mocker.patch(
        "requests.get",
        return_value=_R(
            200,
            _sweep(
                _row("zid", metrics={"likes": 0, "views": 0}, sync="pending"),
                _row("zid2", metrics={"likes": 0}, sync="unavailable"),
            ),
        ),
    )
    assert ZernioMetricsClient(cfg, keys=["zid", "zid2"]).list_posts() == []


def test_metrics_client_no_ids_no_network(tmp_path, monkeypatch, mocker):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    spy = mocker.patch("requests.get")
    assert ZernioMetricsClient(cfg, keys=None).list_posts("30d") == []
    spy.assert_not_called()  # None -> [] (no crash for cmd_track callers)


def test_metrics_client_401_raises_autherror_halts(tmp_path, monkeypatch, mocker):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    mocker.patch("requests.get", return_value=_R(401, {"error": "sk_leak?"}))
    with pytest.raises(ZernioAuthError) as ei:
        ZernioMetricsClient(cfg, keys=["zid"]).list_posts("30d")
    assert "sk_test" not in str(ei.value) and "sk_leak" not in str(ei.value)  # body + key WITHHELD


def test_metrics_client_failed_page_keeps_the_rows_already_read(tmp_path, monkeypatch, mocker):
    # A failure mid-sweep ends the sweep with the rows already read: an unread post simply has no row, so its
    # prior snapshot survives (never a metrics={} row that record_metrics would WHOLESALE-zero), read again next pass.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)

    def by_page(url, **kw):
        return (
            _R(503, "down")
            if kw["params"].get("cursor") == "c2"
            else _R(200, _sweep(_row("ok", metrics={"saves": 2}), cursor="c2"))
        )

    mocker.patch("requests.get", side_effect=by_page)
    rows = ZernioMetricsClient(cfg, keys=["ok", "later"]).list_posts("30d")
    assert rows == [{"postSubmissionId": "ok", "metrics": {"saves": 2.0}, "_raw_labels": ["saves"]}]
    assert '"outcome":"sweep_failed"' in cfg.log_path.read_text()


def test_metrics_client_missing_key_raises_at_construction(tmp_path, monkeypatch):
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    with pytest.raises(ZernioAuthError):
        ZernioMetricsClient(Config(root=tmp_path), keys=["zid"])


# ---------------------------------------------------------------- ZernioStatusClient ----
def test_status_published_returns_permalink(tmp_path, monkeypatch, mocker):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    url = "https://www.tiktok.com/@mark/video/7300000000000000000"
    spy = mocker.patch("requests.get", return_value=_R(200, {"status": "published", "permalink": url}))
    assert ZernioStatusClient(cfg).get_status("zid") == {"status": "published", "publicUrl": url}
    assert "posts/zid" in spy.call_args[0][0]


@pytest.mark.parametrize(
    ("vendor_status", "status"),
    [
        pytest.param("error", "failed", id="failed"),
        # processing/queued/anything-unrecognized -> 'scheduled' (parked) — NEVER guessed failed (a failed is
        # re-queueable -> the double-post hazard for a possibly-live post).
        pytest.param("processing", "scheduled", id="unknown_state_parks_never_failed"),
    ],
)
def test_a_vendor_status_maps_to_ours(tmp_path, monkeypatch, mocker, vendor_status, status):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    mocker.patch("requests.get", return_value=_R(200, {"status": vendor_status}))
    assert ZernioStatusClient(cfg).get_status("zid") == {"status": status}


def test_status_failed_reads_platform_error_message(tmp_path, monkeypatch, mocker):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    msg = "TikTok direct posting is at capacity right now."
    body = {
        "id": "zid",
        "status": "failed",
        "platforms": [{"platform": "tiktok", "status": "failed", "error": {"message": msg}}],
    }
    mocker.patch("requests.get", return_value=_R(200, body))
    assert ZernioStatusClient(cfg).get_status("zid")["errorMessage"] == msg


def test_status_permalink_from_nested_and_aliases(tmp_path, monkeypatch, mocker):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    body = {"post": {"state": "posted", "postUrl": "https://www.tiktok.com/@x/video/1"}}
    mocker.patch("requests.get", return_value=_R(200, body))
    assert ZernioStatusClient(cfg).get_status("zid") == {
        "status": "published",
        "publicUrl": "https://www.tiktok.com/@x/video/1",
    }


def test_status_permalink_from_platforms_array(tmp_path, monkeypatch, mocker):
    # Live v2 shape (2026-12-20): GET /posts/{id} answers the Post at the root; status + platformPostUrl per leg.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    url = "https://www.tiktok.com/@hrmnyco/video/7656936928327027969"
    vid = "7656936928327027969"
    body = {
        "id": "zid",
        "status": "published",
        "platforms": [
            {
                "platform": "tiktok",
                "status": "published",
                "platformPostId": vid,
                "platformPostUrl": url,
                "accountId": "acc_1",
                "username": "hrmnyco",
                "error": None,
            }
        ],
    }
    mocker.patch("requests.get", return_value=_R(200, body))
    assert ZernioStatusClient(cfg).get_status("zid") == {
        "status": "published",
        "publicUrl": url,
        "releaseId": vid,
        "tiktokUsername": "hrmnyco",
        "tiktokAccounts": [{"accountId": "acc_1", "username": "hrmnyco", "platformPostId": vid, "publishedAt": None}],
    }


def test_status_401_raises_autherror(tmp_path, monkeypatch, mocker):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    mocker.patch("requests.get", return_value=_R(401, {"k": "sk_secret"}))
    with pytest.raises(ZernioAuthError) as ei:
        ZernioStatusClient(cfg).get_status("zid")
    assert "sk_secret" not in str(ei.value)


def test_state_map_terminal_aliases():
    for s in ("published", "posted", "live", "complete", "completed", "success"):
        assert _ZERNIO_STATE_MAP[s] == "published"
    for s in ("failed", "error", "rejected", "cancelled"):
        assert _ZERNIO_STATE_MAP[s] == "failed"


# ---------------------------------------------------------------- single-backend dispatch ----
def test_default_list_posts_global_zernio_binds_zernio_client(tmp_path, monkeypatch):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    fetch = _default_list_posts(cfg, submission_ids=["zid"])
    assert fetch.__self__.__class__ is ZernioMetricsClient  # global=zernio -> Zernio metrics client


def test_default_get_status_global_zernio_binds_zernio_client(tmp_path, monkeypatch):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    poll = _default_get_status(cfg)
    assert poll.__self__.__class__ is ZernioStatusClient  # global=zernio -> Zernio status client (bound)


def test_metrics_client_a_null_metric_is_no_reading(tmp_path, monkeypatch, mocker):
    # Live v2 TikTok rows (2026-12-20) send `reposts` and `impressions` as null. A null is no reading: dropped
    # before mapping, so a null `reposts` can never stand in for (or zero) the real `shares`.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    row = _row("zid", metrics={"likes": 100, "views": 9000, "shares": 4, "reposts": None, "impressions": None})
    mocker.patch("requests.get", return_value=_R(200, _sweep(row)))
    rows = ZernioMetricsClient(cfg, keys=["zid"]).list_posts("30d")
    assert rows[0]["metrics"] == {"likes": 100.0, "views": 9000.0, "shares": 4.0}


def test_metrics_client_records_watch_data_but_never_a_zero_of_it(tmp_path, monkeypatch, mocker):
    # averageWatchTime is milliseconds and completionRate percent (GET /metrics/catalog, 2026-12-22). Zernio sends 0 for
    # both when the platform shares no watch data: every TikTok post read 0 that day, one with 241 views among them.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    silent = _row("silent", metrics={"views": 241, "averageWatchTime": 0, "completionRate": 0})
    watched = _row("watched", metrics={"views": 241, "averageWatchTime": 5200, "completionRate": 38.5})
    mocker.patch("requests.get", return_value=_R(200, _sweep(silent, watched)))
    rows = ZernioMetricsClient(cfg, keys=["silent", "watched"]).list_posts("30d")
    assert [r["metrics"] for r in rows] == [
        {"views": 241.0},
        {"views": 241.0, "averageWatchTime": 5200, "completionRate": 38.5},
    ]


# ---------------------------------------------------------------- per-post (mixed) dispatch ----
def _mixed_ledger(cfg):
    # IG via the global (zernio) + a TikTok account explicitly routed to zernio.
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    led = Ledger.load(cfg)
    # IG + TikTok in one pass — each routes through its channel's backend to the metrics reader.
    ig = _published("ig", "psid", account="ig", platform=Platform.instagram)
    ig = ig.model_copy(update={"public_url": "https://www.instagram.com/reel/AAA/"})
    led.add_post(ig)
    led.add_post(_published("tt", "zsid", account="tt", platform=Platform.tiktok))
    return led


def test_default_list_posts_mixed_routes_each_post_to_its_backend(tmp_path, monkeypatch, mocker):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = _mixed_ledger(cfg)
    spy = mocker.patch(
        "requests.get",
        return_value=_R(
            200,
            _sweep(
                _row("zsid", metrics={"saves": 40}),
                _row("psid", metrics={"reach": 500, "saves": 9}, platform="instagram"),
            ),
        ),
    )
    rows = _default_list_posts(cfg, posts=list(led.posts.values()))("30d")
    by_sub = {r["postSubmissionId"]: r["metrics"] for r in rows}
    assert by_sub["zsid"] == {"saves": 40.0}  # explicit route measured via Zernio
    assert by_sub["psid"]["reach"] == 500 and by_sub["psid"]["saves"] == 9  # IG post (global route) measured via Zernio
    assert spy.call_count == 1  # both routes share one sweep


def test_pull_metrics_mixed_backends_analyzes_both(tmp_path, monkeypatch, mocker):
    # ONE pull_metrics pass measures the IG post (global route) AND the TikTok post (explicit route) via Zernio.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = _mixed_ledger(cfg)
    mocker.patch(
        "requests.get",
        return_value=_R(
            200, _sweep(_row("zsid", metrics={"saves": 50}), _row("psid", metrics={"saves": 20}, platform="instagram"))
        ),
    )
    led = pull_metrics(led, cfg)
    assert led.posts["tt"].state is PostState.analyzed and led.posts["tt"].metrics["saves"] == 50.0
    assert led.posts["ig"].state is PostState.analyzed and led.posts["ig"].metrics["saves"] == 20.0


def test_default_get_status_routes_a_zernio_sid_to_the_per_post_poll(tmp_path, monkeypatch, mocker):
    # Zernio keeps the per-post poll: a TikTok post routed to zernio resolves via `_default_get_status`.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tt",
            parent_id="c",
            account="tt",
            account_id="z1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="zsid",
            public_url="dryrun://tt",
        )
    )
    tt_url = "https://www.tiktok.com/@tt/video/7"

    def by_url(url, **kw):
        if "oembed" in url:
            return _R(200, {"author_unique_id": "tt", "author_url": "https://www.tiktok.com/@tt"})
        if "zernio" in url:
            return _R(
                200,
                {
                    "id": "zsid",
                    "status": "published",
                    "platforms": [
                        {
                            "platform": "tiktok",
                            "status": "published",
                            "platformPostUrl": tt_url,
                            "accountId": "z1",
                            "username": "tt",
                        }
                    ],
                },
            )
        raise AssertionError(f"unexpected GET from the per-post poller: {url}")

    mocker.patch("requests.get", side_effect=by_url)
    led = reconcile_posts(led, cfg)  # TT via _default_get_status
    assert led.posts["tt"].state is PostState.published and led.posts["tt"].public_url == tt_url


def test_default_list_posts_corrupt_accounts_degrades_to_global(tmp_path, monkeypatch, mocker):
    # A corrupt accounts.json must NOT crash the metrics read (publish surfaces that error loudly) — degrade
    # to the global backend for every post, the pre-routing behavior.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text("{ this is not json")
    led = Ledger.load(cfg)
    led.add_post(_published("tt", "zsid"))
    mocker.patch("requests.get", return_value=_R(200, _sweep(_row("zsid", metrics={"saves": 1}))))
    rows = _default_list_posts(cfg, posts=list(led.posts.values()))("30d")  # global=zernio -> all routed to zernio
    assert rows == [{"postSubmissionId": "zsid", "metrics": {"saves": 1.0}, "_raw_labels": ["saves"]}]


# ================================================================ T8 — TikTok permalink live-verify ====
# A captured TikTok URL must be PROVEN a real live post for that handle (symmetric with IG's media_id) — else
# verify_tiktok_permalink is the bool gate (`not` the verdict). A matching oEmbed author still accepts.
# A 200 with no author is oembed_no_author and the bool stays False; tiktok_permalink_verdict is what
# reconcile will call once it can pass the analytics row. The getter is injected — tests never hit the network.


class _OE:
    # a tiny fake requests.Response for the oEmbed / analytics getter (mirrors _R but named for T8 clarity).
    def __init__(self, code, body):
        self.status_code = code
        self._b = body
        self.text = str(body)

    def json(self):
        if isinstance(self._b, Exception):
            raise self._b
        return self._b


def test_verify_tiktok_permalink_author_matches_accepted(tmp_path):
    # oEmbed author_unique_id == the post's handle (bare, no @) -> the URL is a real live post for that handle.
    cfg = Config(root=tmp_path)
    url = "https://www.tiktok.com/@mark/video/7300000000000000000"
    calls = {}

    def get(u, **kw):
        calls["url"] = u
        calls["params"] = kw.get("params")
        return _OE(
            200,
            {
                "author_unique_id": "mark",
                "author_name": "Mark",
                "author_url": "https://www.tiktok.com/@mark",
                "title": "clip",
            },
        )

    assert verify_tiktok_permalink(cfg, url, "mark", get=get) is True
    assert "tiktok.com/oembed" in calls["url"]  # hits the oEmbed endpoint
    assert (calls["params"] or {}).get("url") == url  # with the candidate url as the query


def test_verify_tiktok_permalink_author_mismatch_rejected(tmp_path):
    # oEmbed author != handle -> the URL belongs to a DIFFERENT account (Zernio handed back a wrong url).
    # REJECTED -> the post must NOT rest (T4 gate keeps it parked).
    cfg = Config(root=tmp_path)
    url = "https://www.tiktok.com/@someoneelse/video/7"

    def get(u, **kw):
        return _OE(200, {"author_unique_id": "someoneelse", "author_url": "https://www.tiktok.com/@someoneelse"})

    assert verify_tiktok_permalink(cfg, url, "mark", get=get) is False


def test_verify_tiktok_permalink_normalizes_at_and_case(tmp_path):
    # Handle is stored WITH @ (accounts.json) and can differ in case; oEmbed returns the bare lowercase
    # username. The compare normalizes both sides (strip @, lowercase) so @Mark == author_unique_id "mark".
    cfg = Config(root=tmp_path)
    url = "https://www.tiktok.com/@Mark/video/7"

    def get(u, **kw):
        return _OE(200, {"author_url": "https://www.tiktok.com/@mark"})  # only author_url present

    assert verify_tiktok_permalink(cfg, url, "@Mark", get=get) is True


def test_verify_tiktok_permalink_network_or_404_fails_closed(tmp_path):
    # oEmbed 404 (a dead/removed video) or a transport error is NOT proof the post is live -> fail CLOSED
    # (False), never accept an unverifiable URL.
    cfg = Config(root=tmp_path)
    url = "https://www.tiktok.com/@mark/video/7"
    assert verify_tiktok_permalink(cfg, url, "mark", get=lambda u, **kw: _OE(404, "gone")) is False
    import requests as _rq

    def boom(u, **kw):
        raise _rq.exceptions.ConnectionError("no route")

    assert verify_tiktok_permalink(cfg, url, "mark", get=boom) is False


def test_verify_tiktok_permalink_bad_url_fails_closed(tmp_path):
    # A non-https / empty candidate never even reaches oEmbed -> False (safe_public_url rejects it first).
    cfg = Config(root=tmp_path)
    called = []

    def get(u, **kw):
        called.append(u)
        return _OE(200, {"author_unique_id": "mark"})

    assert verify_tiktok_permalink(cfg, "not-a-url", "mark", get=get) is False
    assert verify_tiktok_permalink(cfg, None, "mark", get=get) is False
    assert called == []  # never hit the network for a malformed url


# ================================================================ zernio_reported_tiktok_username ====
# The Zernio status body (GET /posts/{id}) is authoritative for WHICH TikTok username a post went to:
# post.platforms[].accountId.username, keyed by accountId._id == the account's integration id (accounts.json
# integrations.tiktok == post.account_id). verify_tiktok_permalink must compare the LIVE oEmbed author to
# THIS Zernio-reported username, NOT our internal handle (@hrmny-blog posts to tiktok.com/@wahed_bared).
_LIVE_ZERNIO_TIKTOK_ROW = {
    "platform": "tiktok",
    "accountId": {"_id": "6a37ea985f7d1751ab2e7e92", "username": "wahed_bared", "displayName": "wahed_bared"},
    "platformSpecificData": {"__usernameSnapshot": "wahed_bared", "tiktokUsername": "wahed_bared"},
    "platformPostId": "7658622855357173009",
    "platformPostUrl": "https://www.tiktok.com/@wahed_bared/video/7658622855357173009",
    "status": "published",
}


@pytest.mark.parametrize(
    "integration_id",
    [
        # The real live shape: the tiktok row whose accountId._id == the post's integration id -> its username.
        pytest.param("6a37ea985f7d1751ab2e7e92", id="matches_integration_id"),
        # integration_id None + exactly one tiktok row: get_status has no post in scope to pass an id.
        pytest.param(None, id="sole_row_fallback_when_no_id"),
    ],
)
def test_zernio_reported_username(integration_id):
    body = {"post": {"platforms": [_LIVE_ZERNIO_TIKTOK_ROW]}}
    assert zernio_reported_tiktok_username(body, integration_id) == "wahed_bared"


def test_zernio_reported_username_picks_the_matching_row_among_many():
    # Two tiktok rows (two accounts on one post): the ONE whose _id matches wins — not the first row.
    other = {
        "platform": "tiktok",
        "accountId": {"_id": "OTHER_ID", "username": "someone_else"},
        "platformPostUrl": "https://www.tiktok.com/@someone_else/video/1",
        "status": "published",
    }
    body = {"post": {"platforms": [other, _LIVE_ZERNIO_TIKTOK_ROW]}}
    assert zernio_reported_tiktok_username(body, "6a37ea985f7d1751ab2e7e92") == "wahed_bared"
    assert zernio_reported_tiktok_username(body, "OTHER_ID") == "someone_else"


def test_zernio_reported_username_passed_id_never_falls_back_to_sole_row():
    # A passed integration id that matches no row must not bind the only TikTok row — that row can
    # belong to another account. Empty id is "passed" too.
    body = {"post": {"platforms": [_LIVE_ZERNIO_TIKTOK_ROW]}}
    assert zernio_reported_tiktok_username(body, "NON_MATCHING_ID") is None
    assert zernio_reported_tiktok_username(body, "") is None


def test_zernio_reported_username_fallback_keys():
    # accountId.username absent -> __usernameSnapshot -> tiktokUsername -> displayName, in that order.
    snap = {
        "platform": "tiktok",
        "accountId": {"_id": "X"},
        "platformSpecificData": {"__usernameSnapshot": "snap_user"},
    }
    assert zernio_reported_tiktok_username({"platforms": [snap]}, "X") == "snap_user"
    tk = {"platform": "tiktok", "accountId": {"_id": "X"}, "platformSpecificData": {"tiktokUsername": "tk_user"}}
    assert zernio_reported_tiktok_username({"platforms": [tk]}, "X") == "tk_user"
    disp = {"platform": "tiktok", "accountId": {"_id": "X", "displayName": "disp_user"}}
    assert zernio_reported_tiktok_username({"platforms": [disp]}, "X") == "disp_user"


def test_zernio_reported_username_none_when_absent_fails_closed():
    # No tiktok row / no username anywhere -> None (fail-closed: the caller must NOT accept the post).
    assert zernio_reported_tiktok_username({"post": {"platforms": []}}, "X") is None
    assert (
        zernio_reported_tiktok_username(
            {"post": {"platforms": [{"platform": "instagram", "accountId": {"_id": "X", "username": "ig"}}]}}, "X"
        )
        is None
    )
    assert zernio_reported_tiktok_username({}, "X") is None
    assert zernio_reported_tiktok_username(None, "X") is None
    # a tiktok row that carries NO username field at all (and >1 so the sole-row fallback can't fire) -> None
    r1 = {"platform": "tiktok", "accountId": {"_id": "A"}}
    r2 = {"platform": "tiktok", "accountId": {"_id": "B"}}
    assert zernio_reported_tiktok_username({"platforms": [r1, r2]}, "A") is None


def test_status_published_surfaces_reported_username(tmp_path, monkeypatch, mocker):
    # ZernioStatusClient.get_status carries the Zernio-reported tiktok username OUT to reconcile (so the
    # REST-gate verifies against it WITHOUT a second fetch). Additive: only present when derivable.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    body = {"post": {"platforms": [_LIVE_ZERNIO_TIKTOK_ROW]}}
    mocker.patch("requests.get", return_value=_R(200, body))
    out = ZernioStatusClient(cfg).get_status("zid")
    assert out["status"] == "published"
    assert out["publicUrl"] == "https://www.tiktok.com/@wahed_bared/video/7658622855357173009"
    assert out["tiktokUsername"] == "wahed_bared"  # the sole-tiktok-row username rides out
    assert out["tiktokAccounts"] == [
        {
            "accountId": "6a37ea985f7d1751ab2e7e92",
            "username": "wahed_bared",
            "platformPostId": "7658622855357173009",
            "publishedAt": None,
        }
    ]


# ================================================================ verify against REPORTED username ====
def test_verify_tiktok_permalink_matches_zernio_reported_username(tmp_path):
    # THE REAL DEFECT CASE: the live url oEmbed-authors to "wahed_bared"; the expected username (Zernio's
    # reported accountId.username) is "wahed_bared" -> CONFIRMED. The internal handle "hrmny-blog" is NEVER
    # what we compare against (that was the bug: it never equals the real tiktok username).
    cfg = Config(root=tmp_path)
    url = "https://www.tiktok.com/@wahed_bared/video/7658622855357173009"

    def get(u, **kw):
        return _OE(200, {"author_unique_id": "wahed_bared", "author_url": "https://www.tiktok.com/@wahed_bared"})

    assert verify_tiktok_permalink(cfg, url, "wahed_bared", get=get) is True
    # and proof it is NOT the internal handle being compared: hrmny-blog would fail against this same body
    assert verify_tiktok_permalink(cfg, url, "hrmny-blog", get=get) is False


def test_verify_tiktok_permalink_missing_expected_username_fails_closed(tmp_path):
    # No expected username (Zernio reported none) -> fail closed regardless of what oEmbed says.
    cfg = Config(root=tmp_path)
    url = "https://www.tiktok.com/@wahed_bared/video/7"

    def get(u, **kw):
        return _OE(200, {"author_unique_id": "wahed_bared"})

    assert verify_tiktok_permalink(cfg, url, None, get=get) is False
    assert verify_tiktok_permalink(cfg, url, "", get=get) is False
    assert tiktok_permalink_verdict(cfg, url, None, get=get) == "no_username"
    assert tiktok_permalink_verdict(cfg, url, "", get=get) == "no_username"


# Live oEmbed shape (2026-11-10): 200, no author_unique_id / author_url / author_name. embed_product_id
# is the video id; the same id under another @handle returns the same embed. html is only an iframe.
_VID = "7658622855357173009"
_NO_AUTHOR = {
    "embed_product_id": _VID,
    "embed_type": "video",
    "height": "739",
    "html": f'<iframe src="https://www.tiktok.com/player/v1/{_VID}"></iframe>',
    "provider_name": "TikTok",
    "provider_url": "https://www.tiktok.com",
    "type": "video",
    "version": "1.0",
    "width": "340",
}


def _analytics_row(account="acc1", vid=_VID):
    """GET /metrics/posts?postId= (v2): the publication's row. It carries the account and the video, no username."""
    return {
        "data": [
            {
                "postId": "zreal_1",
                "platform": "tiktok",
                "platformPostId": vid,
                "accountId": account,
                "syncStatus": "synced",
                "metrics": {"views": 10},
            }
        ],
        "pagination": {"nextCursor": None, "hasMore": False},
    }


def test_verdict_bad_url_no_username_transport_and_status(tmp_path):
    cfg = Config(root=tmp_path)
    url = f"https://www.tiktok.com/@backlikeineveeft/video/{_VID}"
    called = []

    def get(u, **kw):
        called.append(u)
        return _OE(200, _NO_AUTHOR)

    assert tiktok_permalink_verdict(cfg, "not-a-url", "backlikeineveeft", get=get) == "bad_url"
    assert tiktok_permalink_verdict(cfg, None, "backlikeineveeft", get=get) == "bad_url"
    assert called == []
    import requests as _rq

    def boom(u, **kw):
        raise _rq.exceptions.ConnectionError("x")

    assert tiktok_permalink_verdict(cfg, url, "backlikeineveeft", get=boom) == "oembed_transport"
    assert (
        tiktok_permalink_verdict(cfg, url, "backlikeineveeft", get=lambda u, **kw: _OE(404, "gone"))
        == "oembed_status:404"
    )
    assert (
        tiktok_permalink_verdict(cfg, url, "backlikeineveeft", get=lambda u, **kw: _OE(503, "x")) == "oembed_status:503"
    )
    assert (
        tiktok_permalink_verdict(cfg, url, "backlikeineveeft", get=lambda u, **kw: _OE(200, ValueError("bad")))
        == "oembed_transport"
    )


def test_verdict_no_author_stays_false_for_verify(tmp_path):
    # The live defect: oEmbed 200 names no author. The @handle in the URL is not proof. verify (current
    # callers) must stay False; the reason is oembed_no_author, not author_mismatch.
    cfg = Config(root=tmp_path)
    url = f"https://www.tiktok.com/@backlikeineveeft/video/{_VID}"

    def get(u, **kw):
        assert "oembed" in u
        return _OE(200, _NO_AUTHOR)

    assert tiktok_permalink_verdict(cfg, url, "backlikeineveeft", get=get) == "oembed_no_author"
    assert verify_tiktok_permalink(cfg, url, "backlikeineveeft", get=get) is False
    named = {**_NO_AUTHOR, "author_name": "backlikeineveeft"}  # display name is not a unique handle
    assert (
        tiktok_permalink_verdict(cfg, url, "backlikeineveeft", get=lambda u, **kw: _OE(200, named))
        == "oembed_no_author"
    )


def test_verdict_author_mismatch_not_overridden_by_analytics(tmp_path):
    cfg = Config(root=tmp_path)
    url = f"https://www.tiktok.com/@backlikeineveeft/video/{_VID}"
    body = {**_NO_AUTHOR, "author_unique_id": "someoneelse", "author_url": "https://www.tiktok.com/@someoneelse"}
    reason = tiktok_permalink_verdict(
        cfg,
        url,
        "backlikeineveeft",
        get=lambda u, **kw: _OE(200, body),
        account_id="acc1",
        analytics_body=_analytics_row(),
    )
    assert reason == "author_mismatch"
    assert verify_tiktok_permalink(cfg, url, "backlikeineveeft", get=lambda u, **kw: _OE(200, body)) is False


def test_verdict_video_id_mismatch(tmp_path):
    cfg = Config(root=tmp_path)
    url = f"https://www.tiktok.com/@backlikeineveeft/video/{_VID}"
    other = {**_NO_AUTHOR, "embed_product_id": "111", "author_unique_id": "backlikeineveeft"}
    assert (
        tiktok_permalink_verdict(cfg, url, "backlikeineveeft", get=lambda u, **kw: _OE(200, other))
        == "video_id_mismatch"
    )
    # URL and oEmbed agree; the analytics row for this account is a different video.
    assert (
        tiktok_permalink_verdict(
            cfg,
            url,
            "backlikeineveeft",
            get=lambda u, **kw: _OE(200, _NO_AUTHOR),
            account_id="acc1",
            analytics_body=_analytics_row(vid="999"),
        )
        == "video_id_mismatch"
    )


def test_verdict_analytics_row_proves_when_oembed_has_no_author(tmp_path):
    # Same video id under a different @handle still 200s with the same embed_product_id. Authorship is
    # the analytics row whose accountId._id == account_id and whose video id == embed_product_id.
    cfg = Config(root=tmp_path)
    url = f"https://www.tiktok.com/@notourhandle/video/{_VID}"
    calls = []

    def get(u, **kw):
        calls.append(u)
        assert "oembed" in u  # analytics_body is passed — no second fetch
        return _OE(200, {**_NO_AUTHOR, "embed_product_id": int(_VID)})

    assert (
        tiktok_permalink_verdict(
            cfg, url, "backlikeineveeft", get=get, account_id="acc1", analytics_body=_analytics_row()
        )
        == ""
    )
    assert calls and all("oembed" in u for u in calls)
    # A different account's row, or no analytics at all, is not proof. verify never receives analytics.
    assert (
        tiktok_permalink_verdict(
            cfg, url, "backlikeineveeft", get=get, account_id="other", analytics_body=_analytics_row()
        )
        == "oembed_no_author"
    )
    assert verify_tiktok_permalink(cfg, url, "backlikeineveeft", get=get) is False
    share = {"data": [{"platform": "tiktok", "platformPostUrl": url, "accountId": "acc1"}]}
    assert (
        tiktok_permalink_verdict(cfg, url, "backlikeineveeft", get=get, account_id="acc1", analytics_body=share) == ""
    )


def test_verdict_status_body_is_not_authorship(tmp_path):
    # Option B is forbidden: the GET /posts/{id} status row (platforms[], username, platformPostUrl)
    # does not prove authorship even when accountId and platformPostId match.
    cfg = Config(root=tmp_path)
    url = f"https://www.tiktok.com/@backlikeineveeft/video/{_VID}"
    status_body = {
        "id": "zreal_1",
        "status": "published",
        "platforms": [
            {
                "platform": "tiktok",
                "status": "published",
                "platformPostId": _VID,
                "platformPostUrl": url,
                "accountId": "acc1",
                "username": "backlikeineveeft",
            }
        ],
    }
    reason = tiktok_permalink_verdict(
        cfg,
        url,
        "backlikeineveeft",
        get=lambda u, **kw: _OE(200, _NO_AUTHOR),
        account_id="acc1",
        analytics_body=status_body,
    )
    assert reason == "oembed_no_author"


def test_verdict_fetches_analytics_by_submission_id(tmp_path, monkeypatch):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    url = f"https://www.tiktok.com/@backlikeineveeft/video/{_VID}"
    sid = "6ad620cfe0938a352f21ca22"

    def get(u, **kw):
        if "oembed" in u:
            return _OE(200, _NO_AUTHOR)
        assert u.endswith("/metrics/posts") and (kw.get("params") or {}).get("postId") == sid
        return _OE(200, _analytics_row())

    assert tiktok_permalink_verdict(cfg, url, "backlikeineveeft", get=get, account_id="acc1", submission_id=sid) == ""


def test_status_lists_each_tiktok_row_without_dropping_callers(tmp_path, monkeypatch, mocker):
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    row = {**_LIVE_ZERNIO_TIKTOK_ROW, "publishedAt": "2026-11-10T12:00:00Z"}
    other = {
        "platform": "tiktok",
        "accountId": {"_id": "OTHER", "username": "someone_else"},
        "platformPostId": 42,
        "publishedAt": "2026-11-09T00:00:00Z",
        "status": "published",
        "platformPostUrl": "https://www.tiktok.com/@someone_else/video/42",
    }
    ig = {"platform": "instagram", "accountId": {"_id": "IG", "username": "ig"}, "status": "published"}
    body = {"post": {"platforms": [row, ig, other]}}
    mocker.patch("requests.get", return_value=_R(200, body))
    out = ZernioStatusClient(cfg).get_status("zid")
    assert out["status"] == "published"
    assert out["publicUrl"] == row["platformPostUrl"]
    assert "tiktokUsername" not in out  # two TikTok rows, integration_id is None
    assert out["tiktokAccounts"] == [
        {
            "accountId": "6a37ea985f7d1751ab2e7e92",
            "username": "wahed_bared",
            "platformPostId": "7658622855357173009",
            "publishedAt": "2026-11-10T12:00:00Z",
        },
        {
            "accountId": "OTHER",
            "username": "someone_else",
            "platformPostId": "42",
            "publishedAt": "2026-11-09T00:00:00Z",
        },
    ]


# ================================================================ the FULL real case, end-to-end ====
def test_reconcile_tiktok_rests_when_oembed_author_equals_zernio_reported_username(tmp_path, monkeypatch, mocker):
    # THE EXACT BROKEN LIVE CASE, end-to-end: hrmny-blog (internal handle) posted to tiktok.com/@wahed_bared.
    # Zernio's status body reports accountId.username "wahed_bared" for the post's integration id; the live url
    # oEmbed-authors to "wahed_bared". They AGREE -> the post RESTS published. Before the fix this parked
    # because the oEmbed author ("wahed_bared") was compared to the internal handle ("hrmny-blog").
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    integ = "6a37ea985f7d1751ab2e7e92"
    led.add_post(
        Post(
            id="tt",
            parent_id="c",
            account="hrmny-blog",
            account_id=integ,
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="zreal_1",
        )
    )
    url = "https://www.tiktok.com/@wahed_bared/video/7658622855357173009"
    status_body = {"post": {"platforms": [_LIVE_ZERNIO_TIKTOK_ROW]}}

    def by_url(u, **kw):
        if "oembed" in u:  # the REST-gate live verify
            return _OE(200, {"author_unique_id": "wahed_bared", "author_url": "https://www.tiktok.com/@wahed_bared"})
        return _R(200, status_body)  # the GET /posts/{id} status body (carries the username)

    mocker.patch("requests.get", side_effect=by_url)
    led = reconcile_posts(led, cfg)  # real per-post dispatch (no injected get_status)
    p = led.posts["tt"]
    assert p.state is PostState.published and p.public_url == url  # oEmbed author == Zernio-reported username -> rests


def test_reconcile_tiktok_parks_when_oembed_author_mismatches_zernio_reported(tmp_path, monkeypatch, mocker):
    # A genuine mismatch: oEmbed says the live video's author is "wahed_bared" but Zernio reports the post went
    # to "someone_else" for this integration id -> REJECTED (parked). A real identity mismatch still fails closed.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    integ = "6a37ea985f7d1751ab2e7e92"
    led.add_post(
        Post(
            id="tt",
            parent_id="c",
            account="hrmny-blog",
            account_id=integ,
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="zreal_1",
        )
    )
    mismatched_row = {**_LIVE_ZERNIO_TIKTOK_ROW, "accountId": {"_id": integ, "username": "someone_else"}}

    def by_url(u, **kw):
        if "oembed" in u:
            return _OE(200, {"author_unique_id": "wahed_bared"})
        return _R(200, {"post": {"platforms": [mismatched_row]}})

    mocker.patch("requests.get", side_effect=by_url)
    led = reconcile_posts(led, cfg)
    p = led.posts["tt"]
    assert p.state is PostState.needs_reconcile  # oEmbed author != Zernio-reported username -> parked
    from fanops.reconcile import _UNVERIFIED_PREFIX

    assert (p.error_reason or "").startswith(_UNVERIFIED_PREFIX)


def test_reconcile_tiktok_parks_when_zernio_reports_no_username(tmp_path, monkeypatch, mocker):
    # Zernio's status body carries NO derivable username for the post's integration id (fail-closed input) ->
    # the REST-gate has nothing authoritative to compare against -> parked, never rested on an unproven shape.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tt",
            parent_id="c",
            account="hrmny-blog",
            account_id="INTEG_X",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id="zreal_1",
        )
    )
    url = "https://www.tiktok.com/@wahed_bared/video/7658622855357173009"
    # a tiktok row with a url but NO accountId/username at all, plus a decoy so the sole-row fallback can't fire
    row_no_user = {"platform": "tiktok", "platformPostUrl": url, "status": "published"}
    decoy = {"platform": "tiktok", "platformPostUrl": "https://www.tiktok.com/@x/video/2", "status": "published"}

    def by_url(u, **kw):
        if "oembed" in u:
            return _OE(200, {"author_unique_id": "wahed_bared"})
        return _R(200, {"post": {"platforms": [row_no_user, decoy]}})

    mocker.patch("requests.get", side_effect=by_url)
    led = reconcile_posts(led, cfg)
    p = led.posts["tt"]
    assert p.state is PostState.needs_reconcile  # no reported username -> fail-closed -> parked
    from fanops.reconcile import _UNVERIFIED_PREFIX

    assert (p.error_reason or "").startswith(_UNVERIFIED_PREFIX)


# ---- the verifier WIRED into the reconcile REST-gate (the T4<->T8 seam closes) --------------------------
def _tt_post(led, pid, sub, account="mark"):
    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account=account,
            account_id="z1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.needs_reconcile,
            submission_id=sub,
        )
    )


def test_reconcile_tiktok_rests_only_when_oembed_author_matches(tmp_path, monkeypatch, mocker):
    # END-TO-END: a TikTok post whose Zernio status is published + a url whose oEmbed author == the ZERNIO-REPORTED
    # tiktok username (surfaced in the status dict as tiktokUsername) RESTS published (the identity is live-verified).
    # The oEmbed getter is patched at the module level so the reconcile REST-gate's live verify runs against the
    # fake, no network. Zernio reports "mark" and the live oEmbed author is "mark" -> they agree.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tt_post(led, "tt", "zreal_1", account="mark")
    url = "https://www.tiktok.com/@mark/video/7"

    def oembed_get(u, **kw):
        return _OE(200, {"author_unique_id": "mark", "author_url": "https://www.tiktok.com/@mark"})

    mocker.patch("requests.get", side_effect=oembed_get)  # the oEmbed verify getter
    led = reconcile_posts(
        led, cfg, get_status=lambda sid: {"status": "published", "publicUrl": url, "tiktokUsername": "mark"}
    )
    p = led.posts["tt"]
    assert p.state is PostState.published and p.public_url == url  # live-verified -> rests


def test_reconcile_tiktok_stays_parked_when_oembed_author_mismatch(tmp_path, monkeypatch, mocker):
    # A url whose oEmbed author != the Zernio-reported username (Zernio reported the post went to "mark" but the
    # live url's author is "intruder" — a wrong/dead url) is REJECTED by the REST-gate -> the post STAYS parked
    # (needs_reconcile), never rests on an unverified url. FAIL CLOSED.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tt_post(led, "tt", "zreal_1", account="mark")
    url = "https://www.tiktok.com/@intruder/video/7"

    def oembed_get(u, **kw):
        return _OE(200, {"author_unique_id": "intruder"})

    mocker.patch("requests.get", side_effect=oembed_get)
    led = reconcile_posts(
        led, cfg, get_status=lambda sid: {"status": "published", "publicUrl": url, "tiktokUsername": "mark"}
    )
    p = led.posts["tt"]
    assert p.state is PostState.needs_reconcile  # author mismatch -> parked, not rested
    assert p.public_url == url  # operator still gets the captured link
    from fanops.reconcile import _UNVERIFIED_PREFIX

    assert (p.error_reason or "").startswith(_UNVERIFIED_PREFIX)


# ---- CONDITIONAL capture fallback: Zernio /metrics/posts body carries a permalink the status endpoint lacked --
def test_zernio_permalink_from_analytics_extracts_url(tmp_path, monkeypatch, mocker):
    # If ZernioStatusClient returns no url, the /metrics/posts?postId= row may still carry one (`platformPostUrl`,
    # a field the metrics mapper drops). zernio_permalink_from_analytics fetches it and extracts the permalink.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    url = "https://www.tiktok.com/@mark/video/7656936928327027969"

    def get(u, **kw):
        assert u.endswith("/metrics/posts") and (kw.get("params") or {}).get("postId") == "zid"
        return _OE(
            200, {"data": [{"postId": "zid", "platform": "tiktok", "platformPostUrl": url, "metrics": {"views": 9000}}]}
        )

    assert zernio_permalink_from_analytics(cfg, "zid", get=get) == url


def test_zernio_permalink_from_analytics_none_when_absent(tmp_path, monkeypatch):
    # No url-shaped field anywhere in the analytics body -> None (the fallback yields nothing; the post stays
    # parked and surfaced, never silently stuck).
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)

    def get(u, **kw):
        return _OE(200, {"data": [{"postId": "zid", "platform": "tiktok", "metrics": {"views": 9000}}]})

    assert zernio_permalink_from_analytics(cfg, "zid", get=get) is None


def test_zernio_permalink_from_analytics_fails_soft(tmp_path, monkeypatch):
    # A 5xx / transport error on the analytics fetch returns None (soft) — the fallback is best-effort; the
    # post simply stays parked, never crashes the reconcile pass.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    import requests as _rq

    def boom(u, **kw):
        raise _rq.exceptions.ConnectionError("down")

    assert zernio_permalink_from_analytics(cfg, "zid", get=boom) is None
    assert zernio_permalink_from_analytics(cfg, "zid", get=lambda u, **kw: _OE(503, "x")) is None


def test_tiktok_analytics_fallback_unparks_after_oembed_verify(tmp_path, monkeypatch, mocker):
    # CONDITIONAL end-to-end: Zernio status is published but gives NO url; the /metrics/posts row carries the
    # permalink, and the status leg the reported tiktok username (v2 metric rows carry none); the url is
    # oEmbed-verified against that reported username THEN accepted -> the post UN-PARKS to published. account_id
    # "z1" (from _tt_post) keys the tiktokAccounts match; oEmbed author "mark" == reported "mark".
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tt_post(led, "tt", "zreal_1", account="mark")
    url = "https://www.tiktok.com/@mark/video/7656936928327027969"

    def by_url(u, **kw):
        if u.endswith("/metrics/posts"):
            return _OE(
                200, {"data": [{"postId": "zreal_1", "platform": "tiktok", "platformPostUrl": url, "accountId": "z1"}]}
            )  # the url
        if "oembed" in u:
            return _OE(200, {"author_unique_id": "mark", "author_url": "https://www.tiktok.com/@mark"})
        raise AssertionError(f"unexpected GET {u}")

    mocker.patch("requests.get", side_effect=by_url)
    # status endpoint (the get_status seam) reports published-with-no-url — the R1 park would fire, but the
    # analytics fallback back-fills a verified url + username so the post reaches a REAL terminal state.
    led = reconcile_posts(
        led,
        cfg,
        get_status=lambda sid: {
            "status": "published",
            "publicUrl": None,
            "tiktokAccounts": [{"accountId": "z1", "username": "mark"}],
        },
    )
    p = led.posts["tt"]
    assert p.state is PostState.published and p.public_url == url  # analytics-backfilled + oEmbed-verified -> rests


def test_tiktok_analytics_fallback_still_parks_when_unverifiable(tmp_path, monkeypatch, mocker):
    # If neither the status endpoint nor the /metrics/posts body yields a verifiable url, the post STAYS parked
    # (needs_reconcile) AND carries a clear surfaced reason — never silently stuck forever.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tt_post(led, "tt", "zreal_1", account="mark")

    def by_url(u, **kw):
        if u.endswith("/metrics/posts"):
            return _OE(
                200, {"data": [{"postId": "zreal_1", "platform": "tiktok", "metrics": {"views": 9000}}]}
            )  # no url
        raise AssertionError(f"unexpected GET {u}")  # oEmbed never reached (no url to verify)

    mocker.patch("requests.get", side_effect=by_url)
    led = reconcile_posts(led, cfg, get_status=lambda sid: {"status": "published", "publicUrl": None})
    p = led.posts["tt"]
    assert p.state is PostState.needs_reconcile  # no verifiable url anywhere -> parked
    assert (p.error_reason or "").strip()  # a surfaced reason, never silent


def _park_reasons(cfg):
    if not cfg.log_path.exists():
        return []
    recs = [json.loads(ln) for ln in cfg.log_path.read_text().splitlines() if ln.strip()]
    return [r.get("reason") for r in recs if r.get("outcome") == "unverified_identity_parked"]


def test_capture_publish_fields_username_is_this_accounts_row():
    # Multi-row get_status omits tiktokUsername. The row whose accountId == post.account_id is the username.
    post = Post(
        id="tt",
        parent_id="c",
        account="mark",
        account_id="acc-ours",
        platform=Platform.tiktok,
        caption="x",
        state=PostState.needs_reconcile,
        submission_id="zreal_1",
    )
    url = f"https://www.tiktok.com/@backlikeineveeft/video/{_VID}"
    info = {
        "status": "published",
        "publicUrl": url,
        "tiktokAccounts": [
            {"accountId": "acc-other", "username": "someone_else"},
            {"accountId": "acc-ours", "username": "backlikeineveeft"},
        ],
    }
    assert _capture_publish_fields(info, post)[1] == "backlikeineveeft"
    missed = {
        **info,
        "tiktokUsername": "someone_else",
        "tiktokAccounts": [{"accountId": "acc-other", "username": "someone_else"}],
    }
    assert _capture_publish_fields(missed, post)[1] is None  # do not borrow the other account
    sole = {"status": "published", "publicUrl": url, "tiktokUsername": "mark"}
    assert _capture_publish_fields(sole, post)[1] == "mark"  # no accounts list: sole-row key
    blank_id = {
        "status": "published",
        "publicUrl": url,
        "tiktokUsername": "tt",
        "tiktokAccounts": [{"accountId": None, "username": "tt"}],
    }
    assert _capture_publish_fields(blank_id, post)[1] == "tt"  # no accountId is not another account


def test_tiktok_url_confirmed_proven_iff_verdict_empty(tmp_path, monkeypatch):
    # '' promotes. oembed_no_author does not, and the park log names that reason. Analytics is fetched
    # by submission id — a status-shaped body returned from that GET is not proof, and is not passed in.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    post = Post(
        id="tt",
        parent_id="c",
        account="mark",
        account_id="z1",
        platform=Platform.tiktok,
        caption="x",
        state=PostState.needs_reconcile,
        submission_id="zreal_1",
    )
    url = f"https://www.tiktok.com/@backlikeineveeft/video/{_VID}"
    calls = []

    def author_get(u, **kw):
        calls.append(u)
        return _OE(
            200,
            {
                **_NO_AUTHOR,
                "author_unique_id": "backlikeineveeft",
                "author_url": "https://www.tiktok.com/@backlikeineveeft",
            },
        )

    assert _tiktok_url_confirmed(cfg, post, url, "zreal_1", "backlikeineveeft", get=author_get) is True
    assert calls and all("oembed" in u for u in calls) and "oembed_no_author" not in _park_reasons(cfg)

    calls.clear()
    status_body = {
        "id": "zreal_1",
        "status": "published",
        "platforms": [
            {
                "platform": "tiktok",
                "status": "published",
                "platformPostId": _VID,
                "platformPostUrl": url,
                "accountId": "z1",
                "username": "backlikeineveeft",
            }
        ],
    }

    def no_author_get(u, **kw):
        calls.append(u)
        if "oembed" in u:
            return _OE(200, _NO_AUTHOR)
        assert u.endswith("/metrics/posts") and (kw.get("params") or {}).get("postId") == "zreal_1"
        return _OE(200, status_body)  # status shape is not an analytics proof

    assert _tiktok_url_confirmed(cfg, post, url, "zreal_1", "backlikeineveeft", get=no_author_get) is False
    assert any(u.endswith("/metrics/posts") for u in calls)
    assert "oembed_no_author" in _park_reasons(cfg)

    calls.clear()

    def proven_get(u, **kw):
        calls.append(u)
        if "oembed" in u:
            return _OE(200, _NO_AUTHOR)
        assert u.endswith("/metrics/posts") and (kw.get("params") or {}).get("postId") == "zreal_1"
        return _OE(200, _analytics_row(account="z1"))

    assert _tiktok_url_confirmed(cfg, post, url, "zreal_1", "backlikeineveeft", get=proven_get) is True
    assert any(u.endswith("/metrics/posts") for u in calls)


def test_reconcile_parks_missing_author_and_rests_when_analytics_proves(tmp_path, monkeypatch, mocker):
    # Inline reconcile_posts: tiktokAccounts supplies the username. No oEmbed author parks with the
    # reason logged. The same shape rests published only when GET /metrics/posts?postId= proves the video.
    _zenv(monkeypatch)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _tt_post(led, "tt", "zreal_1", account="mark")
    url = f"https://www.tiktok.com/@backlikeineveeft/video/{_VID}"
    status = {
        "status": "published",
        "publicUrl": url,
        "tiktokAccounts": [
            {"accountId": "other", "username": "someone_else"},
            {"accountId": "z1", "username": "backlikeineveeft"},
        ],
    }
    calls = []

    def parked_get(u, **kw):
        calls.append(u)
        if "oembed" in u:
            return _OE(200, _NO_AUTHOR)
        return _OE(
            200, {"id": "zreal_1", "platforms": [{"platform": "tiktok", "platformPostId": _VID}]}
        )  # status-shaped

    mocker.patch("requests.get", side_effect=parked_get)
    led = reconcile_posts(led, cfg, get_status=lambda sid: status)
    p = led.posts["tt"]
    assert p.state is PostState.needs_reconcile
    assert "oembed_no_author" in _park_reasons(cfg)
    assert any(str(u).endswith("/metrics/posts") for u in calls)

    calls.clear()
    led2 = Ledger.load(cfg)
    _tt_post(led2, "tt", "zreal_1", account="mark")

    def proven_get(u, **kw):
        calls.append(u)
        if "oembed" in u:
            return _OE(200, _NO_AUTHOR)
        assert (kw.get("params") or {}).get("postId") == "zreal_1"
        return _OE(200, _analytics_row(account="z1"))

    mocker.patch("requests.get", side_effect=proven_get)
    led2 = reconcile_posts(led2, cfg, get_status=lambda sid: status)
    assert led2.posts["tt"].state is PostState.published
    assert led2.posts["tt"].public_url == url
    assert any(str(u).endswith("/metrics/posts") for u in calls)
