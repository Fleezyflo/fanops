# tests/test_youtube_publish.py — YouTube Shorts via Zernio.
# Three contracts: (1) youtube renders 9:16 Shorts geometry (not 16:9 long-form); (2) the Zernio
# YouTube post carries platforms[].platformOptions — title (the per-account hook, fallback artist_name), the
# `visibility` and the three tags (v2 reads root `tags` as Zernio's own labels), with NO post_type; (3) a
# non-youtube post carries
# none of it (the firewall). The post `content` (caption) becomes the YouTube DESCRIPTION; the title is the
# burned hook. The payload builder's own shape is tests/test_zernio_switchover.py's.
from tag_line_fakes import TAGS, line, qualify

import fanops.config as cfgmod
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    PLATFORM_ASPECT,
    PLATFORM_MAX_SECONDS,
    Clip,
    ClipState,
    Fmt,
    Moment,
    MomentState,
    Platform,
    Post,
    Source,
)
from fanops.post.zernio import ZernioPoster


def _yt_post(**kw):
    # Zernio's YouTube payload has no post_type; mint leaves None. Explicit post_type="post" here is still
    # valid (the builder ignores it). created_at: Zernio refuses to POST without it (its Idempotency-Key).
    base = {
        "id": "p1",
        "parent_id": "clip_1",
        "account": "a",
        "account_id": "yt_intg",
        "platform": Platform.youtube,
        "caption": "full description here",
        "created_at": "2026-06-01T00:00:00Z",
        "post_type": "post",
        "media_urls": ["https://media.zernio.com/m/m.mp4"],
    }
    base.update(kw)
    return Post(**base)


class _R:
    def __init__(self, code, body=None, text=""):
        self.status_code = code
        self._b = {} if body is None else body
        self.text = text

    def json(self):
        return self._b


def _mock_post_ok(mocker):
    cap = {}

    def fake_post(url, headers=None, json=None, timeout=None, **kw):
        cap["json"] = json
        return _R(202, {"id": "sub1", "status": "publishing"})

    mocker.patch("requests.post", side_effect=fake_post)
    return cap


# ---- (1) geometry: YouTube is a 9:16 Short, not 16:9 long-form ----
def test_youtube_renders_vertical_short():
    assert PLATFORM_ASPECT[Platform.youtube] is Fmt.r9x16  # 9:16 -> YouTube auto-classifies as a Short
    assert PLATFORM_MAX_SECONDS[Platform.youtube] == 180  # Shorts ceiling (was 60 long-form)


# ---- backend gate: a provider-less youtube channel may bridge to the zernio global ----
def test_zernio_backend_admits_youtube():
    assert "youtube" in cfgmod._BACKEND_PLATFORMS["zernio"]
    assert "instagram" in cfgmod._BACKEND_PLATFORMS["zernio"]  # unchanged


# ---- publish: title sourced from the per-account hook, fallback to artist_name ----
def _yt_lineage(led, *, hook=None):
    led.add_source(Source(id="src_1", source_path="/s.mp4"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            state=MomentState.clipped,
            hook=hook,
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", aspect=Fmt.r9x16, state=ClipState.rendered))


def test_publish_youtube_title_from_moment_hook(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _yt_lineage(led, hook="they slept on me")
    led.add_post(_yt_post(hashtags=["#wave", "alt"]))
    qualify(cfg, led, led.posts["p1"])
    cap = _mock_post_ok(mocker)
    ZernioPoster(cfg).publish(led, "p1")
    s = cap["json"]["platforms"][0]["platformOptions"]
    assert cap["json"]["platforms"][0]["platform"] == "youtube"
    assert s["title"] == "they slept on me" and s["visibility"] == "public"
    content = cap["json"]["content"]
    assert content == line() + "\nfull description here"  # U3: the three first, then the caption -> description
    assert s["tags"] == [t[1:] for t in TAGS] and "tags" not in cap["json"]


def test_publish_youtube_title_falls_back_to_artist(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    monkeypatch.setenv("FANOPS_ARTIST_NAME", "Moh Flow")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _yt_lineage(led, hook=None)
    led.add_post(_yt_post())  # no hook -> floor
    cap = _mock_post_ok(mocker)
    ZernioPoster(cfg).publish(led, "p1")
    assert cap["json"]["platforms"][0]["platformOptions"]["title"] == "Moh Flow"


def test_youtube_undeclared_post_type_still_publishes(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _yt_lineage(led, hook="hook line")
    led.add_post(_yt_post(post_type=None))
    cap = _mock_post_ok(mocker)
    ZernioPoster(cfg).publish(led, "p1")
    assert cap.get("json"), "undeclared YouTube must still POST"
    plat = cap["json"]["platforms"][0]
    assert plat["platform"] == "youtube"
    assert "post_type" not in plat["platformOptions"]


def test_publish_instagram_still_stub(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _yt_lineage(led, hook=None)
    led.add_post(_yt_post(id="p2", platform=Platform.instagram, account_id="ig1"))
    cap = _mock_post_ok(mocker)
    ZernioPoster(cfg).publish(led, "p2")
    assert cap["json"]["platforms"] == [{"platform": "instagram", "accountId": "ig1"}]  # no YouTube title leak
    assert "tags" not in cap["json"]


def test_youtube_ships_the_tag_line_first_and_in_tags(tmp_path, monkeypatch, mocker):
    import json

    from fanops.source_tags_sidecar import source_tag_locks_path

    monkeypatch.setenv("ZERNIO_API_KEY", "k")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _yt_lineage(led, hook="they slept on me")
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "src_1": {
                    "pile": ["#wave", "#alt"],
                    "lock": ["#wave", "#alt"],
                    "researched_at": "2026-08-17T00:00:00Z",
                },
            }
        )
    )
    led.add_post(_yt_post(hashtags=["#wave", "#alt"]))
    qualify(cfg, led, led.posts["p1"])
    cap = _mock_post_ok(mocker)
    ZernioPoster(cfg).publish(led, "p1")
    body = cap["json"]
    assert body["content"] == line() + "\nfull description here"  # the three first, never the lock's
    assert "#wave" not in body["content"]
    assert body["platforms"][0]["platformOptions"]["tags"] == [t[1:] for t in TAGS] and "tags" not in body
    assert led.posts["p1"].caption == "full description here"
