"""The still of a clip that the pages show (`/clip-thumb/<clip_id>`): made on the first request, kept beside the clip."""

import json
import os
from datetime import UTC, datetime

import pytest

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.studio.app import create_app
from fanops.timeutil import iso_z
from tests.fakes import FakeHost, writes

PICTURE = b"\xff\xd8\xff\xe0 a still"


def _cfg(tmp_path, ffmpeg=None):
    cfg = Config(tmp_path, env={}, host=FakeHost(run={"ffmpeg": ffmpeg or writes(PICTURE)}))
    cfg.clips.mkdir(parents=True)
    (cfg.clips / "clip_1.mp4").write_bytes(b"V")
    cfg.accounts_path.parent.mkdir(parents=True)
    account = {"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active"}
    cfg.accounts_path.write_text(json.dumps({"accounts": [account]}))
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/s.mp4"))
        led.add_moment(Moment(id="m1", parent_id="s1", start=0, end=7, reason="r", state=MomentState.clipped))
        for cid in ("clip_1", "clip_gone"):
            led.add_clip(Clip(id=cid, parent_id="m1", path=str(cfg.clips / f"{cid}.mp4"), state=ClipState.queued))
    return cfg


def _ask(cfg, clip_id="clip_1"):
    return create_app(cfg).test_client().get(f"/clip-thumb/{clip_id}")


def test_a_missing_thumbnail_is_made_once(tmp_path):
    cfg = _cfg(tmp_path)
    first, again = _ask(cfg), _ask(cfg)
    assert (first.status_code, first.mimetype, first.data) == (200, "image/jpeg", PICTURE)
    assert again.data == PICTURE and len(cfg.host.ran) == 1


@pytest.mark.parametrize("kept", ["empty", "older_than_its_clip"])
def test_a_picture_that_is_no_longer_good_is_made_again(tmp_path, kept):
    """A clip that is cut again keeps its id, so the picture of the old cut must not stay."""
    cfg = _cfg(tmp_path)
    old = cfg.clips / "clip_1.jpg"
    old.write_bytes(b"" if kept == "empty" else b"\xff\xd8\xff old")
    if kept == "older_than_its_clip":
        cut_again = old.stat().st_mtime + 10
        os.utime(cfg.clips / "clip_1.mp4", (cut_again, cut_again))
    assert _ask(cfg).data == PICTURE


def test_a_picture_that_cannot_be_made_is_a_404(tmp_path):
    cfg = _cfg(tmp_path, 1)
    r = _ask(cfg)
    assert (r.status_code, r.get_data(as_text=True)) == (404, "no picture")
    assert not (cfg.clips / "clip_1.jpg").exists()
    (line,) = [json.loads(row) for row in cfg.log_path.read_text().splitlines() if '"thumb"' in row]
    assert (line["unit_id"], line["outcome"], line["err"]) == ("clip_1", "failed", "ffmpeg wrote no picture")


@pytest.mark.parametrize("clip_id", ["nope", "..", "clip_gone"])
def test_a_clip_that_is_not_there_has_no_picture(tmp_path, clip_id):
    cfg = _cfg(tmp_path)
    assert _ask(cfg, clip_id).status_code == 404 and cfg.host.ran == []


@pytest.mark.parametrize("address", ["/schedule?account=a", "/publish"])
def test_a_page_puts_words_where_the_picture_is_missing(tmp_path, address):
    cfg = _cfg(tmp_path)
    post = {"account": "a", "account_id": "1", "platform": Platform.instagram, "caption": "x"}
    with Ledger.transaction(cfg) as led:
        led.add_post(
            Post(id="p", parent_id="clip_1", state=PostState.queued, scheduled_time=iso_z(datetime.now(UTC)), **post)
        )
    html = create_app(cfg).test_client().get(address).get_data(as_text=True)
    assert """onerror="this.replaceWith('no picture')">""" in html
