"""Which video leaves this Mac when posts are sent. `publish_due` runs whole, against a Zernio on a local port."""

import json
from pathlib import Path

import pytest
from tag_line_fakes import qualify_all

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    Clip,
    ClipState,
    ErrorKind,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
    Source,
    SourceState,
)
from fanops.post.run import publish_due
from tests.fakes import FakeHost, LocalZernio, writes

NOW, JUST_BEFORE = "2026-06-02T18:00:00Z", "2026-06-02T17:59:00Z"
WHOLE, COPY = b"V" * 2_000_000, b"small"


def _two_posts_of_one_clip(
    tmp_path: Path, zernio: LocalZernio, *, limit_mb: int, first: Platform, copy: bytes = COPY
) -> Config:
    """One account's clip, due on TikTok and Instagram, on `first` a minute earlier. This Mac's ffmpeg writes `copy` whatever it is given."""
    env = {**zernio.env, "FANOPS_ZERNIO_MAX_UPLOAD_MB": str(limit_mb)}
    cfg = Config(tmp_path, env=env, host=FakeHost(run={"ffmpeg": writes(copy)}))
    platforms = [Platform.tiktok, Platform.instagram]
    account = {
        "handle": "a",
        "platforms": platforms,
        "status": "active",
        "integrations": {p: f"z_{p}" for p in platforms},
        "backends": dict.fromkeys(platforms, "zernio"),
    }
    video = cfg.clips / "clip_1.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(WHOLE)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [account]}))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/v.mp4", state=SourceState.moments_decided))
        led.add_moment(Moment(id="m1", parent_id="s1", start=0, end=7, reason="r", state=MomentState.clipped))
        led.add_clip(Clip(id="clip_1", parent_id="m1", path=str(video), state=ClipState.queued))
        for p in platforms:
            led.add_post(
                Post(
                    id=f"post_{p}",
                    parent_id="clip_1",
                    account="a",
                    account_id=f"z_{p}",
                    platform=p,
                    caption="a line about the clip",
                    state=PostState.queued,
                    created_at="2026-06-01T00:00:00Z",
                    scheduled_time=JUST_BEFORE if p is first else NOW,
                    media_urls=["https://media.zernio.com/temp/gone.mp4"],  # what an earlier attempt left
                )
            )
    qualify_all(cfg)
    return cfg


def _received(zernio: LocalZernio) -> dict[str, bytes]:
    """By platform: the video behind the address that came with the post."""
    return {p["platforms"][0]["platform"]: zernio.videos[p["mediaItems"][0]["url"]] for p in zernio.created}


def test_a_post_uploads_its_clip_once(tmp_path, zernio):
    cfg = _two_posts_of_one_clip(tmp_path, zernio, limit_mb=4, first=Platform.tiktok)
    publish_due(cfg, now=NOW)
    assert _received(zernio) == {"tiktok": WHOLE, "instagram": WHOLE}
    assert len(zernio.videos) == 1


@pytest.mark.parametrize("first", [Platform.tiktok, Platform.instagram])
def test_the_smaller_copy_for_one_service_is_not_what_the_other_gets(tmp_path, zernio, first):
    cfg = _two_posts_of_one_clip(tmp_path, zernio, limit_mb=1, first=first)
    publish_due(cfg, now=JUST_BEFORE)
    assert list(_received(zernio)) == [first]
    publish_due(cfg, now=NOW)
    assert _received(zernio) == {"tiktok": COPY, "instagram": WHOLE}


def test_a_file_over_the_limit_is_oversize(tmp_path, zernio):
    """This Mac's ffmpeg gets it no smaller. Nothing is uploaded, and the post says why, so the Studio offers the way out."""
    cfg = _two_posts_of_one_clip(tmp_path, zernio, limit_mb=1, first=Platform.tiktok, copy=WHOLE)
    publish_due(cfg, now=JUST_BEFORE)
    post = Ledger.load(cfg).posts["post_tiktok"]
    assert (post.state, post.error_kind) == (PostState.failed, ErrorKind.oversize)
    assert zernio.asked == []
    (line,) = (r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["outcome"] == "too_large")
    assert (line["bytes"], line["limit"]) == (str(len(WHOLE)), str(1024 * 1024))
