from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState
from fanops.post.media import ensure_clip_media

LIVE = {"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "sk_test"}


class _R:
    def __init__(s, code, body=None, text=""):
        s.status_code = code
        s._b = body if body is not None else {}
        s.text = text

    def json(s):
        return s._b


def test_ensure_clip_media_uploads_once(tmp_path, mocker):
    # FIX F44: two calls off one clip -> ONE Zernio upload (slot + signed PUT + complete); the URL is cached on the clip
    # and survives Ledger.save/load. Mock only the HTTP edge (requests.post / requests.put), not get_media_uploader.
    cfg = Config(tmp_path, env=LIVE)
    led = Ledger.load(cfg)
    f = cfg.clips / "clip_1.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    led.add_clip(Clip(id="clip_1", parent_id="m", path=str(f), state=ClipState.queued))
    public = "https://media.zernio.com/m/1752_abc_clip_1.mp4"
    posts, puts = [], []

    def _post(url, **kw):
        posts.append(url)
        return _R(200, {"id": "up_1", "uploadUrl": "https://signed.example/u", "url": public})

    def _put(url, **kw):
        puts.append(url)
        return _R(200, {})

    cfg.host.http.post = mocker.Mock(side_effect=_post)
    cfg.host.http.put = mocker.Mock(side_effect=_put)
    u1 = ensure_clip_media(led, cfg, "clip_1", "zernio")
    led.save()
    u2 = ensure_clip_media(Ledger.load(cfg), cfg, "clip_1", "zernio")
    assert u1 == u2 == public
    assert len(posts) == 2 and posts[0].endswith("/media/uploads") and posts[1].endswith("/media/uploads/up_1/complete")
    assert puts == ["https://signed.example/u"]
    assert Ledger.load(cfg).clips["clip_1"].media_url == u1


def test_media_cache_hit_zernio_temp_not_reused():
    from fanops.post.media import _media_cache_hit

    assert _media_cache_hit("https://media.zernio.com/temp/foo.mp4", "zernio") is False
    assert (
        _media_cache_hit("https://storage.zernio.com/temp/1752_abc_v.mp4?X-Amz-Algorithm=AWS4-HMAC-SHA256", "zernio")
        is False
    )
    assert _media_cache_hit("https://media.zernio.com/m/1752_abc_v.mp4", "zernio") is True
    assert _media_cache_hit("https://media.zernio.com/m/1752_abc_v.mp4?X-Amz-Signature=abc", "zernio") is False


def test_media_cache_hit_zernio_rejects_a_legacy_id_pipe_url():
    # A cached "id|https://…" (the retired backend's upload format, still on old clip rows) is never reused for
    # Zernio: the publish re-uploads the local file instead.
    from fanops.post.media import _media_cache_hit

    assert _media_cache_hit("id|https://cdn.example/v.mp4", "zernio") is False


def _zernio_clip(tmp_path):
    cfg = Config(tmp_path, env=LIVE)
    led = Ledger.load(cfg)
    f = cfg.clips / "clip_1.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    led.add_clip(Clip(id="clip_1", parent_id="m", path=str(f), state=ClipState.queued))
    return cfg, led


def test_ensure_clip_media_does_not_persist_zernio_temp(tmp_path, mocker):
    cfg, led = _zernio_clip(tmp_path)
    temp = "https://storage.zernio.com/temp/1752_abc_v.mp4?X-Amz-Algorithm=AWS4-HMAC-SHA256"

    def _zpost(url, **kw):
        if "/media/uploads" in str(url):  # the slot, then its /complete
            return _R(200, {"id": "up_1", "uploadUrl": "https://signed.example/u", "url": temp})
        raise AssertionError(url)

    cfg.host.http.post = mocker.Mock(side_effect=_zpost)
    cfg.host.http.put = mocker.Mock(return_value=_R(200, {}))
    u = ensure_clip_media(led, cfg, "clip_1", "zernio")
    assert u == temp
    assert led.clips["clip_1"].media_url is None


def test_ensure_clip_media_does_not_persist_zernio_signed_url(tmp_path, mocker):
    cfg, led = _zernio_clip(tmp_path)
    signed = "https://media.zernio.com/m/1752_abc_v.mp4?X-Amz-Signature=abc"

    def _zpost(url, **kw):
        if "/media/uploads" in str(url):  # the slot, then its /complete
            return _R(200, {"id": "up_1", "uploadUrl": "https://signed.example/u", "url": signed})
        raise AssertionError(url)

    cfg.host.http.post = mocker.Mock(side_effect=_zpost)
    cfg.host.http.put = mocker.Mock(return_value=_R(200, {}))
    u = ensure_clip_media(led, cfg, "clip_1", "zernio")
    assert u == signed
    assert led.clips["clip_1"].media_url is None
