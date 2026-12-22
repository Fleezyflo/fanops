from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState
from fanops.post.media import dryrun_media_url, ensure_clip_media


class _R:
    def __init__(s, code, body=None, text=""):
        s.status_code = code
        s._b = body if body is not None else {}
        s.text = text

    def json(s):
        return s._b


def test_dryrun_url(tmp_path):
    f = tmp_path / "v.mp4"
    f.write_bytes(b"V")
    assert dryrun_media_url(f).startswith("file://") and "v.mp4" in dryrun_media_url(f)


def test_ensure_clip_media_uploads_once(tmp_path, monkeypatch, mocker):
    # FIX F44: two calls off one clip -> ONE Zernio upload (slot + signed PUT + complete); the URL is cached on the clip
    # and survives Ledger.save/load. Mock only the HTTP edge (requests.post / requests.put), not get_media_uploader.
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    cfg = Config(root=tmp_path)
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

    mocker.patch("requests.post", side_effect=_post)
    mocker.patch("requests.put", side_effect=_put)
    u1 = ensure_clip_media(led, cfg, "clip_1")
    led.save()
    u2 = ensure_clip_media(Ledger.load(cfg), cfg, "clip_1")
    assert u1 == u2 == public
    assert len(posts) == 2 and posts[0].endswith("/media/uploads") and posts[1].endswith("/media/uploads/up_1/complete")
    assert puts == ["https://signed.example/u"]
    assert Ledger.load(cfg).clips["clip_1"].media_url == u1


def test_ensure_clip_media_dryrun_branch_returns_file_url(tmp_path, monkeypatch):
    # The dryrun branch of ensure_clip_media (poster_backend==dryrun) returns a file:// url and caches it.
    monkeypatch.setenv("FANOPS_POSTER", "dryrun")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    f = cfg.clips / "clip_d.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    led.add_clip(Clip(id="clip_d", parent_id="m", path=str(f), state=ClipState.queued))
    u = ensure_clip_media(led, cfg, "clip_d")
    assert u.startswith("file://") and led.clips["clip_d"].media_url == u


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


def _zernio_clip(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    f = cfg.clips / "clip_1.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    led.add_clip(Clip(id="clip_1", parent_id="m", path=str(f), state=ClipState.queued))
    return cfg, led


def test_ensure_clip_media_does_not_persist_zernio_temp(tmp_path, monkeypatch, mocker):
    cfg, led = _zernio_clip(tmp_path, monkeypatch)
    temp = "https://storage.zernio.com/temp/1752_abc_v.mp4?X-Amz-Algorithm=AWS4-HMAC-SHA256"

    def _zpost(url, **kw):
        if "/media/uploads" in str(url):  # the slot, then its /complete
            return _R(200, {"id": "up_1", "uploadUrl": "https://signed.example/u", "url": temp})
        raise AssertionError(url)

    mocker.patch("requests.post", side_effect=_zpost)
    mocker.patch("requests.put", return_value=_R(200, {}))
    u = ensure_clip_media(led, cfg, "clip_1", backend="zernio")
    assert u == temp
    assert led.clips["clip_1"].media_url is None


def test_ensure_clip_media_does_not_persist_zernio_signed_url(tmp_path, monkeypatch, mocker):
    cfg, led = _zernio_clip(tmp_path, monkeypatch)
    signed = "https://media.zernio.com/m/1752_abc_v.mp4?X-Amz-Signature=abc"

    def _zpost(url, **kw):
        if "/media/uploads" in str(url):  # the slot, then its /complete
            return _R(200, {"id": "up_1", "uploadUrl": "https://signed.example/u", "url": signed})
        raise AssertionError(url)

    mocker.patch("requests.post", side_effect=_zpost)
    mocker.patch("requests.put", return_value=_R(200, {}))
    u = ensure_clip_media(led, cfg, "clip_1", backend="zernio")
    assert u == signed
    assert led.clips["clip_1"].media_url is None
