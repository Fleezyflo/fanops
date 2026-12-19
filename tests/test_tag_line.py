# tests/test_tag_line.py — U3: every post ships exactly three tags that name its clip and are active on its
# platform, decided at the claim; anything less holds the post, visibly, in its slot.
import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.tag_line import _judge as _real_judge          # bound before the autouse _hermetic_llm stubs it
from fanops.timeutil import iso_z
from tag_line_fakes import CATALOG_AT, TAGS, measure, name_tags, qualify

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
SENTENCE = "He said it in Damascus first."
_ACCOUNT_ID = {Platform.instagram: "ig_1", Platform.tiktok: "tt_1", Platform.youtube: "yt_1"}


class _R:
    def __init__(self, code, body=None):
        self.status_code = code
        self._b = {} if body is None else body
        self.text = ""

    def json(self):
        return self._b


def _live(monkeypatch):
    monkeypatch.setenv("FANOPS_POSTER", "postiz")
    monkeypatch.setenv("POSTIZ_URL", "https://p.example.com")
    monkeypatch.setenv("POSTIZ_API_KEY", "pk")


def _wire(mocker):
    """Postiz over a `requests` double: every create-post body lands in the returned list."""
    sent = []

    def _get(url, **kw):
        if "integrations" in str(url):
            return _R(200, [{"id": "ig_1", "name": "a", "identifier": "instagram-standalone"},
                            {"id": "tt_1", "name": "a", "identifier": "tiktok"},
                            {"id": "yt_1", "name": "a", "identifier": "youtube"}])
        return _R(200, {"posts": []})

    def _post(url, **kw):
        sent.append(kw.get("json") or {})
        return _R(201, {"id": "postiz_1"})

    mocker.patch("requests.get", side_effect=_get)
    mocker.patch("requests.post", side_effect=_post)
    return sent


def _accounts(cfg):
    """Handle `a` on all three platforms, each routed to Postiz with its own integration."""
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [{
        "handle": "a", "account_id": "ig_1", "platforms": ["instagram", "tiktok", "youtube"], "status": "active",
        "integrations": {p.value: i for p, i in _ACCOUNT_ID.items()},
        "backends": {p.value: "postiz" for p in _ACCOUNT_ID}}]}))


def _post(cfg, *, pid="p1", platform=Platform.instagram, caption=SENTENCE, hashtags=(), when=None,
          state=PostState.queued, sid="src_1"):
    """One post with its whole lineage (source → moment → clip), saved. Due a minute before NOW by default."""
    _accounts(cfg)
    led = Ledger.load(cfg)
    cid = f"clip_{pid}"
    f = cfg.clips / f"{cid}.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    led.add_source(Source(id=sid, source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id=f"mom_{pid}", parent_id=sid, content_token="0-7", start=0, end=7, reason="r",
                          state=MomentState.clipped, transcript_excerpt=SENTENCE))
    led.add_clip(Clip(id=cid, parent_id=f"mom_{pid}", path=str(f), state=ClipState.queued))
    led.add_post(Post(id=pid, parent_id=cid, account="a", account_id=_ACCOUNT_ID[platform], platform=platform,
                      caption=caption, hashtags=list(hashtags), state=state,
                      post_type=None if platform is Platform.youtube else "post",
                      scheduled_time=iso_z(when or NOW - timedelta(seconds=60)),
                      media_urls=["https://h/v.mp4"]))
    led.save()
    return led, led.posts[pid]


# ---- the four negative controls: each is red on the pre-U3 send path ----

def test_empty_lock_never_ships_the_stored_hashes(tmp_path, monkeypatch, mocker):
    """Before U3 a finished empty lock shipped the stored caption, persona hashes and all."""
    from fanops.caption_compose import send_caption
    from fanops.post.run import publish_due
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    _post(cfg, caption="#persona1 #persona2", hashtags=["#persona1", "#persona2"])
    side = cfg.control / "source_tag_locks.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(json.dumps({"src_1": {"pile": [], "lock": [], "researched_at": "2026-08-17T00:00:00Z"}}))
    sent = _wire(mocker)
    summary = publish_due(cfg, now=iso_z(NOW))
    assert sent == [] and summary["published"] == 0 and summary["tags_incomplete"] == 1
    led = Ledger.load(cfg)
    held = led.posts["p1"]
    assert held.state is PostState.queued and held.submission_id is None
    assert held.error_reason == "tags_incomplete: 0/3 (no catalog for this video yet)"
    text, tags, _entry = send_caption(cfg, led, held)
    assert "#persona" not in text and tags == []


def test_two_qualifying_tags_hold_the_post_in_its_slot(tmp_path, monkeypatch, mocker):
    from fanops.post.run import publish_due
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    when = NOW - timedelta(days=2)                     # long past the catch-up grace: a send would be re-slotted
    led, post = _post(cfg, when=when)
    qualify(cfg, led, post, TAGS[:2], now=NOW)
    sent = _wire(mocker)
    summary = publish_due(cfg, now=iso_z(NOW))
    assert sent == [] and summary["tags_incomplete"] == 1 and summary["respread"] == 0
    held = Ledger.load(cfg).posts["p1"]
    assert held.state is PostState.queued and held.scheduled_time == iso_z(when)
    assert held.error_reason == "tags_incomplete: 2/3 (active on instagram; 2 name this clip; too few names)"


def test_five_qualifying_tags_ship_the_top_three_and_record_the_send(tmp_path, monkeypatch, mocker):
    from fanops.post.run import publish_due
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led, post = _post(cfg, caption=SENTENCE + " #stale", hashtags=["#stale"])
    qualify(cfg, led, post, ["#t1", "#t2", "#t3", "#t4", "#t5"], values=[10, 50, 30, 40, 20], now=NOW)
    sent = _wire(mocker)
    publish_due(cfg, now=iso_z(NOW))
    assert len(sent) == 1
    content = sent[0]["posts"][0]["value"][0]["content"]
    assert content == SENTENCE + "\n#t2 #t4 #t3"
    saved = Ledger.load(cfg).posts["p1"]
    assert saved.sent_content == content and saved.submission_id == "postiz_1"


def test_youtube_puts_the_three_tags_first_and_in_settings_tags(tmp_path, monkeypatch, mocker):
    from fanops.post.run import publish_due
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led, post = _post(cfg, platform=Platform.youtube, caption=SENTENCE + " #raw")
    qualify(cfg, led, post, TAGS, now=NOW)
    sent = _wire(mocker)
    publish_due(cfg, now=iso_z(NOW))
    assert len(sent) == 1
    body = sent[0]["posts"][0]
    assert body["value"][0]["content"] == " ".join(TAGS) + "\n" + SENTENCE
    assert [row["label"] for row in body["settings"]["tags"]] == [t[1:] for t in TAGS]


# ---- the hold: in place, visible, released on its own ----

def test_a_held_post_releases_on_its_own_and_the_claim_drops_the_hold_reason(tmp_path, monkeypatch, mocker):
    import fanops.post.run as run
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led, post = _post(cfg)
    qualify(cfg, led, post, TAGS, values=[300, 200, None], now=NOW)       # the third is not measured yet
    seen = {}

    class _Poster:
        def publish(self, led_, post_id):
            claimed = Ledger.load(cfg).posts[post_id]                      # what the claim persisted
            seen.update(state=claimed.state, reason=claimed.error_reason, sent=claimed.sent_content)
            led_.posts[post_id] = led_.posts[post_id].model_copy(update={
                "state": PostState.submitted, "submission_id": "s1",
                "public_url": "https://www.instagram.com/reel/AAA/"})
            return led_

    mocker.patch.object(run, "get_poster", return_value=_Poster())
    run.publish_due(cfg, now=iso_z(NOW))
    held = Ledger.load(cfg).posts["p1"]
    assert not seen and held.state is PostState.queued
    assert held.error_reason == "tags_incomplete: 2/3 (active on instagram; 3 name this clip; not counted yet)"
    measure(cfg, Platform.instagram, TAGS[2], 100, now=NOW)               # the next remesure lands
    run.publish_due(cfg, now=iso_z(NOW + timedelta(seconds=30)))
    assert seen == {"state": PostState.submitting, "reason": None, "sent": SENTENCE + "\n" + " ".join(TAGS)}
    assert Ledger.load(cfg).posts["p1"].state is PostState.published


def test_names_active_only_on_another_platform_do_not_count(tmp_path, monkeypatch, mocker):
    from fanops.post.run import publish_due
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led, post = _post(cfg, platform=Platform.tiktok)
    name_tags(cfg, led, post, TAGS)
    for tag in TAGS:
        measure(cfg, Platform.instagram, tag, 500, now=NOW)                 # loud on Instagram, unmeasured on TikTok
    sent = _wire(mocker)
    publish_due(cfg, now=iso_z(NOW))
    assert sent == []
    reason = Ledger.load(cfg).posts["p1"].error_reason
    assert reason == "tags_incomplete: 0/3 (active on tiktok; 3 name this clip; not counted yet)"


def test_the_claim_decides_again_with_fresh_reads(tmp_path, monkeypatch, mocker):
    """A post that qualified when publish_due judged it, but not when it is claimed, is held by the claim."""
    from fanops.accounts import Accounts
    from fanops.post.run import _publish_one
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led, post = _post(cfg)
    qualify(cfg, led, post, TAGS[:2], now=NOW)
    sent = _wire(mocker)
    tally = {}
    assert _publish_one(cfg, "p1", "postiz", accounts=Accounts.load(cfg), _tally=tally, due_cutoff=NOW) is None
    held = Ledger.load(cfg).posts["p1"]
    assert sent == [] and tally == {"tags_incomplete": 1}
    assert held.state is PostState.queued and held.error_reason.startswith("tags_incomplete: 2/3")


def test_an_earlier_refusal_keeps_its_reason(tmp_path, monkeypatch, mocker):
    """A queued post that already carries a real submission id is the claim's to refuse, not the tags'."""
    from fanops.post.run import publish_due
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led, _post_row = _post(cfg)
    led.posts["p1"].submission_id = "postiz_real_1"
    led.save()
    sent = _wire(mocker)
    publish_due(cfg, now=iso_z(NOW))
    saved = Ledger.load(cfg).posts["p1"]
    assert sent == [] and saved.error_reason.startswith("publish skipped: already submitted as postiz_real_1")


def test_publish_now_returns_the_hold_reason(tmp_path, monkeypatch, mocker):
    from fanops.studio.actions_publish import publish_now
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    led, post = _post(cfg)
    qualify(cfg, led, post, TAGS[:1])                # measured on the real clock: publish_now reads that clock
    sent = _wire(mocker)
    res = publish_now(cfg, "p1", confirmed=True)
    assert not res.ok and "is held" in res.error and "tags_incomplete: 1/3" in res.error
    assert sent == [] and Ledger.load(cfg).posts["p1"].state is PostState.queued


def test_the_schedule_row_shows_the_hold(tmp_path):
    from fanops.studio.views_schedule import schedule_rows
    cfg = Config(root=tmp_path)
    led, post = _post(cfg, when=NOW + timedelta(days=1))
    qualify(cfg, led, post, TAGS[:2], now=NOW)
    row = next(r for r in schedule_rows(Ledger.load(cfg), cfg, now=NOW) if r.post_id == "p1")
    assert row.blocked_reason == "tags_incomplete: 2/3 (active on instagram; 2 name this clip; too few names)"
    assert row.caption == SENTENCE + "\n" + " ".join(TAGS[:2]) and row.lane != "inflight"


# ---- the decision itself ----

def test_tag_line_ranks_by_the_platform_number_and_drops_the_artist_name(tmp_path, monkeypatch):
    from fanops.tag_line import load_reads, tag_line
    monkeypatch.setenv("FANOPS_ARTIST_NAME", "Moh Flow")
    cfg = Config(root=tmp_path)
    led, post = _post(cfg, platform=Platform.youtube)
    qualify(cfg, led, post, ["#mohflow", "#b", "#a", "#c", "#quiet"], values=[999, 7, 7, 9, 0], now=NOW)
    line = tag_line(cfg, led, post, reads=load_reads(cfg), now=NOW)
    assert line == (["#c", "#a", "#b"], None)                              # 9, then the 7s by name; 0 is not active


def test_tiktok_ranks_by_new_videos_per_day_whatever_the_reading_gap(tmp_path):
    """NEGATIVE CONTROL. TikTok's number was the net new videos between two readings however far apart they
    were, so a tag read a week apart outranked a busier one read a day apart: +70 in 7 days (10 a day) beat
    +20 in a day (20 a day)."""
    from fanops.tag_line import tag_line
    cfg = Config(root=tmp_path)
    led, post = _post(cfg, platform=Platform.tiktok)
    name_tags(cfg, led, post, ["#week", "#day20", "#day15", "#day12"])
    at = NOW - timedelta(hours=1)

    def pair(days, grew):
        return {"measured_at": iso_z(at), "videos": 1000.0 + grew,
                "prev": {"measured_at": iso_z(at - timedelta(days=days)), "videos": 1000.0}}
    (cfg.control / "tag_activity.json").write_text(json.dumps({"tiktok": {
        "#week": pair(7, 70), "#day20": pair(1, 20), "#day15": pair(1, 15), "#day12": pair(1, 12)}}))
    assert tag_line(cfg, led, post, now=NOW).tags == ["#day20", "#day15", "#day12"]


def test_tag_line_holds_until_the_clip_is_judged_for_this_catalog(tmp_path):
    from fanops.tag_line import tag_line
    cfg = Config(root=tmp_path)
    led, post = _post(cfg)
    qualify(cfg, led, post, TAGS, now=NOW)
    rel = cfg.control / "clip_tag_relevance.json"
    table = json.loads(rel.read_text())
    table["clip_p1"]["catalog_at"] = "2026-01-01T00:00:00Z"               # judged against an older catalog
    rel.write_text(json.dumps(table))
    assert tag_line(cfg, led, post, now=NOW).reason == "tags_incomplete: 0/3 (clip relevance not judged yet)"


def test_a_stale_measurement_is_not_activity(tmp_path):
    from fanops.tag_line import tag_line
    cfg = Config(root=tmp_path)
    led, post = _post(cfg)
    qualify(cfg, led, post, TAGS, now=NOW - timedelta(days=8))
    assert tag_line(cfg, led, post, now=NOW).reason == "tags_incomplete: 0/3 (active on instagram; 3 name this clip; counts expired)"


# ---- the hold's cause: one stable phrase, from the tag files only (Unit: tag-source-health) ----

def _ago(**kw) -> str:
    return iso_z(NOW - timedelta(**kw))


_ZERO = {"measured_at": _ago(hours=1), "videos": 1000.0, "prev": {"measured_at": _ago(hours=25), "videos": 1000.0}}
_FIRST = {"measured_at": _ago(hours=1), "videos": 1000.0}                    # a first reading: no baseline yet
_STALE = {"measured_at": _ago(days=8), "videos": 1000.0}
_FAILED = {"failed": {"reason": "shape", "at": _ago(hours=1)}}
_STOP = {"until": _ago(hours=1), "reason": "blocked", "since": _ago(hours=25), "streak": 2}   # ran out, not cleared
_CAUSE_CASES = {                                                            # platform, tag_activity.json, the cause
    "stop": ("tiktok", {"holds": {"tiktok": _STOP}}, "tiktok counting stopped: blocked"),
    "stop_first": ("youtube", {"holds": {"youtube": dict(_STOP, reason="quota_exhausted", until=_ago(hours=-1))},
                               "sources": {"youtube": {"key_missing": True}}}, "youtube counting stopped: quota_exhausted"),
    "key": ("youtube", {"sources": {"youtube": {"key_missing": True}}}, "youtube key missing"),
    "count_failed": ("tiktok", {"tiktok": {TAGS[0]: _FAILED, TAGS[1]: _STALE}}, "some names could not be counted"),
    "stale": ("tiktok", {"tiktok": {TAGS[0]: _STALE, TAGS[1]: _FIRST}}, "counts expired"),
    "never": ("tiktok", {"tiktok": {TAGS[0]: _FIRST, TAGS[1]: _ZERO}}, "not counted yet"),
    "no_baseline": ("tiktok", {"tiktok": {t: _FIRST for t in TAGS[:2]} | {TAGS[2]: _ZERO}},
                    "waiting for a second count"),
    "zero": ("tiktok", {"tiktok": {t: _ZERO for t in TAGS}}, "no new videos"),
    "stop_but_counted": ("tiktok", {"holds": {"tiktok": _STOP}, "tiktok": {t: _ZERO for t in TAGS}}, "no new videos"),
}


def test_each_hold_cause_and_the_order_they_are_named_in(tmp_path):
    """A held line names why its names show no number: a platform's stop or YouTube's missing key while a name is
    unmeasured, then the names' own reasons (failed, expired, never counted, waiting for a second count), and last a
    counted zero. A stop is named until a count clears it, not only while it runs."""
    from fanops.tag_line import tag_line
    for case, (plat, store, cause) in _CAUSE_CASES.items():
        cfg = Config(root=tmp_path / case)
        led, post = _post(cfg, platform=Platform(plat))
        name_tags(cfg, led, post, TAGS)
        (cfg.control / "tag_activity.json").write_text(json.dumps(store))
        assert tag_line(cfg, led, post, now=NOW).reason == \
            f"tags_incomplete: 0/3 (active on {plat}; 3 name this clip; {cause})", case


def test_instagram_holds_name_a_missing_reel_or_date(tmp_path):
    from fanops.tag_line import tag_line
    fresh = _ago(hours=1)
    for case, rec, cause in (("noreel", {"measured_at": fresh, "play_count": 40.0}, "no recent reels"),
                             ("undated", {"measured_at": fresh, "current_top_reel_play_max_7d": 5.0}, "counts undated")):
        cfg = Config(root=tmp_path / case)
        led, post = _post(cfg)
        name_tags(cfg, led, post, TAGS)
        cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
        cfg.hashtags_path.write_text(json.dumps({t: {"graph_id": t[1:], **rec} for t in TAGS}))
        assert tag_line(cfg, led, post, now=NOW).reason == \
            f"tags_incomplete: 0/3 (active on instagram; 3 name this clip; {cause})", case


def test_a_held_posts_text_stays_the_same_until_its_cause_changes(tmp_path):
    """NEGATIVE CONTROL. Text carrying a time or a moving count would change on every tick, and `_hold_due_sends`
    rewrites the ledger and logs a line for each held post whose text changed. Two ticks 40 minutes apart, one more
    name counted in between, the same state class: the same text. The same holds across a stop running out."""
    from fanops.tag_line import tag_line
    cfg = Config(root=tmp_path)
    led, post = _post(cfg, platform=Platform.tiktok)
    name_tags(cfg, led, post, TAGS)
    act = cfg.control / "tag_activity.json"
    act.write_text(json.dumps({"tiktok": {TAGS[0]: _FIRST}}))
    first = tag_line(cfg, led, post, now=NOW).reason
    act.write_text(json.dumps({"tiktok": {TAGS[0]: _FIRST, TAGS[1]: dict(_FIRST, measured_at=iso_z(NOW))}}))
    assert tag_line(cfg, led, post, now=NOW + timedelta(minutes=40)).reason == first
    assert first == "tags_incomplete: 0/3 (active on tiktok; 3 name this clip; not counted yet)"
    act.write_text(json.dumps({"holds": {"tiktok": dict(_STOP, until=_ago(hours=-1))}}))
    running = tag_line(cfg, led, post, now=NOW).reason
    assert tag_line(cfg, led, post, now=NOW + timedelta(hours=2)).reason == running        # it ran out meanwhile
    assert running.endswith("; tiktok counting stopped: blocked)")


def test_every_cause_keeps_the_hold_kind_and_reads_as_a_hold():
    """The leading token and n/3 never move: the tally key, the run.log outcome, reconcile's prefix check and the
    Studio error text read every new phrase as the same hold."""
    from fanops.post.run import _hold_kind
    from fanops.reconcile import _AWAITING_PERMALINK_PREFIX
    from fanops.studio.views_posted import operator_error
    causes = [c for _p, _s, c in _CAUSE_CASES.values()] + ["too few names", "no recent reels", "counts undated"]
    for cause in causes:
        text = f"tags_incomplete: 1/3 (active on youtube; 12 name this clip; {cause})"
        assert _hold_kind(text) == "tags_incomplete"
        assert not text.startswith(_AWAITING_PERMALINK_PREFIX)
        assert operator_error(text).startswith("tags_incomplete: 1/3 (active on youtube")


def test_compose_strips_every_stored_hash_and_places_the_line_per_platform():
    from fanops.caption_compose import compose_posted_caption
    assert compose_posted_caption("Line one #old", ["#a", "#b", "#c"]) == "Line one\n#a #b #c"
    assert compose_posted_caption("Line one #old", ["#a", "#b", "#c"], youtube=True) == "#a #b #c\nLine one"
    assert compose_posted_caption("#only #hashes", []) == ""
    again = compose_posted_caption("Line one\n#a #b #c", ["#a", "#b", "#c"])
    assert again == "Line one\n#a #b #c"                                   # a composed string composes to itself


def test_tag_line_reads_no_post_outcome():
    """Attribution severance: a tag's worth is the platform's own number, never a post that carried it."""
    text = (Path(__file__).resolve().parents[1] / "src" / "fanops" / "tag_line.py").read_text()
    read = {n.attr for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Attribute)}
    assert not read & {"hashtags", "metrics", "metrics_series", "sent_content"}
    assert "lift_score" not in text and "fanops.track" not in text


# ---- relevance: once per clip per catalog, catalog names only ----

def _unsent_clips(cfg, n=2):
    for i in range(n):
        _post(cfg, pid=f"p{i}", when=NOW + timedelta(hours=i + 1), state=PostState.awaiting_approval)
    side = cfg.control / "source_tag_locks.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(json.dumps({"src_1": {"catalog": ["#mohflow", "#arabrap", "#damascus"],
                                          "catalog_at": CATALOG_AT}}))


def test_relevance_is_judged_once_per_clip_and_renominate_reopens_it(tmp_path, monkeypatch):
    from fanops.source_tags_sidecar import clear_catalog_at
    from fanops.tag_line import judge_relevance_if_due, load_relevance
    monkeypatch.setenv("FANOPS_ARTIST_NAME", "Moh Flow")
    cfg = Config(root=tmp_path)
    _unsent_clips(cfg)
    calls = []

    def judge(source, catalog, windows):
        calls.append((source.id, list(catalog), sorted(windows)))
        return {cid: ["#arabrap"] for cid in windows}

    assert judge_relevance_if_due(cfg, judge_fn=judge, now=NOW) == {"source": "src_1", "clips": 2}
    assert calls == [("src_1", ["#arabrap", "#damascus"], ["clip_p0", "clip_p1"])]   # the artist name is never offered
    assert judge_relevance_if_due(cfg, judge_fn=judge, now=NOW) == {}                # cached: no second call
    assert len(calls) == 1
    assert clear_catalog_at(cfg, "src_1") is True
    side = cfg.control / "source_tag_locks.json"
    row = json.loads(side.read_text())["src_1"]
    assert "catalog_at" not in row and row["catalog"]                                 # the walk names it again
    row["catalog_at"] = "2026-12-20T00:00:00Z"
    side.write_text(json.dumps({"src_1": row}))
    judge_relevance_if_due(cfg, judge_fn=judge, now=NOW)
    assert len(calls) == 2
    assert load_relevance(cfg)["clip_p0"] == {"catalog_at": "2026-12-20T00:00:00Z", "tags": ["#arabrap"],
                                              "judged_at": iso_z(NOW)}


def test_relevance_keeps_catalog_names_only(tmp_path, monkeypatch):
    from fanops.tag_line import judge_relevance_if_due, load_relevance
    monkeypatch.setenv("FANOPS_ARTIST_NAME", "Moh Flow")
    cfg = Config(root=tmp_path)
    _unsent_clips(cfg)

    def judge(source, catalog, windows):
        return {"clip_p0": ["#invented", "#mohflow", "#damascus", "#Damascus"]}         # clip_p1 left out

    judge_relevance_if_due(cfg, judge_fn=judge, now=NOW)
    rel = load_relevance(cfg)
    assert rel["clip_p0"]["tags"] == ["#damascus"] and rel["clip_p1"]["tags"] == []


def test_judge_reads_the_whole_clip_not_the_stored_excerpt(tmp_path):
    """Canary U5 B2: the stored excerpt stops at 240 chars, so a name said later in the clip ("Help. Tori
    shot Meg.") never reached the judge and the post held. The judge reads the whole cut, nothing past it."""
    from fanops.tag_line import judge_relevance_if_due
    from tests.fixtures.speech_segments import talk_seg
    cfg = Config(root=tmp_path)
    _unsent_clips(cfg, n=1)
    led = Ledger.load(cfg)
    lead = " ".join(["word"] * 60)                                        # 299 chars said before the name
    led.sources["src_1"] = led.sources["src_1"].model_copy(update={"duration": 20.0, "transcript": [
        talk_seg(lead, start=0.0, end=5.0), talk_seg("Help. Tori shot Meg.", start=5.0, end=7.0),
        talk_seg("after the cut", start=8.0, end=9.0)]})
    led.save()
    seen = {}

    def judge(source, catalog, windows):
        seen.update(windows)
        return {}

    assert judge_relevance_if_due(cfg, judge_fn=judge, now=NOW) == {"source": "src_1", "clips": 1}
    assert seen == {"clip_p0": f"{lead} Help. Tori shot Meg."}


def test_judge_reads_the_stored_excerpt_when_the_clip_has_no_trusted_speech(tmp_path):
    from fanops.tag_line import judge_relevance_if_due
    cfg = Config(root=tmp_path)
    _unsent_clips(cfg, n=1)                                               # the source carries no transcript
    seen = {}

    def judge(source, catalog, windows):
        seen.update(windows)
        return {}

    judge_relevance_if_due(cfg, judge_fn=judge, now=NOW)
    assert seen == {"clip_p0": SENTENCE}


def test_relevance_failure_stamps_only_the_source_and_never_raises(tmp_path):
    from fanops.tag_line import judge_relevance_if_due, load_relevance
    cfg = Config(root=tmp_path)
    _unsent_clips(cfg)

    def judge(source, catalog, windows):
        raise RuntimeError("model down")

    assert judge_relevance_if_due(cfg, judge_fn=judge, now=NOW) == {"error": "RuntimeError"}
    assert load_relevance(cfg) == {"src_1": {"judge_failed_at": iso_z(NOW)}}        # no judgment, only the stamp


def _two_sources(cfg):
    """src_a's unsent post is due first, src_b's an hour later: both catalogued, neither judged."""
    _post(cfg, pid="pa", sid="src_a", when=NOW + timedelta(hours=1), state=PostState.awaiting_approval)
    _post(cfg, pid="pb", sid="src_b", when=NOW + timedelta(hours=2), state=PostState.awaiting_approval)
    side = cfg.control / "source_tag_locks.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    row = {"catalog": ["#arabrap", "#damascus"], "catalog_at": CATALOG_AT}
    side.write_text(json.dumps({"src_a": row, "src_b": row}))


def test_a_failing_judge_waits_and_the_next_source_is_judged(tmp_path):
    """Negative control: a judge call that fails for the source's own reason (a schema error) stamps the source
    `judge_failed_at`; the next tick judges the next soonest-due source, one call per tick, and the failed one
    is judged again once RETRY_AFTER has passed. Fails on 3ad9adb2: the soonest-due source was judged, failed
    and was judged again on every tick, so no other source's clips were ever judged."""
    from fanops.llm_errors import LlmSchemaError
    from fanops.source_tags_sidecar import RETRY_AFTER
    from fanops.tag_line import judge_relevance_if_due, load_relevance
    cfg = Config(root=tmp_path)
    _two_sources(cfg)
    calls = []

    def judge(source, catalog, windows):
        calls.append(source.id)
        if source.id == "src_a":
            raise LlmSchemaError("relevance reply has no clips list (NoneType)")
        return {cid: ["#arabrap"] for cid in windows}

    assert judge_relevance_if_due(cfg, judge_fn=judge, now=NOW) == {"error": "LlmSchemaError"}
    assert load_relevance(cfg) == {"src_a": {"judge_failed_at": iso_z(NOW)}}
    assert judge_relevance_if_due(cfg, judge_fn=judge, now=NOW + timedelta(minutes=1)) == {"source": "src_b",
                                                                                         "clips": 1}
    assert judge_relevance_if_due(cfg, judge_fn=judge, now=NOW + RETRY_AFTER - timedelta(minutes=1)) == {}
    assert calls == ["src_a", "src_b"]                                                # a minute short: A waits
    assert judge_relevance_if_due(cfg, judge_fn=judge, now=NOW + RETRY_AFTER + timedelta(minutes=1)) == {
        "error": "LlmSchemaError"}
    assert calls == ["src_a", "src_b", "src_a"]


def test_a_landed_judgment_clears_the_failed_stamp(tmp_path):
    """Positive control: once RETRY_AFTER has passed, a judgment of the stamped source lands and drops its
    `judge_failed_at`."""
    from fanops.source_tags_sidecar import RETRY_AFTER
    from fanops.tag_line import judge_relevance_if_due, load_relevance
    cfg = Config(root=tmp_path)
    _unsent_clips(cfg)

    def broken(source, catalog, windows):
        raise RuntimeError("model down")

    def judge(source, catalog, windows):
        return {cid: ["#arabrap"] for cid in windows}

    assert judge_relevance_if_due(cfg, judge_fn=broken, now=NOW) == {"error": "RuntimeError"}
    later = NOW + RETRY_AFTER + timedelta(minutes=1)
    assert judge_relevance_if_due(cfg, judge_fn=judge, now=later) == {"source": "src_1", "clips": 2}
    assert sorted(load_relevance(cfg)) == ["clip_p0", "clip_p1"]


def test_a_rate_limited_judge_stamps_nothing(tmp_path):
    """Positive control: the LLM's rate or quota is not the source's failure. Nothing is stamped, so the next tick
    judges the same source again: the breaker, not a stamp, holds the calls."""
    from fanops.llm_errors import LlmRateLimitError
    from fanops.tag_line import judge_relevance_if_due, relevance_path
    cfg = Config(root=tmp_path)
    _unsent_clips(cfg)
    calls = []

    def refused(source, catalog, windows):
        calls.append(source.id)
        raise LlmRateLimitError("claude rate-limited (status=429) after 4 retries: Error: usage limit")

    assert judge_relevance_if_due(cfg, judge_fn=refused, now=NOW) == {"error": "LlmRateLimitError"}
    assert not relevance_path(cfg).exists()
    assert judge_relevance_if_due(cfg, judge_fn=refused, now=NOW + timedelta(minutes=1)) == {
        "error": "LlmRateLimitError"}
    assert calls == ["src_1", "src_1"]


def test_a_tripped_breaker_holds_the_judge_without_spawning_claude(tmp_path, mocker, monkeypatch):
    """The real judge waits on the root's rate-limit breaker: no claude, no relevance written, no error line (the
    breaker logged its trip once). Fails on 00b2777c: the judge reached the LLM every tick and logged an error."""
    import pytest
    from fanops.llm import claude_json
    from fanops.llm_errors import LlmRateLimitError
    from fanops.tag_line import judge_relevance_if_due, relevance_path
    from claude_fakes import claude, outcomes
    monkeypatch.setattr("fanops.tag_line._judge", _real_judge)
    cfg = Config(root=tmp_path)
    _unsent_clips(cfg)
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", {"type": "object"}, cfg=cfg)
    before = len(spawns)
    assert judge_relevance_if_due(cfg, now=NOW) == {"error": "LlmCallHeldError"}
    assert len(spawns) == before and not relevance_path(cfg).exists()
    assert outcomes(cfg, "tag_relevance") == []


# ---- the verb ----

def test_renominate_verb_reopens_one_source(tmp_path, monkeypatch):
    from fanops.cli import main
    monkeypatch.setenv("FANOPS_ROOT", str(tmp_path))
    cfg = Config(root=tmp_path)
    side = cfg.control / "source_tag_locks.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(json.dumps({"src_1": {"catalog": ["#arabrap"], "catalog_at": CATALOG_AT, "lock": []}}))
    assert main(["hashtags", "renominate", "src_1"]) == 0
    assert json.loads(side.read_text()) == {"src_1": {"catalog": ["#arabrap"], "lock": []}}
    assert main(["hashtags", "renominate", "src_1"]) == 1                 # nothing left to re-open
    assert main(["hashtags", "renominate", "nope"]) == 1


# ---- the surfaces around the hold ----

def test_doctor_does_not_count_a_held_post_as_backlog(tmp_path):
    from fanops import doctor
    cfg = Config(root=tmp_path)
    _post(cfg, when=datetime.now(timezone.utc) - timedelta(hours=6))
    c = doctor._daemon_liveness_check(
        cfg, status_reader=lambda _c, _i: {"installed": True, "loaded": True, "verdict": "ok",
                                           "heartbeat_age_s": 30})
    assert c["ok"] is True


def test_approve_with_an_unchanged_sentence_is_not_an_edit(tmp_path):
    from fanops.studio.actions_approve import approve_with_edits
    from fanops.studio.views_review import _surface
    cfg = Config(root=tmp_path)
    led, post = _post(cfg, caption=SENTENCE + " #stale", state=PostState.awaiting_approval,
                      when=NOW + timedelta(days=1))
    qualify(cfg, led, post, TAGS)
    surface = _surface(post, persona=None, now=NOW, cfg=cfg, led=led)
    assert surface.caption == SENTENCE
    assert surface.approve_caption == SENTENCE + "\n" + " ".join(TAGS)
    res = approve_with_edits(cfg, "p1", caption=surface.caption, now=NOW)
    assert res.ok
    saved = Ledger.load(cfg).posts["p1"]
    assert saved.state is PostState.queued and saved.edited_at is None and saved.caption == SENTENCE + " #stale"


def test_a_held_post_is_never_read_as_a_failure(tmp_path, monkeypatch, mocker):
    """Ruling 2: the hold rides error_reason on a QUEUED post. No error surface may count it, bucket it,
    retry it or reconcile it."""
    from fanops import digest
    from fanops.post.publish_requeue import (_heal_obsolete_failed_for_daemon, _requeue_rate_limited_for_daemon,
                                             _requeue_transient_failed_for_daemon)
    from fanops.post.run import publish_due
    from fanops.reconcile import reconcile_due
    from fanops.studio.views_common import is_transient_failure
    from fanops.studio.views_posted import classify_post_delivery, posted_library
    from fanops.studio.views_schedule import inflight_watch
    _live(monkeypatch)
    cfg = Config(root=tmp_path)
    _post(cfg)
    _wire(mocker)
    publish_due(cfg, now=iso_z(NOW))
    led = Ledger.load(cfg)
    held = led.posts["p1"]
    assert held.state is PostState.queued and held.error_reason.startswith("tags_incomplete")
    assert held.error_kind is None and not is_transient_failure(held)
    assert classify_post_delivery(held) == "queued"
    assert digest._failures(led) == [] and digest._needs_reconcile(led) == []
    assert posted_library(led, cfg, delivery="failed") == [] and posted_library(led, cfg, delivery="all") == []
    assert inflight_watch(led, cfg, now=NOW) == []
    assert _requeue_transient_failed_for_daemon(cfg) == 0 and _requeue_rate_limited_for_daemon(cfg) == 0
    assert _heal_obsolete_failed_for_daemon(cfg) == 0
    poll = mocker.patch("requests.get", side_effect=AssertionError("a held post is never polled"))
    reconcile_due(cfg)
    assert poll.call_count == 0
    after = Ledger.load(cfg).posts["p1"]
    assert (after.state, after.error_reason, after.error_kind) == (held.state, held.error_reason, None)


# ---- demand: what the Instagram remesure keeps fresh (Unit: ig-tag-freshness) ----

def test_demand_counts_the_unsent_posts_on_one_platform(tmp_path):
    from fanops.tag_line import demand
    cfg = Config(root=tmp_path)
    for pid, platform, state in (("p1", Platform.instagram, PostState.queued),
                                 ("p2", Platform.instagram, PostState.awaiting_approval),
                                 ("p3", Platform.instagram, PostState.rejected),
                                 ("p4", Platform.tiktok, PostState.queued)):
        led, post = _post(cfg, pid=pid, platform=platform, state=state)
        name_tags(cfg, led, post, ["#arabrap"])
    led = Ledger.load(cfg)
    assert demand(cfg, led, "instagram") == {"#arabrap": 2}
    assert demand(cfg, led, Platform.tiktok) == {"#arabrap": 1}


def test_demand_counts_only_names_judged_for_this_catalog(tmp_path, monkeypatch):
    """The names `tag_line` would rank: on the catalog, judged against this catalog, the artist's name removed."""
    from fanops.tag_line import demand
    monkeypatch.setenv("FANOPS_ARTIST_NAME", "Moh Flow")
    cfg = Config(root=tmp_path)
    led, p1 = _post(cfg, pid="p1")
    name_tags(cfg, led, p1, ["#mohflow", "#arabrap"], named=["#mohflow", "#arabrap", "#offcatalog"])
    led, p2 = _post(cfg, pid="p2")
    name_tags(cfg, led, p2, ["#damascus"])
    rel = cfg.control / "clip_tag_relevance.json"
    table = json.loads(rel.read_text())
    table["clip_p2"]["catalog_at"] = "2026-01-01T00:00:00Z"               # judged against an older catalog
    rel.write_text(json.dumps(table))
    assert demand(cfg, Ledger.load(cfg), "instagram") == {"#arabrap": 1}


def test_demand_names_what_the_tag_line_ranks(tmp_path):
    """Once every demanded name is active, each post's line is exactly the names it was counted for."""
    from fanops.tag_line import demand, load_reads, tag_line
    cfg = Config(root=tmp_path)
    led, p1 = _post(cfg, pid="p1")
    name_tags(cfg, led, p1, ["#a", "#b", "#c"])
    led, p2 = _post(cfg, pid="p2")
    name_tags(cfg, led, p2, ["#b", "#c", "#d"])
    led = Ledger.load(cfg)
    want = demand(cfg, led, "instagram")
    assert want == {"#a": 1, "#b": 2, "#c": 2, "#d": 1}
    for i, tag in enumerate(sorted(want)):
        measure(cfg, "instagram", tag, 10.0 * (i + 1), now=NOW)
    reads = load_reads(cfg)
    assert tag_line(cfg, led, led.posts["p1"], reads=reads, now=NOW) == (["#c", "#b", "#a"], None)
    assert tag_line(cfg, led, led.posts["p2"], reads=reads, now=NOW) == (["#d", "#c", "#b"], None)
