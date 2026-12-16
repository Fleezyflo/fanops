# Review off-lock badge — True only when a completed source lock exists and a tag send_caption
# will send is not on it. An off-lock tag left on Post.hashtags is not stale unless it is sent, and since
# U3 a stored tag is never sent on any platform: only tag_line's line is. (The badge retires in U3b.)
import json

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.source_tags import source_tag_locks_path
from fanops.studio.views_review import _caption_corpus_stale
from tag_line_fakes import qualify


def _led(cfg):
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7,
                          reason="r", state=MomentState.decided))
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    led.save()
    return led


def _post(**kw):
    base = dict(id="p1", parent_id="clip_1", account="a", account_id="a", platform=Platform.instagram,
                caption="x", state=PostState.awaiting_approval, hashtags=["#lock"])
    base.update(kw)
    return Post(**base)


def _lock(cfg, lock, *, researched=True):
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = {"pile": list(lock), "lock": list(lock)}
    if researched:
        rec["researched_at"] = "2026-08-19T00:00:00Z"
    p.write_text(json.dumps({"src_1": rec}))


def test_off_lock_tag_is_stale(tmp_path):
    # Stale means a tag send_caption will send is off the lock. A stored tag is never sent (U3).
    cfg = Config(root=tmp_path)
    led = _led(cfg)
    _lock(cfg, ["#lock", "#lock2", "#lock3"])
    assert _caption_corpus_stale(cfg, led, _post(hashtags=["#nope"])) is False
    assert _caption_corpus_stale(cfg, led, _post(hashtags=["#lock"])) is False
    assert _caption_corpus_stale(cfg, led, _post(hashtags=[])) is False
    assert _caption_corpus_stale(cfg, led, _post(platform=Platform.youtube, hashtags=["#nope"])) is False
    led.add_clip(Clip(id="clip_2", parent_id="mom_1", path="/c2.mp4", state=ClipState.rendered))
    off, on = _post(id="p_off", platform=Platform.youtube), _post(id="p_on", parent_id="clip_2")
    qualify(cfg, led, off, ["#lock", "#lock2", "#nope"])       # the line it would send carries #nope
    qualify(cfg, led, on, ["#lock", "#lock2", "#lock3"])
    assert _caption_corpus_stale(cfg, led, off) is True
    assert _caption_corpus_stale(cfg, led, on) is False


def test_missing_or_incomplete_lock_fail_open_is_not_stale(tmp_path):
    cfg = Config(root=tmp_path)
    led = _led(cfg)
    assert _caption_corpus_stale(cfg, led, _post(hashtags=["#nope"])) is False
    _lock(cfg, ["#lock"], researched=False)
    assert _caption_corpus_stale(cfg, led, _post(hashtags=["#nope"])) is False


def test_empty_completed_lock_flags_any_tag(tmp_path):
    # A stored tag is not sent, so it is not stale. Any tag the line sends is off an empty lock.
    cfg = Config(root=tmp_path)
    led = _led(cfg)
    _lock(cfg, [])
    assert _caption_corpus_stale(cfg, led, _post(hashtags=["#x"])) is False
    assert _caption_corpus_stale(cfg, led, _post(platform=Platform.youtube, hashtags=["#x"])) is False
    assert _caption_corpus_stale(cfg, led, _post(hashtags=[])) is False
    post = _post(platform=Platform.youtube)
    qualify(cfg, led, post)
    assert _caption_corpus_stale(cfg, led, post) is True
