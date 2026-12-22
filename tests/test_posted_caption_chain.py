"""The posted caption is one sentence plus exactly three tags from `tag_line` (U3).

Transcript + scrape client finishes the lock; caption request, ingest and mint store the sentence
and the caption-time picks. Studio review, dryrun and Zernio content all carry the
same composed line: the stored sentence, hashes stripped, plus the three tags the clip names that are
active on the post's platform. The lock and the stored tags never reach the wire.
"""

import json
from functools import partial
from datetime import datetime, timezone
from pathlib import Path

from fanops.accounts import Accounts
from fanops.agentstep import latest_request_id, request_path, response_path
from fanops.caption import ingest_captions, request_captions
from fanops.caption_compose import posted_text_for
from fanops.config import Config
from fanops.crosspost import crosspost_clips
from fanops.hashtags import like_rank_key
from fanops.ig_hashtag_scrape import ScrapeUnavailable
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
from fanops.recaption import _seed_clip_id
from fanops.source_tags_shortlist import shortlist_source_tags
from fanops.source_tags_sidecar import load_source_tag_locks
from fanops.source_tags_walk import lock_ready_sources
from fanops.source_tags_sidecar import source_tag_locks_path
from fanops.studio.views_review import _surface
from fanops.tagging import should_tag
from hashtag_scrape_fakes import _FakeClient, _Media, _reel
from tag_line_fakes import TAGS, line, qualify

NOW = datetime(2026, 8, 17, tzinfo=timezone.utc)
SENTENCE = "They slept on the pocket."


class _R:
    def __init__(self, code, body):
        self.status_code = code
        self._b = body
        self.text = ""

    def json(self):
        return self._b


class _Hit:
    def __init__(self, name):
        self.name = name


class _Client(_FakeClient):
    def __init__(self, search, **kw):
        super().__init__(**kw)
        self._search = dict(search)

    def search_hashtags(self, query):
        return list(self._search.get(query, []))


def _untagged_clip_id():
    for i in range(40):
        cid = f"seed{i}"
        if not should_tag(cid, "a"):
            return cid
    raise AssertionError("no clip id avoids the artist mention")


def _transcript(cfg, source_path: str, text: str) -> None:
    p = cfg.agent_io / "transcripts" / f"{Path(source_path).stem}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"segments": [{"start": 0, "end": 1, "text": text}]}))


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
    src_path = str(cfg.root / "session.mp4")
    led = Ledger.load(cfg)
    led.add_source(Source(id=sid, source_path=src_path, language="en"))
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
    _transcript(cfg, src_path, SENTENCE)
    return led, sid, clip_id


def _vendor_text(cfg, led, post, monkeypatch, mocker):
    from fanops.post.dryrun import DryRunPoster
    from fanops.post.zernio import ZernioPoster

    DryRunPoster(cfg).publish(led, post.id)
    dry = json.loads((cfg.scheduled / f"{post.id}.json").read_text())["text"]
    post.media_urls = ["https://media.zernio.com/m/x.mp4"]
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    sent: list[tuple[str, dict]] = []

    def _post(url, **kw):
        sent.append((url, kw.get("json") or {}))
        return _R(202, {"id": "ok", "status": "publishing"})

    mocker.patch("fanops.post.zernio.requests.post", side_effect=_post)
    ZernioPoster(cfg)._create(led.posts[post.id], led)
    zernio = next(body["content"] for url, body in sent if "zernio" in url)
    return dry, zernio


def test_lock_to_vendor_is_one_sentence_and_those_tags(tmp_path, mocker, monkeypatch):
    cfg = Config(root=tmp_path)
    _accounts(cfg)
    clip_id = _untagged_clip_id()
    led, sid, clip_id = _lineage(cfg, clip_id=clip_id)
    names = [f"tag{i:02d}" for i in range(14)]
    miss, zero = "tag02", "tag05"
    client = _Client(
        {n: [_Hit(n)] for n in names if n != miss},
        media_by_tag={f"#{n}": [_Media(1, "") if n == zero else _reel(i + 1)] for i, n in enumerate(names)},
    )

    def _claude(prompt, schema, **_k):
        assert SENTENCE in prompt
        return {"names": list(names)}, "m", False

    mocker.patch("fanops.llm.claude_json_meta", _claude)
    lock_ready_sources(cfg, client=client, research_fn=partial(shortlist_source_tags, cfg=cfg))
    from fanops.hashtags import lock_from_pile, like_rank_key

    rec = load_source_tag_locks(cfg)[sid]
    meas = {
        f"#{n}": {"current_top_reel_like_max_7d": (0 if n == zero else i + 1)}
        for i, n in enumerate(names[:12])
        if n != miss
    }
    admitted = lock_from_pile([f"#{n}" for n in names[:12]], meas)
    assert isinstance(rec.get("researched_at"), str) and rec["researched_at"].strip()
    assert rec["lock"] == admitted
    assert len(rec["lock"]) <= 12
    assert f"#{miss}" not in rec["lock"] and f"#{zero}" not in rec["lock"]
    assert "#tag12" not in rec["lock"] and "#tag13" not in rec["lock"]

    led = request_captions(led, cfg, clip_id, [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", clip_id).read_text())
    assert payload["surfaces"][0]["hashtag_store"] == admitted

    picks = [admitted[0], "#offlock", admitted[2], admitted[1], admitted[3], admitted[4]]
    capped = [admitted[0], admitted[2], admitted[1], admitted[3]]
    shipped = sorted(capped, key=lambda t: like_rank_key(t, meas.get(t)))
    rid = latest_request_id(cfg, "captions", clip_id)
    response_path(cfg, "captions", clip_id).write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(surface="a/instagram", caption=SENTENCE, language="en", hashtags=picks),
            ],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, clip_id)
    mc = led.clips[clip_id].meta_captions["a/instagram"]
    assert mc["caption"] == SENTENCE
    assert mc["hashtags"] == shipped
    assert mc["tag_sources"] == {t: "lock" for t in shipped}
    assert "#offlock" not in mc["hashtags"] and admitted[4] not in mc["hashtags"]

    led = crosspost_clips(led, cfg, Accounts.load(cfg), base_time="2026-06-02T18:00:00Z")
    post = next(p for p in led.posts.values() if p.platform is Platform.instagram)
    assert post.caption == SENTENCE
    assert post.hashtags == shipped  # caption-time picks stay on the row; they never ship
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert surface.caption == SENTENCE
    assert surface.approve_caption == SENTENCE and surface.hashtags == []  # held: the clip is not judged yet
    qualify(cfg, led, post)
    want = SENTENCE + "\n" + line()
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert surface.caption == SENTENCE
    assert surface.approve_caption == want
    assert surface.hashtags == list(TAGS)
    assert [row.tag for row in surface.shipped_tags] == list(TAGS)
    dry, zernio = _vendor_text(cfg, led, post, monkeypatch, mocker)
    assert dry == zernio == want
    assert not set(shipped) & set(want.split()) and "#offlock" not in want


def test_finished_empty_lock_forecasts_the_bare_sentence_and_holds(tmp_path, mocker, monkeypatch):
    from fanops.tag_line import tag_line

    cfg = Config(root=tmp_path)
    _accounts(cfg)
    led, sid, clip_id = _lineage(cfg, clip_id=_untagged_clip_id())
    client = _Client({"quiet": [_Hit("quiet")]}, media_by_tag={"#quiet": [_Media(1, "")]})
    mocker.patch("fanops.llm.claude_json_meta", lambda prompt, schema, **_k: ({"names": ["quiet"]}, "m", False))
    lock_ready_sources(cfg, client=client, research_fn=partial(shortlist_source_tags, cfg=cfg))
    rec = load_source_tag_locks(cfg)[sid]
    assert rec["lock"] == []
    assert isinstance(rec.get("researched_at"), str) and rec["researched_at"].strip()

    led = request_captions(led, cfg, clip_id, [("a", Platform.instagram)])
    assert request_path(cfg, "captions", clip_id).exists()
    req = json.loads(request_path(cfg, "captions", clip_id).read_text())
    assert "hashtag_store" not in req["surfaces"][0]
    rid = latest_request_id(cfg, "captions", clip_id)
    response_path(cfg, "captions", clip_id).write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(surface="a/instagram", caption=SENTENCE, language="en", hashtags=["#offlock", "#quiet"]),
            ],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, clip_id)
    mc = led.clips[clip_id].meta_captions["a/instagram"]
    assert mc["caption"] == SENTENCE and mc["hashtags"] == [] and mc["tag_sources"] == {}
    led = crosspost_clips(led, cfg, Accounts.load(cfg), base_time="2026-06-02T18:00:00Z")
    post = next(iter(led.posts.values()))
    assert post.caption == SENTENCE and post.hashtags == []
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert surface.caption == SENTENCE and surface.approve_caption == SENTENCE
    assert surface.hashtags == [] and surface.tag_sources == {}
    dry, zernio = _vendor_text(cfg, led, post, monkeypatch, mocker)
    assert dry == zernio == SENTENCE  # the forecast: no stored hash, no tag
    assert "#" not in SENTENCE
    assert tag_line(cfg, led, post).reason.startswith("tags_incomplete: 0/3")  # and the claim would hold it


def test_missing_researched_at_opens_empty_caption_menu(tmp_path, mocker):
    """No seat: the source is named (catalog, no researched_at) and the caption menu stays empty."""
    cfg = Config(root=tmp_path)
    led, sid, clip_id = _lineage(cfg)

    def _closed(_cfg, user=None, **_k):
        raise ScrapeUnavailable("no scrape profile session")

    mocker.patch("fanops.llm.claude_json_meta", lambda prompt, schema, **_k: ({"names": ["quiet"]}, "m", False))
    lock_ready_sources(cfg, open_client_fn=_closed, research_fn=partial(shortlist_source_tags, cfg=cfg))
    rec = load_source_tag_locks(cfg)[sid]
    assert rec["catalog"] == ["#quiet"] and rec["catalog_at"] and "researched_at" not in rec
    led = request_captions(led, cfg, clip_id, [("a", Platform.instagram)])
    assert request_path(cfg, "captions", clip_id).exists()
    assert led.clips[clip_id].state is ClipState.captions_requested
    req = json.loads(request_path(cfg, "captions", clip_id).read_text())
    assert "hashtag_store" not in req["surfaces"][0]


def test_longer_aspect_tag_list_does_not_replace_seed_sentence(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    seed_tags = ["#keep", "#also"]
    ranked = sorted(seed_tags, key=lambda t: like_rank_key(t, None))
    longer = seed_tags + ["#extra", "#more"]
    lock = longer
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "src_1": {"pile": lock, "lock": lock, "researched_at": "2026-08-17T00:00:00Z"},
            }
        )
    )
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    seed_sentence = "Seed sentence stays."
    led.add_clip(
        Clip(
            id="clip_seed",
            parent_id="mom_1",
            path="/seed.mp4",
            state=ClipState.queued,
            meta_captions={
                "a/instagram": {
                    "caption": seed_sentence,
                    "hashtags": seed_tags,
                    "tag_sources": {t: "lock" for t in seed_tags},
                }
            },
        )
    )
    wrong = "Wrong sentence from the longer list."
    led.add_clip(
        Clip(
            id="clip_aspect",
            parent_id="mom_1",
            path="/aspect.mp4",
            state=ClipState.queued,
            meta_captions={
                "a/instagram": {"caption": wrong, "hashtags": longer, "tag_sources": {t: "aspect" for t in longer}},
                "a/tiktok": {"caption": wrong, "hashtags": longer, "tag_sources": {}},
            },
        )
    )
    stale = " ".join(seed_tags)
    led.add_post(
        Post(
            id="p_aspect",
            parent_id="clip_aspect",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=stale,
            hashtags=list(seed_tags),
        )
    )
    led.add_post(
        Post(
            id="p_seed",
            parent_id="clip_seed",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=stale,
            hashtags=list(seed_tags),
        )
    )
    want = seed_sentence + "\n" + line()
    for pid in ("p_aspect", "p_seed"):
        post = led.posts[pid]
        qualify(cfg, led, post)
        assert _seed_clip_id(led, post) == "clip_seed"
        assert posted_text_for(cfg, led, post) == want
        surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
        assert surface.caption == seed_sentence
        assert surface.approve_caption == want
        assert surface.hashtags == list(TAGS) and not set(ranked) & set(surface.hashtags)
        assert wrong not in surface.caption and wrong not in surface.approve_caption


def test_a_tags_only_post_ships_its_entry_sentence_whatever_the_picks_and_lock(tmp_path):
    """Dec 21 (finding A): a tags-only post took its surface entry's sentence only while the entry's
    picks hit the source lock, so a lock re-measure could swap what ships after the operator approved
    what Review showed. The picks never ship, so neither they nor the lock decide the sentence."""
    from fanops.caption_compose import _posted_sentence

    cfg = Config(root=tmp_path)
    led, sid, clip_id = _lineage(cfg, clip_state=ClipState.queued)
    led.clips[clip_id].meta_captions = {"a/instagram": {"caption": SENTENCE, "hashtags": ["#offlock"]}}
    post = Post(
        id="p_tagsonly",
        parent_id=clip_id,
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="#offlock #quiet",
        hashtags=["#offlock", "#quiet"],
        state=PostState.queued,
    )
    led.add_post(post)
    for lock in (["#keep"], ["#offlock"], []):
        _lock(cfg, sid, lock)
        assert _posted_sentence(cfg, led, post)[0] == SENTENCE, lock
    source_tag_locks_path(cfg).unlink()  # no lock row for the source at all
    assert _posted_sentence(cfg, led, post)[0] == SENTENCE


def _ig_offlock(cfg, *, pid, state, public_url=None, hook=None, seed=False):
    """IG post whose stored hashtags still include an off-lock tag. Lock is `#keep` only."""
    led, sid, clip_id = _lineage(cfg)
    _lock(cfg, sid, ["#keep"])
    stored = ["#keep", "#offlock"]
    if hook:
        led.moments["mom_1"].hook = hook
    if seed:
        led.clips[clip_id].meta_captions = {
            "a/instagram": {
                "caption": SENTENCE,
                "hashtags": list(stored),
                "tag_sources": {t: "lock" for t in stored},
                "hook": "H",
                "axis": "ax",
                "rationale": "why",
            }
        }
    post = Post(
        id=pid,
        parent_id=clip_id,
        account="a",
        account_id="98432",
        platform=Platform.instagram,
        caption=SENTENCE,
        hashtags=list(stored),
        state=state,
        post_type="post",
        public_url=public_url,
        media_urls=["https://media.zernio.com/m/x.mp4"],
        created_at="2026-06-01T00:00:00Z",
        scheduled_time="2026-06-02T18:00:00Z",
    )
    led.add_post(post)
    led.save()
    return led, clip_id, post


def _zernio_leg(monkeypatch, mocker):
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    sent = {}

    def _post(url, **kw):
        sent["json"] = kw.get("json") or {}
        return _R(202, {"id": "z_1", "status": "publishing"})

    post_mock = mocker.patch("fanops.post.zernio.requests.post", side_effect=_post)
    return sent, post_mock


def _lock(cfg, sid, tags):
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                sid: {"pile": list(tags), "lock": list(tags), "researched_at": "2026-08-17T00:00:00Z"},
            }
        )
    )


def test_youtube_review_matches_payload_and_preview(tmp_path, monkeypatch, mocker):
    from fanops.caption_compose import _youtube_tags
    from fanops.post.dryrun import write_preview
    from fanops.post.zernio import ZernioPoster, build_zernio_payload

    cfg = Config(root=tmp_path)
    led, sid, clip_id = _lineage(cfg, clip_id="ytclip")
    tags = ["#wave", "#alt"]
    _lock(cfg, sid, tags)
    caption = "They slept on the pocket. #raw"
    led.clips[clip_id].meta_captions = {
        "a/youtube": {
            "caption": caption,
            "hashtags": list(tags),
            "tag_sources": {t: "lock" for t in tags},
        }
    }
    post = Post(
        id="p_yt",
        parent_id=clip_id,
        account="a",
        account_id="yt_intg",
        platform=Platform.youtube,
        caption=caption,
        hashtags=list(tags),
        media_urls=["https://media.zernio.com/m/m.mp4"],
        created_at="2026-06-01T00:00:00Z",
    )
    led.add_post(post)
    qualify(cfg, led, post)
    labels = [row["label"] for row in _youtube_tags(list(TAGS))]
    want = line() + "\nThey slept on the pocket."  # YouTube: the three first, the stored #raw stripped
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert surface.caption == "They slept on the pocket." and surface.approve_caption == want
    assert surface.hashtags == labels
    payload = build_zernio_payload(
        account_id="yt_intg",
        platform="youtube",
        content=surface.approve_caption,
        media_urls=post.media_urls,
        scheduled_time=None,
        title="hook",
        tags=list(TAGS),
    )
    assert payload["content"] == want
    assert payload["platforms"][0]["platformOptions"]["tags"] == labels == surface.hashtags and "tags" not in payload
    before = (post.state, post.submission_id, post.public_url)
    write_preview(cfg, post, led)
    side = json.loads((cfg.scheduled / f"{post.id}.json").read_text())
    assert side["text"] == want and side["tags"] == labels
    assert "state" not in side and "submission_id" not in side and "public_url" not in side
    assert (post.state, post.submission_id, post.public_url) == before
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    sent = {}

    def _post(url, **kw):
        sent["body"] = kw.get("json") or {}
        return _R(202, {"id": "ok", "status": "publishing"})

    mocker.patch("fanops.post.zernio.requests.post", side_effect=_post)
    ZernioPoster(cfg).publish(led, post.id)
    wire = sent["body"]
    assert wire["content"] == want
    assert wire["platforms"][0]["platformOptions"]["tags"] == labels and "tags" not in wire


def test_ig_schedule_queue_and_dryrun_match_posted_text(tmp_path):
    from fanops.post.dryrun import DryRunPoster
    from fanops.studio.views_run import publish_queue
    from fanops.studio.views_schedule import schedule_rows

    cfg = Config(root=tmp_path)
    _accounts(cfg)
    led, sid, clip_id = _lineage(cfg)
    _lock(cfg, sid, ["#keep", "#also"])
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
    rows = schedule_rows(led, cfg, now=datetime.now(timezone.utc))  # the clock posted_text_for reads
    assert [r for r in rows if r.post_id == post.id][0].caption == want
    queued = [r for r in publish_queue(cfg, now=NOW) if r["post_id"] == post.id]
    assert queued[0]["caption"] == want
    DryRunPoster(cfg).publish(led, post.id)
    body = json.loads((cfg.scheduled / f"{post.id}.json").read_text())
    assert body["text"] == want and "tags" not in body
    assert led.posts[post.id].state is PostState.queued
    assert led.posts[post.id].submission_id is None
    assert led.posts[post.id].public_url is None


def test_edit_composed_box_stores_sentence_and_intersection(tmp_path):
    from fanops.studio.actions_edit import edit_caption

    cfg = Config(root=tmp_path)
    led, sid, clip_id = _lineage(cfg)
    keep = "#keep"
    _lock(cfg, sid, [keep, "#also"])
    led.clips[clip_id].meta_captions = {
        "a/instagram": {
            "caption": SENTENCE,
            "hashtags": [keep],
            "hashtags_raw": ["#rawpick"],
            "tag_sources": {keep: "lock"},
            "hook": "H",
            "axis": "ax",
            "rationale": "why",
            "fallback": True,
        }
    }
    post = Post(
        id="p_edit",
        parent_id=clip_id,
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption=SENTENCE,
        hashtags=[keep],
        state=PostState.awaiting_approval,
    )
    led.add_post(post)
    led.save()
    res = edit_caption(cfg, post.id, "A new line about the pocket. #keep #offlock", now=NOW)
    assert res.ok
    saved = Ledger.load(cfg)
    p = saved.posts[post.id]
    assert p.caption == "A new line about the pocket."
    assert p.hashtags == [keep]
    mc = saved.clips[clip_id].meta_captions["a/instagram"]
    assert mc["caption"] == p.caption and mc["hashtags"] == [keep]
    assert mc["tag_sources"] == {keep: "lock"}
    assert mc["hook"] == "H" and mc["axis"] == "ax" and mc["rationale"] == "why"
    assert mc["fallback"] is True and mc["hashtags_raw"] == ["#rawpick"]
    qualify(cfg, saved, p)
    surface = _surface(p, persona=None, now=NOW, cfg=cfg, led=saved)
    assert surface.caption == "A new line about the pocket."
    assert surface.approve_caption == "A new line about the pocket.\n" + line()  # the stored pick never ships
    assert keep not in surface.approve_caption and "#offlock" not in surface.approve_caption
    assert surface.hashtags == list(TAGS)


def test_youtube_edit_stores_the_box_and_ships_the_tag_line(tmp_path):
    from fanops.caption_compose import _youtube_tags
    from fanops.studio.actions_edit import edit_caption

    cfg = Config(root=tmp_path)
    led, sid, clip_id = _lineage(cfg, clip_id="ytedit")
    stored = ["#wave", "#offlock"]
    _lock(cfg, sid, ["#wave"])
    post = Post(
        id="p_yt_edit",
        parent_id=clip_id,
        account="a",
        account_id="1",
        platform=Platform.youtube,
        caption="old description",
        hashtags=list(stored),
        state=PostState.awaiting_approval,
    )
    led.add_post(post)
    led.save()
    textarea = "Brand new description #nope"
    assert edit_caption(cfg, post.id, textarea, now=NOW).ok
    saved = Ledger.load(cfg)
    p = saved.posts[post.id]
    assert p.caption == textarea and p.hashtags == stored
    qualify(cfg, saved, p)
    surface = _surface(p, persona=None, now=NOW, cfg=cfg, led=saved)
    labels = [row["label"] for row in _youtube_tags(list(TAGS))]
    assert surface.caption == "Brand new description"
    assert surface.approve_caption == line() + "\nBrand new description" and surface.hashtags == labels


def test_regenerate_writes_seed_sources_and_chips(tmp_path):
    from fanops.studio.actions_edit import regenerate_caption

    cfg = Config(root=tmp_path)
    led, sid, clip_id = _lineage(cfg)
    _lock(cfg, sid, ["#keep", "#also"])
    led.clips[clip_id].meta_captions = {
        "a/instagram": {
            "caption": SENTENCE,
            "hashtags": ["#keep"],
            "tag_sources": {"#keep": "lock"},
            "hook": "H",
            "axis": "ax",
            "rationale": "why",
            "fallback": True,
        }
    }
    post = Post(
        id="p_regen",
        parent_id=clip_id,
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption=SENTENCE,
        hashtags=["#keep"],
        state=PostState.awaiting_approval,
    )
    led.add_post(post)
    led.save()

    def model(prompt, schema):
        return {
            "items": [
                {
                    "surface": "a/instagram",
                    "caption": "Regenerated sentence.",
                    "hashtags": ["#also", "#off", "#keep"],
                    "language": "en",
                }
            ]
        }

    res = regenerate_caption(cfg, post.id, "", model=model, now=NOW)
    assert res.ok
    saved = Ledger.load(cfg)
    p = saved.posts[post.id]
    shipped = ["#also", "#keep"]
    assert p.caption == "Regenerated sentence." and p.hashtags == shipped
    mc = saved.clips[clip_id].meta_captions["a/instagram"]
    assert mc["caption"] == p.caption and mc["hashtags"] == shipped
    assert mc["tag_sources"] == {t: "lock" for t in shipped}
    assert mc["hook"] == "H" and mc["axis"] == "ax" and mc["rationale"] == "why" and mc["fallback"] is True
    qualify(cfg, saved, p)
    surface = _surface(p, persona=None, now=NOW, cfg=cfg, led=saved)
    assert surface.hashtags == list(TAGS)
    assert surface.caption == "Regenerated sentence."
    assert surface.approve_caption == "Regenerated sentence.\n" + line()


def test_youtube_regenerate_writes_shipped_tags(tmp_path):
    from fanops.caption_compose import _youtube_tags
    from fanops.studio.actions_edit import regenerate_caption

    cfg = Config(root=tmp_path)
    led, sid, clip_id = _lineage(cfg, clip_id="ytregen")
    _lock(cfg, sid, ["#keep", "#also"])
    post = Post(
        id="p_yt_regen",
        parent_id=clip_id,
        account="a",
        account_id="1",
        platform=Platform.youtube,
        caption="old description",
        hashtags=["#stale"],
        state=PostState.awaiting_approval,
    )
    led.add_post(post)
    led.save()

    def model(prompt, schema):
        return {
            "items": [
                {
                    "surface": "a/youtube",
                    "caption": "Fresh description.",
                    "hashtags": ["#also", "#off", "#keep"],
                    "language": "en",
                }
            ]
        }

    assert regenerate_caption(cfg, post.id, "", model=model, now=NOW).ok
    saved = Ledger.load(cfg)
    p = saved.posts[post.id]
    shipped = ["#also", "#keep"]
    assert p.caption == "Fresh description." and p.hashtags == shipped
    qualify(cfg, saved, p)
    labels = [row["label"] for row in _youtube_tags(list(TAGS))]
    surface = _surface(p, persona=None, now=NOW, cfg=cfg, led=saved)
    assert surface.caption == p.caption and surface.approve_caption == line() + "\n" + p.caption
    assert surface.hashtags == labels
    assert saved.clips[clip_id].meta_captions["a/youtube"]["tag_sources"] == {t: "lock" for t in shipped}


def test_exposure_counts_the_shipped_line_not_the_stored_tags(tmp_path):
    from fanops.studio.views_schedule import tag_exposure

    cfg = Config(root=tmp_path)
    led, sid, clip_id = _lineage(cfg)
    _lock(cfg, sid, ["#keep"])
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
    assert counted == {t: 2 for t in TAGS}  # exposure counts what send_caption ships


def test_publish_one_archives_the_send(tmp_path, monkeypatch, mocker):
    from fanops.caption_compose import send_caption
    from fanops.post.run import _publish_one
    from fanops.studio.views_posted import posted_library

    cfg = Config(root=tmp_path)
    led, _clip_id, post = _ig_offlock(
        cfg, pid="p_pub", state=PostState.queued, public_url="https://instagram.com/reel/abc/"
    )
    qualify(cfg, led, post)
    text, send_tags, _entry = send_caption(cfg, led, post)
    assert send_tags == list(TAGS) and "#offlock" not in text and text != post.caption
    sent, post_mock = _zernio_leg(monkeypatch, mocker)
    final = _publish_one(cfg, post.id, "zernio")
    assert final == "published"
    post_mock.assert_called_once()
    wire = sent["json"]["content"]
    assert wire == text
    loaded = Ledger.load(cfg)
    saved = loaded.posts[post.id]
    assert saved.caption == SENTENCE and "#offlock" in saved.hashtags
    files = list(cfg.published.glob(f"*/{post.id}.json"))
    assert len(files) == 1
    rec = json.loads(files[0].read_text())
    assert rec["caption"] == wire and rec["hashtags"] == send_tags
    assert posted_library(loaded, cfg)[0].caption == wire


def test_unchanged_approve_keeps_off_lock_tag(tmp_path):
    from fanops.caption_compose import send_caption
    from fanops.studio.actions_approve import approve_with_edits

    cfg = Config(root=tmp_path)
    hook = "the pocket hook"
    led, clip_id, post = _ig_offlock(cfg, pid="p_ok", state=PostState.awaiting_approval, hook=hook, seed=True)
    stored = list(post.hashtags)
    qualify(cfg, led, post)
    text, send_tags, _entry = send_caption(cfg, led, post)
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert send_tags == list(TAGS) and text != post.caption and "#offlock" in stored
    assert surface.caption == SENTENCE and surface.approve_caption == text
    res = approve_with_edits(cfg, post.id, caption=surface.caption, hook=hook, now=NOW)
    assert res.ok and res.detail["approved"] == 1
    saved = Ledger.load(cfg)
    p = saved.posts[post.id]
    assert p.state is PostState.queued
    assert p.caption == SENTENCE and p.hashtags == stored and p.edited_at is None
    mc = saved.clips[clip_id].meta_captions["a/instagram"]
    assert mc["caption"] == SENTENCE and mc["hashtags"] == stored
    assert mc["hook"] == "H" and mc["axis"] == "ax" and mc["rationale"] == "why"


def test_approve_changed_sentence_keeps_tags_out_of_caption(tmp_path):
    from fanops.studio.actions_approve import approve_with_edits

    cfg = Config(root=tmp_path)
    hook = "the pocket hook"
    _led, _clip_id, post = _ig_offlock(
        cfg, pid="p_edit_sentence", state=PostState.awaiting_approval, hook=hook, seed=True
    )
    res = approve_with_edits(cfg, post.id, caption="A new line about the pocket.", hook=hook, now=NOW)
    assert res.ok and res.detail["approved"] == 1
    p = Ledger.load(cfg).posts[post.id]
    assert p.state is PostState.queued
    assert p.caption == "A new line about the pocket."
    assert "\n" not in p.caption and "#keep" not in p.caption
    assert p.hashtags == ["#keep"]
