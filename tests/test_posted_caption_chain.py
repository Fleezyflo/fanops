"""The posted caption is one sentence plus exactly three tags from `tag_line` (U3).

The caption question, its answer and the mint carry the sentence alone. Studio review and Zernio content carry the
same composed line: the stored sentence, hashes stripped, plus the three tags the clip names that are
active on the post's platform. Tags stored by an earlier release never reach the wire.
"""

import json
from datetime import UTC, datetime

import pytest
from tag_line_fakes import TAGS, line, qualify

from fanops.accounts import Accounts
from fanops.agentstep import latest_request_id, response_path
from fanops.caption import ingest_captions, request_captions
from fanops.caption_compose import posted_text_for
from fanops.config import Config
from fanops.crosspost import crosspost_clips
from fanops.ledger import Ledger
from fanops.models import (
    CaptionItem,
    CaptionSet,
    Clip,
    ClipState,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
    Source,
)
from fanops.studio.views_review import _surface
from fanops.tagging import should_tag

NOW = datetime(2026, 8, 17, tzinfo=UTC)
SENTENCE = "They slept on the pocket."


def _untagged_clip_id():
    for i in range(40):
        cid = f"seed{i}"
        if not should_tag(cid, "a"):
            return cid
    raise AssertionError("no clip id avoids the artist mention")


def _accounts(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "@a", "account_id": "98432", "platforms": ["instagram"], "status": "active"},
                ]
            }
        )
    )


def _lineage(cfg, *, sid="src_1", clip_id="seed0", clip_state=ClipState.rendered):
    led = Ledger.load(cfg)
    led.add_source(Source(id=sid, source_path=str(cfg.root / "session.mp4"), language="en"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id=sid,
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            state=MomentState.clipped,
            transcript_excerpt=SENTENCE,
        )
    )
    led.add_clip(Clip(id=clip_id, parent_id="mom_1", path=str(cfg.root / "clip.mp4"), state=clip_state))
    led.save()
    return led, sid, clip_id


def _shown_tags(platform):
    """The chips Review shows for the qualified line: YouTube shows bare labels."""
    return [t.lstrip("#") for t in TAGS] if platform is Platform.youtube else list(TAGS)


def _sent(sentence, platform):
    """The vendor text of a qualified post: YouTube puts the tags first."""
    return f"{line()}\n{sentence}" if platform is Platform.youtube else f"{sentence}\n{line()}"


def _vendor_text(cfg, led, post, zernio):
    """The text Zernio gets for this post."""
    from fanops.post.zernio import ZernioPoster

    post.media_urls = ["https://media.zernio.com/m/x.mp4"]
    ZernioPoster(cfg)._create(led.posts[post.id], led)
    return zernio.created[-1]["content"]


def test_from_the_question_to_the_vendor_it_is_one_sentence_and_the_tag_line(tmp_path, zernio):
    cfg = Config(tmp_path, env=zernio.env)
    _accounts(cfg)
    led, _sid, clip_id = _lineage(cfg, clip_id=_untagged_clip_id())
    led = request_captions(led, cfg, clip_id, [("a", Platform.instagram)])
    rid = latest_request_id(cfg, "captions", clip_id)
    answer = CaptionSet(request_id=rid, items=[CaptionItem(surface="a/instagram", caption=SENTENCE, language="en")])
    response_path(cfg, "captions", clip_id).write_text(answer.model_dump_json())
    led = ingest_captions(led, cfg, clip_id)
    led = crosspost_clips(led, cfg, Accounts.load(cfg), base_time="2026-06-02T18:00:00Z")
    (post,) = led.posts.values()
    assert post.caption == SENTENCE
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert surface.approve_caption == SENTENCE and surface.hashtags == []  # the clip is not judged yet
    assert surface.held.startswith("tags_incomplete: 0/3")
    qualify(cfg, led, post, now=NOW)
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert surface.caption == SENTENCE and surface.held is None
    assert surface.approve_caption == _sent(SENTENCE, post.platform)
    assert [row.tag for row in surface.shipped_tags] == surface.hashtags == list(TAGS)
    qualify(cfg, led, post)  # and on the clock the sender reads
    assert _vendor_text(cfg, led, post, zernio) == _sent(SENTENCE, post.platform)


def test_a_tags_only_post_shows_and_ships_its_clips_sentence(tmp_path):
    """A post minted before captions carried a sentence."""
    cfg = Config(root=tmp_path)
    led, _sid, clip_id = _lineage(cfg, clip_state=ClipState.queued)
    led.clips[clip_id].meta_captions = {"a/instagram": {"caption": SENTENCE}}
    post = Post(
        id="p_seed",
        parent_id=clip_id,
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="#keep #also",
    )
    led.add_post(post)
    qualify(cfg, led, post)
    assert posted_text_for(cfg, led, post) == _sent(SENTENCE, post.platform)
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert surface.caption == SENTENCE
    assert surface.approve_caption == _sent(SENTENCE, post.platform) and surface.hashtags == list(TAGS)


def _ig_post(cfg, *, pid, state, public_url=None, hook=None):
    """An Instagram post with the picks of an earlier release still stored on it and on its clip."""
    led, _sid, clip_id = _lineage(cfg)
    if hook:
        led.moments["mom_1"].hook = hook
    led.clips[clip_id].meta_captions = {"a/instagram": {"caption": SENTENCE, "hashtags": ["#old"], "axis": "ax"}}
    led.clips[clip_id].media_url = "https://media.zernio.com/m/x.mp4"
    post = Post(
        id=pid,
        parent_id=clip_id,
        account="a",
        account_id="98432",
        platform=Platform.instagram,
        caption=SENTENCE,
        hashtags=["#old"],
        state=state,
        post_type="post",
        public_url=public_url,
        created_at="2026-06-01T00:00:00Z",
        scheduled_time="2026-06-02T18:00:00Z",
    )
    led.add_post(post)
    led.save()
    return led, clip_id, post


def test_youtube_review_matches_payload(tmp_path, monkeypatch):
    from youtube_fakes import SESSION, TOKEN, google, grant, ok

    from fanops.caption_compose import _youtube_tags
    from fanops.post.youtube import YouTubePoster

    cfg = Config(root=tmp_path)
    led, _sid, clip_id = _lineage(cfg, clip_id="ytclip")
    video = tmp_path / "ytclip.mp4"
    video.write_bytes(b"V")
    caption = "They slept on the pocket. #raw"
    led.clips[clip_id].meta_captions = {"a/youtube": {"caption": caption}}
    post = Post(
        id="p_yt",
        parent_id=clip_id,
        account="a",
        account_id="yt_intg",
        platform=Platform.youtube,
        caption=caption,
        media_urls=[f"file://{video}"],
        created_at="2026-06-01T00:00:00Z",
    )
    led.add_post(post)
    qualify(cfg, led, post)
    labels = [row["label"] for row in _youtube_tags(list(TAGS))]
    want = line() + "\nThey slept on the pocket."  # YouTube: the three first, the stored #raw stripped
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert surface.caption == "They slept on the pocket." and surface.approve_caption == want
    assert surface.hashtags == labels
    grant(monkeypatch, "yt_intg")
    api = google(monkeypatch, TOKEN, SESSION, ok({"id": "video_1"}))
    YouTubePoster(cfg).publish(led, post.id)
    snippet = json.loads(api.sent[1][2])["snippet"]
    assert snippet["description"] == want and snippet["tags"] == labels


def test_ig_schedule_and_queue_match_posted_text(tmp_path):
    from fanops.studio.views_run import publish_queue
    from fanops.studio.views_schedule import schedule_rows

    cfg = Config(root=tmp_path)
    _accounts(cfg)
    led, _sid, clip_id = _lineage(cfg)
    post = Post(
        id="p_ig",
        parent_id=clip_id,
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="hello there",
        hashtags=["#keep", "#invented"],
        state=PostState.queued,
        scheduled_time="2099-01-01T00:00:00Z",
        media_urls=["https://h/v.mp4"],
    )
    led.add_post(post)
    led.save()
    qualify(cfg, led, post)
    want = posted_text_for(cfg, led, post)
    assert want == "hello there\n" + line()
    rows = schedule_rows(led, cfg, now=datetime.now(UTC))  # the clock posted_text_for reads
    assert next(r for r in rows if r.post_id == post.id).caption == want
    queued = [r for r in publish_queue(cfg, now=NOW) if r["post_id"] == post.id]
    assert queued[0]["caption"] == want


@pytest.mark.parametrize("platform", [Platform.instagram, Platform.youtube])
def test_an_edited_box_is_stored_as_its_sentence(tmp_path, platform):
    """Whatever hashtags are typed into the box, the send decides the tags. The rest of an old entry stays as it is."""
    from fanops.studio.actions_edit import edit_caption

    cfg = Config(root=tmp_path)
    led, _sid, clip_id = _lineage(cfg)
    key = f"a/{platform.value}"
    old = {"hashtags": ["#keep"], "hook": "H", "axis": "ax"}
    led.clips[clip_id].meta_captions = {key: {"caption": SENTENCE, **old}, "b/tiktok": {"caption": "another account"}}
    post = Post(
        id="p_edit",
        parent_id=clip_id,
        account="a",
        account_id="1",
        platform=platform,
        caption=SENTENCE,
        state=PostState.awaiting_approval,
    )
    led.add_post(post)
    led.save()
    assert edit_caption(cfg, post.id, "A new line about the pocket. #keep #offlist", now=NOW).ok
    saved = Ledger.load(cfg)
    p, new = saved.posts[post.id], "A new line about the pocket."
    assert p.caption == new
    assert saved.clips[clip_id].meta_captions == {
        key: {"caption": new, **old},
        "b/tiktok": {"caption": "another account"},
    }
    qualify(cfg, saved, p)
    surface = _surface(p, persona=None, now=NOW, cfg=cfg, led=saved)
    assert surface.caption == new and surface.approve_caption == _sent(new, platform)
    assert surface.hashtags == _shown_tags(platform)


@pytest.mark.parametrize("platform", [Platform.instagram, Platform.youtube])
def test_a_regenerated_sentence_is_stored_and_ships_with_the_tag_line(tmp_path, platform):
    from fanops.studio.actions_edit import regenerate_caption

    cfg = Config(root=tmp_path)
    led, _sid, clip_id = _lineage(cfg)
    key = f"a/{platform.value}"
    led.clips[clip_id].meta_captions = {key: {"caption": SENTENCE, "hook": "H"}}
    post = Post(
        id="p_regen",
        parent_id=clip_id,
        account="a",
        account_id="1",
        platform=platform,
        caption=SENTENCE,
        state=PostState.awaiting_approval,
    )
    led.add_post(post)
    led.save()

    def model(prompt, schema):
        return {"items": [{"surface": key, "caption": "Regenerated sentence.", "language": "en"}]}

    assert regenerate_caption(cfg, post.id, "", model=model, now=NOW).ok
    saved = Ledger.load(cfg)
    p = saved.posts[post.id]
    assert p.caption == "Regenerated sentence."
    assert saved.clips[clip_id].meta_captions == {key: {"caption": "Regenerated sentence.", "hook": "H"}}
    qualify(cfg, saved, p)
    surface = _surface(p, persona=None, now=NOW, cfg=cfg, led=saved)
    assert surface.caption == "Regenerated sentence." and surface.approve_caption == _sent(p.caption, platform)
    assert surface.hashtags == _shown_tags(platform)


def test_exposure_counts_the_shipped_line_not_the_stored_tags(tmp_path):
    from fanops.studio.views_schedule import tag_exposure

    cfg = Config(root=tmp_path)
    led, _sid, clip_id = _lineage(cfg)
    led.add_post(
        Post(
            id="p_old",
            parent_id=clip_id,
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="A",
            hashtags=["#keep", "#offlock"],
            state=PostState.queued,
            created_at="2026-08-01T00:00:00Z",
        )
    )
    led.add_post(
        Post(
            id="p_new",
            parent_id=clip_id,
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="B",
            hashtags=["#keep", "#offlock"],
            state=PostState.queued,
            created_at="2026-08-02T00:00:00Z",
        )
    )
    for pid in ("p_old", "p_new"):
        qualify(cfg, led, led.posts[pid])
    counted = dict(tag_exposure(led, cfg)["a"])
    assert counted == dict.fromkeys(TAGS, 2)  # exposure counts what send_caption ships


def test_publish_one_archives_the_send(tmp_path, zernio):
    from fanops.caption_compose import send_caption
    from fanops.post.run import _publish_one
    from fanops.studio.views_posted import posted_library

    cfg = Config(tmp_path, env=zernio.env)
    led, _clip_id, post = _ig_post(
        cfg, pid="p_pub", state=PostState.queued, public_url="https://instagram.com/reel/abc/"
    )
    qualify(cfg, led, post)
    text, send_tags = send_caption(cfg, led, post)
    assert send_tags == list(TAGS) and "#old" not in text and text != post.caption
    assert _publish_one(cfg, post.id, "zernio") == "published"
    (wire,) = [p["content"] for p in zernio.created]
    assert wire == text
    loaded = Ledger.load(cfg)
    assert loaded.posts[post.id].caption == SENTENCE
    (archived,) = cfg.published.glob(f"*/{post.id}.json")
    rec = json.loads(archived.read_text())
    assert rec["caption"] == wire and rec["hashtags"] == send_tags
    assert posted_library(loaded, cfg)[0].caption == wire


def test_an_unchanged_approve_changes_nothing_but_the_state(tmp_path):
    from fanops.studio.actions_approve import approve_with_edits

    cfg = Config(root=tmp_path)
    hook = "the pocket hook"
    led, clip_id, post = _ig_post(cfg, pid="p_ok", state=PostState.awaiting_approval, hook=hook)
    qualify(cfg, led, post)
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    res = approve_with_edits(cfg, post.id, caption=surface.caption, hook=hook, now=NOW)
    assert res.ok and res.detail["approved"] == 1
    saved = Ledger.load(cfg)
    p = saved.posts[post.id]
    assert p.state is PostState.queued and p.caption == SENTENCE and p.edited_at is None
    assert saved.clips[clip_id].meta_captions == led.clips[clip_id].meta_captions


def test_an_approve_with_a_new_sentence_stores_the_sentence_without_tags(tmp_path):
    from fanops.studio.actions_approve import approve_with_edits

    cfg = Config(root=tmp_path)
    hook = "the pocket hook"
    led, _clip_id, post = _ig_post(cfg, pid="p_edit_sentence", state=PostState.awaiting_approval, hook=hook)
    qualify(cfg, led, post)
    res = approve_with_edits(cfg, post.id, caption="A new line about the pocket.", hook=hook, now=NOW)
    assert res.ok and res.detail["approved"] == 1
    p = Ledger.load(cfg).posts[post.id]
    assert p.state is PostState.queued and p.caption == "A new line about the pocket."
