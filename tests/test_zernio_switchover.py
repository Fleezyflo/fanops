"""Zernio switchover (docs/design/zernio-switchover.md): Zernio publishes Instagram Reels and YouTube Shorts as well as
TikTok, records the platform's own post id, and never files an Instagram publish it could not confirm as failed.
All offline (mocked requests); the field names are Zernio's API v2 contract (OpenAPI 2.20261219.172856), the read
shapes also seen live with read-only calls on 2026-12-20."""

from tag_line_fakes import TAGS, qualify

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.post.metrics.zernio_read import ZernioStatusClient, _zernio_platform_post_id
from fanops.post.zernio import ZernioPoster, build_zernio_payload

_MEDIA = ["https://media.zernio.com/x.mp4"]


class _R:
    def __init__(self, code, body):
        self.status_code = code
        self._b = body
        self.text = str(body)

    def json(self):
        return self._b


def _cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    monkeypatch.delenv("ZERNIO_API_URL", raising=False)
    return Config(root=tmp_path)


def _ledger_with(cfg, platform, *, hook="watch the switch at 0:07"):
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            hook=hook,
            state=MomentState.clipped,
        )
    )
    led.add_clip(Clip(id="c1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="acc_1",
            platform=platform,
            caption="the bar lands",
            state=PostState.submitting,
            created_at="2026-12-19T13:31:00Z",
            media_urls=list(_MEDIA),
            scheduled_time="2099-01-01T00:00:00Z",
        )
    )
    return led


# ---- payloads ----
def test_instagram_payload_is_a_plain_reel():
    """A single video publishes as a Reel and shares to the feed by default; the tags ride in `content`."""
    p = build_zernio_payload(
        account_id="acc_ig",
        platform="instagram",
        content="the bar lands\n#a #b #c",
        media_urls=_MEDIA,
        scheduled_time=None,
    )
    assert p == {
        "content": "the bar lands\n#a #b #c",
        "publishNow": True,
        "platforms": [{"platform": "instagram", "accountId": "acc_ig"}],
        "mediaItems": [{"type": "video", "url": _MEDIA[0]}],
    }


def test_youtube_payload_carries_title_visibility_audience_and_tags():
    p = build_zernio_payload(
        account_id="acc_yt",
        platform="youtube",
        content="#a #b #a\nthe bar lands",
        media_urls=_MEDIA,
        scheduled_time=None,
        title="x" * 140,
        tags=["#a", "#b", "#a", " "],
    )
    assert p["platforms"] == [
        {
            "platform": "youtube",
            "accountId": "acc_yt",
            "platformOptions": {"title": "x" * 100, "visibility": "public", "madeForKids": False, "tags": ["a", "b"]},
        }
    ]  # '#' stripped, duplicates and blanks dropped
    assert "tags" not in p  # v2 reads root `tags` as Zernio's own labels
    assert p["content"] == "#a #b #a\nthe bar lands"  # the description, tags first
    blank = build_zernio_payload(
        account_id="acc_yt", platform="youtube", content="c", media_urls=_MEDIA, scheduled_time=None, title="  "
    )
    opts = blank["platforms"][0]["platformOptions"]
    assert opts["title"] == "New clip" and "tags" not in opts and "tags" not in blank


def test_youtube_publish_sends_the_hook_as_title_and_the_three_tags(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    led = _ledger_with(cfg, Platform.youtube)
    qualify(cfg, led, led.posts["p1"])
    cap = {}
    mocker.patch(
        "fanops.post.zernio.requests.post",
        side_effect=lambda *a, **kw: cap.update(json=kw.get("json")) or _R(202, {"id": "z_1"}),
    )
    ZernioPoster(cfg).publish(led, "p1")
    plat = cap["json"]["platforms"][0]
    assert plat["platformOptions"]["title"] == "watch the switch at 0:07"
    assert plat["platformOptions"]["tags"] == [t.lstrip("#") for t in TAGS] and "tags" not in cap["json"]
    assert cap["json"]["content"].startswith(" ".join(TAGS))


def test_publish_records_the_platform_post_id_a_create_body_carries(tmp_path, monkeypatch, mocker):
    """Zernio's create body can carry the live permalink and the platform's own id at once; the post is then
    promoted without a reconcile pass, so the id must be kept here (and survive the publish finalize)."""
    from fanops.post import run

    cfg = _cfg(tmp_path, monkeypatch)
    led = _ledger_with(cfg, Platform.instagram)
    body = {
        "id": "z_2",
        "status": "published",
        "platforms": [
            {
                "platform": "instagram",
                "status": "published",
                "platformPostId": "18073328816754628",
                "platformPostUrl": "https://www.instagram.com/reel/Ddg8MNAjhJm/",
            }
        ],
    }
    mocker.patch("fanops.post.zernio.requests.post", return_value=_R(201, body))
    post = ZernioPoster(cfg).publish(led, "p1").posts["p1"]
    assert post.media_id == "18073328816754628"
    assert post.public_url == "https://www.instagram.com/reel/Ddg8MNAjhJm/"
    assert "media_id" in run._NET_POST_FIELDS


# ---- status / reconcile ----
def test_status_reports_the_platform_post_id_of_a_published_post(tmp_path, monkeypatch, mocker):
    cfg = _cfg(tmp_path, monkeypatch)
    url = "https://www.youtube.com/watch?v=abc123XYZ09"
    mocker.patch(
        "requests.get",
        return_value=_R(
            200,
            {
                "id": "zid",
                "status": "published",
                "platforms": [
                    {
                        "platform": "youtube",
                        "status": "published",
                        "platformPostId": "abc123XYZ09",
                        "platformPostUrl": url,
                    }
                ],
            },
        ),
    )
    assert ZernioStatusClient(cfg).get_status("zid") == {
        "status": "published",
        "publicUrl": url,
        "releaseId": "abc123XYZ09",
    }
    assert _zernio_platform_post_id({"platforms": [{"platformPostId": 42}]}) == "42"
    assert _zernio_platform_post_id({"platforms": [{"platformPostId": True}]}) is None


def test_an_instagram_publish_zernio_could_not_confirm_stays_pending(tmp_path, monkeypatch, mocker):
    """NEGATIVE CONTROL. Zernio re-sends an Instagram publish it could not confirm (30 min, 2 h, 6 h). Read as
    `failed`, the post would turn re-queueable and could post twice; it stays parked until Zernio resolves it."""
    cfg = _cfg(tmp_path, monkeypatch)
    msg = "Instagram did not confirm the publish within the timeout; retrying."
    mocker.patch(
        "requests.get",
        return_value=_R(
            200,
            {
                "id": "zid",
                "status": "failed",
                "platforms": [{"platform": "instagram", "status": "failed", "error": {"message": msg}}],
            },
        ),
    )
    assert ZernioStatusClient(cfg).get_status("zid") == {"status": "scheduled"}
    mocker.patch(
        "requests.get",
        return_value=_R(
            200,
            {
                "id": "zid",
                "status": "failed",
                "platforms": [
                    {"platform": "instagram", "status": "failed", "error": {"message": "Media type not supported."}}
                ],
            },
        ),
    )
    assert ZernioStatusClient(cfg).get_status("zid")["status"] == "failed"


def test_reconcile_keeps_the_youtube_video_id_and_the_instagram_media_id(tmp_path, monkeypatch):
    """The platform's own id lands in Post.media_id at promotion for Instagram and YouTube: Zernio reads a post's
    stats by that id whoever published it. (TikTok keeps its Zernio id; its promotion is its own oEmbed proof.)"""
    from fanops.reconcile import reconcile_posts

    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    for platform, rid, url in (
        (Platform.youtube, "abc123XYZ09", "https://www.youtube.com/watch?v=abc123XYZ09"),
        (Platform.instagram, "18073328816754628", "https://www.instagram.com/reel/Ddg8MNAjhJm/"),
    ):
        cfg = Config(root=tmp_path / platform.value)
        led = Ledger.load(cfg)
        led.add_post(
            Post(
                id="p1",
                parent_id="c1",
                account="a",
                account_id="acc_1",
                platform=platform,
                caption="c",
                state=PostState.needs_reconcile,
                submission_id="6a81de3c8179e4b45858390a",
                created_at="2026-12-19T13:31:00Z",
            )
        )
        led = reconcile_posts(
            led, cfg, get_status=lambda _sid, u=url, r=rid: {"status": "published", "publicUrl": u, "releaseId": r}
        )
        post = led.posts["p1"]
        assert post.state is PostState.published and post.media_id == rid and post.public_url == url


# ---- stats ----
def test_an_instagram_reel_published_before_zernio_reads_its_stats_from_zernio_by_media_id(
    tmp_path, monkeypatch, mocker
):
    """Once an Instagram channel routes to Zernio, its reels the retired backend published (that backend's
    submission id, no Zernio post id) are read from Zernio's analytics by Post.media_id, the platform's own id:
    one sweep, every post."""
    from fanops.accounts import add_account, set_backend, write_integration
    from fanops.track import pull_metrics

    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path)
    add_account(cfg, "@perca.late", [Platform.instagram], status="active")
    write_integration(cfg, "perca.late", "instagram", "zacc_ig")
    set_backend(cfg, "perca.late", "instagram", "zernio")
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="old",
            parent_id="c",
            account="perca.late",
            account_id="old_ch",
            platform=Platform.instagram,
            caption="c",
            state=PostState.published,
            submission_id="cmtj8awio0000p8i8t1np9728",
            media_id="18073328816754628",
            published_at="2026-08-01T10:00:00Z",
            public_url="https://www.instagram.com/reel/Ddg8MNAjhJm/",
        )
    )
    sweep = {
        "data": [
            {
                "postId": None,
                "platform": "instagram",
                "syncStatus": "synced",
                "platformPostId": "18073328816754628",
                "metrics": {"reach": 700, "saves": 12, "likes": 40},
            }
        ],
        "pagination": {"nextCursor": None, "hasMore": False},
        "meta": {},
    }
    spy = mocker.patch("requests.get", return_value=_R(200, sweep))
    led = pull_metrics(led, cfg)
    assert spy.call_count == 1 and spy.call_args[1]["params"]["fromDate"] == "2026-08-01"
    post = led.posts["old"]
    assert post.state is PostState.analyzed
    assert (post.metrics["reach"], post.metrics["saves"], post.metrics["likes"]) == (700.0, 12.0, 40.0)


def test_a_metric_name_beats_its_alias_whatever_the_order():
    """NEGATIVE CONTROL. Zernio v1 sends `shares` and `reposts` side by side, and `reposts` maps to shares. Read in
    order, a `reposts: 0` after `shares: 4` zeroed the post's shares, a primary lift signal."""
    from fanops.post.metrics.zernio_read import _map_zernio_analytics

    assert _map_zernio_analytics({"shares": 4, "reposts": 0, "impressions": 9, "reach": 5}) == {
        "shares": 4.0,
        "reach": 5.0,
    }
    assert _map_zernio_analytics({"reposts": 0, "shares": 4}) == {"shares": 4.0}
    assert _map_zernio_analytics({"reposts": 3}) == {"shares": 3.0}  # an alias alone still counts
    assert _map_zernio_analytics([{"label": "Shares", "value": 4}, {"label": "reposts", "value": 0}]) == {"shares": 4.0}


def test_go_live_names_a_zernio_account_by_its_username_and_reads_its_followers(tmp_path, monkeypatch, mocker):
    """v2 accounts carry `username` (the handle Go-Live matches against accounts.json) and `displayName`; there is
    no `name`. Follower counts ride the same list, only for accounts that have one."""
    from fanops.post.zernio import ZernioAccount, zernio_account_followers, zernio_list_accounts

    cfg = _cfg(tmp_path, monkeypatch)
    body = {
        "data": [
            {
                "id": "z1",
                "platform": "instagram",
                "username": "perca.late",
                "displayName": "Perca Late",
                "followersCount": 1234,
            },
            {"id": "z2", "platform": "youtube", "displayName": "Moh Flow", "followersCount": True},
            {"id": "z3", "platform": "tiktok"},
        ],
        "pagination": {"nextCursor": None, "hasMore": False},
    }
    mocker.patch("fanops.post.zernio.requests.get", return_value=_R(200, body))
    assert zernio_list_accounts(cfg) == [
        ZernioAccount("z1", "perca.late", "instagram"),
        ZernioAccount("z2", "Moh Flow", "youtube"),
        ZernioAccount("z3", "tiktok", "tiktok"),
    ]
    assert zernio_account_followers(cfg) == {"z1": 1234}
