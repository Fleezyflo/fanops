"""The file a post sends, and its smaller copy for a service with a size limit."""

from pathlib import Path

import pytest

from fanops.accounts import add_account, set_backend
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, Platform, Post
from fanops.post.compress import (
    fits_cap,
    maybe_shrink_for_cap,
    media_path_for_post,
    publish_backend_for_post,
    upload_cap_bytes,
)
from tests.fakes import FakeHost


def test_zernio_max_upload_default_4mb(tmp_path, monkeypatch):
    monkeypatch.delenv("FANOPS_ZERNIO_MAX_UPLOAD_MB", raising=False)
    assert Config(root=tmp_path).zernio_max_upload_bytes == 4 * 1024 * 1024


def test_upload_cap_only_zernio_tiktok(tmp_path):
    cfg = Config(root=tmp_path)
    p = Post(id="p", parent_id="c", account="a", account_id="1", platform=Platform.tiktok, caption="x")
    assert upload_cap_bytes(cfg, p, "zernio") == cfg.zernio_max_upload_bytes
    assert upload_cap_bytes(cfg, p, "dryrun") is None


def test_the_file_of_a_post_is_its_clips(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    mine, other = tmp_path / "clip.mp4", tmp_path / "other.mp4"
    mine.write_bytes(b"x")
    other.write_bytes(b"y")
    led.add_clip(Clip(id="c", parent_id="m", path=str(mine)))
    post = Post(
        id="p",
        parent_id="c",
        account="a",
        account_id="1",
        platform=Platform.tiktok,
        caption="x",
        media_urls=[f"file://{other}"],
    )
    assert media_path_for_post(cfg, led, post) == mine.resolve()
    mine.unlink()
    assert media_path_for_post(cfg, led, post) is None


def _encoder(size: int):
    """An ffmpeg that writes `size` bytes to its last argument."""

    def ffmpeg(argv, **_):
        Path(argv[-1]).write_bytes(b"s" * size)
        return 0

    return FakeHost(run={"ffmpeg": ffmpeg})


@pytest.mark.parametrize(("copy", "fits"), [(100, True), (5_000_000, False)], ids=["a copy fits", "no copy fits"])
def test_a_file_above_the_limit_goes_out_as_a_smaller_copy_or_not_at_all(tmp_path, copy, fits):
    cfg = Config(tmp_path, env={"FANOPS_ZERNIO_MAX_UPLOAD_MB": "4"}, host=_encoder(copy))
    led = Ledger.load(cfg)
    src = tmp_path / "big.mp4"
    src.write_bytes(b"Z" * 8_000_000)
    led.add_clip(Clip(id="c", parent_id="m", path=str(src)))
    post = Post(id="p", parent_id="c", account="tt", account_id="z1", platform=Platform.tiktok, caption="x")
    assert fits_cap(cfg, led, post, backend="zernio") is fits
    assert post.media_urls == [] and src.stat().st_size == 8_000_000


def test_publish_backend_for_post_uses_channel_override(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "dryrun")
    cfg = Config(root=tmp_path)
    add_account(cfg, "@tt", [Platform.tiktok], status="active")
    set_backend(cfg, "@tt", "tiktok", "zernio")
    p = Post(id="p", parent_id="c", account="tt", account_id="z1", platform=Platform.tiktok, caption="x")
    assert publish_backend_for_post(cfg, p) == "zernio"


# ── RC-10 (S09): maybe_shrink_for_cap's per-call scratch dir must never outlive the call ──────────
# The helper mkdtemp'd a `fanops-shrink-*` dir under 04_agent_io on every over-cap attempt and NEVER
# removed it. Each names its ffmpeg and asserts the scratch is gone on every exit path.


def _shrink_dirs(cfg):
    root = cfg.base / "04_agent_io"
    return sorted(root.glob("fanops-shrink-*")) if root.exists() else []


def test_shrink_failure_removes_scratch_dir(tmp_path):
    # FAILS BEFORE / PASSES AFTER: ffmpeg can't get under cap -> fail-open to the original path AND the
    # per-call scratch dir is removed (it used to leak forever).
    cfg = Config(tmp_path, host=FakeHost(run={"ffmpeg": 1}))
    src = tmp_path / "big.mp4"
    src.write_bytes(b"X" * 5000)
    out = maybe_shrink_for_cap(cfg, src, cap=1000, label="t")
    assert out == src  # fail-open contract preserved
    assert _shrink_dirs(cfg) == []  # RC-10: no leaked scratch dir


def test_shrink_exception_removes_scratch_dir(tmp_path):
    # fail-open on a raised encoder AND the scratch is still removed (finally, not a happy-path cleanup).
    cfg = Config(tmp_path, host=FakeHost(run={"ffmpeg": OSError("boom")}))
    src = tmp_path / "big.mp4"
    src.write_bytes(b"X" * 5000)
    out = maybe_shrink_for_cap(cfg, src, cap=1000, label="t")
    assert out == src
    assert _shrink_dirs(cfg) == []


def test_shrink_success_promotes_winner_and_removes_scratch(tmp_path):
    # On success the returned file lives OUTSIDE any per-call scratch (a deterministic 04_agent_io path)
    # and no fanops-shrink-* dir remains.
    cfg = Config(tmp_path, host=_encoder(100))
    src = tmp_path / "big.mp4"
    src.write_bytes(b"X" * 5000)

    out = maybe_shrink_for_cap(cfg, src, cap=1000, label="t")
    assert out.exists() and out.stat().st_size <= 1000  # a real shrunk file, under cap
    assert "fanops-shrink-" not in str(out)  # promoted OUT of the per-call scratch
    assert out.parent == (cfg.base / "04_agent_io")  # deterministic home
    assert _shrink_dirs(cfg) == []  # RC-10: scratch removed


def test_shrink_success_deterministic_no_proliferation(tmp_path):
    # Re-shrinking the SAME source returns the SAME path (overwrite) — the leak cannot re-accumulate.
    cfg = Config(tmp_path, host=_encoder(100))
    src = tmp_path / "big.mp4"
    src.write_bytes(b"X" * 5000)

    a = maybe_shrink_for_cap(cfg, src, cap=1000, label="t")
    b = maybe_shrink_for_cap(cfg, src, cap=1000, label="t")
    assert a == b  # deterministic dest — no new dir on retry
    assert _shrink_dirs(cfg) == []
