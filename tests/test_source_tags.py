# tests/test_source_tags.py
"""HV1-SCRAPE-COMPLETE: Safari scrape completes the lock; Graph ranks, never vetoes."""
from __future__ import annotations
import inspect
import json
from functools import partial
from types import SimpleNamespace

import pytest

from fanops.caption import request_captions
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ig_hashtag_scrape import ScrapeUnavailable, search_hashtags_scrape
from fanops.source_tags_scrape import ensure_source_lock
from fanops.source_tags_sidecar import SOURCE_TAG_LOCKS_NAME, load_source_tag_locks, source_tag_locks_path
from fanops.source_tags_walk import lock_ready_sources
from fanops.studio.actions_edit import regenerate_caption
from hashtag_scrape_fakes import _FakeClient, _Media


class _Hit:
    def __init__(self, name, id=None, media_count=None):
        self.name = name
        self.id = id
        self.media_count = media_count


class _SearchClient(_FakeClient):
    def __init__(self, search_by_query, **kw):
        super().__init__(**kw)
        self.search_by_query = dict(search_by_query)
        self.search_calls: list[str] = []

    def search_hashtags(self, query):
        self.search_calls.append(query)
        return list(self.search_by_query.get(query, []))


def _src(sid="src_1", title="a session", language="en", transcript=None):
    return SimpleNamespace(id=sid, title=title, language=language, transcript=transcript)


def _cfg(tmp_path):
    return Config(root=tmp_path)


def _ok_graph(metric=10.0, missing=()):
    miss = {f"#{n.lstrip('#')}" for n in missing}

    def resolve(_cfg, tag):
        n = tag if str(tag).startswith("#") else f"#{tag}"
        if n in miss:
            return None
        return f"gid-{n}"

    def measure(_cfg, hid):
        return metric, {}

    return {"resolve_fn": resolve, "measure_fn": measure}


def test_siblings_not_on_pile(tmp_path):
    cfg = _cfg(tmp_path)
    client = _SearchClient({
        "music": [_Hit("incomplete"), _Hit("full", id="ig-1", media_count=99), _Hit(None)],
    })
    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda _s, _e: ["music"],
                       **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["pile"] == ["#music"]
    assert "#incomplete" not in rec["pile"]
    assert "#full" not in rec["pile"]
    assert rec["lock"] == []
    assert rec["researched_at"]
    assert not cfg.hashtags_path.exists()


def test_produce_lock_caps_twelve_by_play_rank(tmp_path):
    cfg = _cfg(tmp_path)
    names = [f"t{i}" for i in range(16)]
    search = {n: [_Hit(n)] for n in names}
    media = {f"#{n}": [_Media(1, "", play_count=i + 1)] for i, n in enumerate(names)}
    client = _SearchClient(search, media_by_tag=media)
    ensure_source_lock(cfg, _src(), client=client,
                       research_fn=lambda _s, _e: names, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["pile"] == [f"#t{i}" for i in range(12)]
    assert rec["lock"] == [f"#t{i}" for i in range(11, -1, -1)]
    assert rec.get("catalog") == [f"#t{i}" for i in range(12)]
    assert rec.get("catalog_at")
    assert "quality_pass" not in rec
    assert "#t15" not in rec["lock"]


def test_produce_lock_follows_play_rank(tmp_path):
    cfg = _cfg(tmp_path)
    client = _SearchClient(
        {"low": [_Hit("low")], "high": [_Hit("high")]},
        media_by_tag={
            "#low": [_Media(1, "", play_count=1)],
            "#high": [_Media(1, "", play_count=9000)],
        },
    )
    ensure_source_lock(cfg, _src(), client=client,
                       research_fn=lambda *_a: ["low", "high"],
                       **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["lock"] == ["#high", "#low"]
    assert rec.get("catalog") == ["#low", "#high"]
    assert rec.get("catalog_at")
    assert "quality_pass" not in rec


def test_shortlist_names_candidates_from_title_and_transcript(mocker, tmp_path):
    """The nominator reads THIS video's title and transcript and returns hashtag names only."""
    captured = {}
    from claude_fakes import answer
    names = ["Tory Lanez", "#MeganTheeStallion", "#torylanez", 7, ""] + [f"#t{i}" for i in range(14)]

    class R:
        returncode = 0
        stdout = answer({"names": names})
        stderr = ""

    def fake_run(cmd, **kw):
        captured["prompt"] = json.loads(kw["input"])["message"]["content"][-1]["text"]
        captured["schema"] = json.loads(cmd[cmd.index("--json-schema") + 1])
        return R()

    mocker.patch("fanops.llm.subprocess.run", side_effect=fake_run)
    from fanops.source_tags_shortlist import shortlist_source_tags
    src = _src(title="Narrated breakdown of a trial", language="en")
    out = shortlist_source_tags(src, "the jury heard Tory Lanez testify", cfg=_cfg(tmp_path))
    assert out == ["#torylanez", "#megantheestallion"] + [f"#t{i}" for i in range(10)]
    assert set(captured["schema"]["properties"]) == {"names"}
    p = captured["prompt"]
    assert "title: Narrated breakdown of a trial\n" in p
    assert "language: en\n" in p
    assert "transcript: the jury heard Tory Lanez testify\n" in p
    assert "Instagram, TikTok or YouTube" in p
    assert "catalog" not in p.lower()
    assert "mild to provocative" not in p.lower()


def test_slogan_leftover_without_catalog_is_rejudged(tmp_path):
    cfg = _cfg(tmp_path)
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        "src_1": {
            "pile": ["#whichwayamifacing", "#dontlookweirdbro"],
            "verified": ["#whichwayamifacing", "#dontlookweirdbro"],
            "measurements": {
                "#whichwayamifacing": {"play_count": 8.0},
                "#dontlookweirdbro": {"play_count": 8.0},
            },
            "remaining": ["#whichwayamifacing", "#dontlookweirdbro"],
            "lock": [],
        }
    }))
    calls = {"n": 0}

    def research(_s, _e):
        calls["n"] += 1
        return ["rickross", "hiphop"]

    client = _SearchClient(
        {"rickross": [_Hit("rickross")], "hiphop": [_Hit("hiphop")]},
        media_by_tag={
            "#rickross": [_Media(1, "", play_count=8)],
            "#hiphop": [_Media(1, "", play_count=8)],
        },
    )
    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert calls["n"] == 1
    assert rec["pile"] == ["#rickross", "#hiphop"]
    assert rec["lock"] == ["#hiphop", "#rickross"]
    assert rec.get("catalog") == ["#rickross", "#hiphop"]
    assert rec.get("catalog_at")
    assert "quality_pass" not in rec
    assert rec["researched_at"]


def test_unfinished_with_catalog_does_not_reshortlist(tmp_path):
    cfg = _cfg(tmp_path)
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        "src_1": {
            "pile": ["#rickross", "#hiphop"],
            "verified": ["#rickross"],
            "remaining": ["#hiphop"],
            "lock": [],
            "catalog": ["#rickross", "#hiphop"],
            "catalog_at": "2026-08-19T13:15:49.118016Z",
            "measurements": {"#rickross": {"play_count": 8.0}},
        }
    }))
    calls = {"n": 0}

    def research(_s, _e):
        calls["n"] += 1
        return ["nope"]

    client = _SearchClient(
        {"hiphop": [_Hit("hiphop")], "rickross": [_Hit("rickross")]},
        media_by_tag={"#hiphop": [_Media(1, "", play_count=8)]},
    )
    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    assert calls["n"] == 0
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["pile"] == ["#rickross", "#hiphop"]
    assert rec["lock"] == ["#hiphop", "#rickross"]
    assert rec.get("catalog") == ["#rickross", "#hiphop"]
    assert rec.get("catalog_at")
    assert "quality_pass" not in rec


def test_researched_without_catalog_rejudges(tmp_path):
    """A researched row without catalog_at holds pre-nominator slogans: it researches again."""
    cfg = _cfg(tmp_path)
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        "src_1": {
            "pile": ["#whichwayamifacing"],
            "lock": ["#whichwayamifacing"],
            "researched_at": "2026-08-19T00:00:00Z",
        }
    }))
    calls = {"n": 0}

    def research(_s, _e):
        calls["n"] += 1
        return ["rickross"]

    client = _SearchClient(
        {"rickross": [_Hit("rickross")]},
        media_by_tag={"#rickross": [_Media(1, "", play_count=8)]},
    )
    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert calls["n"] == 1
    assert rec["lock"] == ["#rickross"]
    assert rec["pile"] == ["#rickross"]
    assert rec["catalog"] == ["#rickross"] and rec["catalog_at"]
    assert rec["researched_at"] != "2026-08-19T00:00:00Z"
    assert client.search_calls == ["rickross"]


def test_shortlist_names_feed_exact_search(tmp_path, mocker):
    from claude_fakes import answer

    class R:
        returncode = 0
        stdout = answer({"names": ["#rickross"]})
        stderr = ""

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    from fanops.source_tags_shortlist import shortlist_source_tags
    cfg = _cfg(tmp_path)
    client = _SearchClient(
        {"rickross": [_Hit("rickross")]},
        media_by_tag={"#rickross": [_Media(1, "", play_count=8)]},
    )
    ensure_source_lock(cfg, _src(title="Rick Ross"), client=client,
                       research_fn=partial(shortlist_source_tags, cfg=cfg), **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["lock"] == ["#rickross"]
    assert rec.get("catalog") == ["#rickross"]
    assert rec.get("catalog_at")
    assert rec["researched_at"]
    assert "quality_pass" not in rec
    assert client.search_calls == ["rickross"]
    assert "Rick Ross" not in client.search_calls
    assert "rick ross" not in client.search_calls


def test_lock_ready_reresearches_researched_row_without_catalog(tmp_path):
    """The walker does not skip a researched slogan row that has no catalog_at."""
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a", text="Rick Ross talks tiers")
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        "src_1": {
            "pile": ["#whichwayamifacing"],
            "lock": ["#whichwayamifacing"],
            "researched_at": "2026-08-19T00:00:00Z",
        }
    }))
    client = _SearchClient({"rickross": [_Hit("rickross")]},
                           media_by_tag={"#rickross": [_Media(1, "", play_count=8)]})
    lock_ready_sources(cfg, client=client, research_fn=lambda *_a: ["rickross"], **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["lock"] == ["#rickross"]
    assert rec["catalog"] == ["#rickross"]
    assert client.search_calls == ["rickross"]


def test_research_never_admits_the_artist_name_tag(tmp_path, monkeypatch):
    """The artist display-name and handle tags are no stranger's search: no Safari search, no pile slot."""
    monkeypatch.delenv("FANOPS_ARTIST_NAME", raising=False)
    cfg = _cfg(tmp_path)
    names = ("mohflow", "mohflowmusic", "torylanez")
    client = _SearchClient({n: [_Hit(n)] for n in names},
                           media_by_tag={f"#{n}": [_Media(1, "", play_count=9)] for n in names})
    ensure_source_lock(cfg, _src(), client=client,
                       research_fn=lambda *_a: ["#MohFlow", "mohflowmusic", "torylanez"],
                       **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["catalog"] == ["#torylanez"]
    assert rec["pile"] == ["#torylanez"]
    assert rec["lock"] == ["#torylanez"]
    assert client.search_calls == ["torylanez"]


def test_nominated_name_without_exact_hit_or_plays_never_locks(tmp_path):
    """Never invent: a nominated name reaches the lock only as an exact Safari hit with plays."""
    cfg = _cfg(tmp_path)
    client = _SearchClient(
        {"torylanezcase": [_Hit("torylanez")], "torylanez": [_Hit("torylanez")],
         "torylaneztrial": [_Hit("torylaneztrial")]},
        media_by_tag={"#torylanez": [_Media(1, "", play_count=50)],
                      "#torylaneztrial": [_Media(1, "", play_count=0)]},
    )
    ensure_source_lock(cfg, _src(), client=client,
                       research_fn=lambda *_a: ["#torylanezcase", "#torylanez", "#torylaneztrial"],
                       **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["lock"] == ["#torylanez"]
    assert rec["exact_miss"] == ["#torylanezcase"]
    assert rec["researched_at"]


def test_empty_title_search_does_not_stamp(tmp_path, mocker):
    called = {"n": 0}

    def fake_run(*_a, **_k):
        called["n"] += 1
        raise AssertionError("LLM must not run")

    mocker.patch("fanops.llm.subprocess.run", side_effect=fake_run)
    cfg = _cfg(tmp_path)
    client = _SearchClient({"rick ross": []})
    ensure_source_lock(cfg, _src(title="Rick Ross"), client=client, **_ok_graph())
    assert not source_tag_locks_path(cfg).exists()
    assert called["n"] == 0
    assert client.search_calls == []


def test_like_only_and_graph_only_out_of_lock(tmp_path):
    cfg = _cfg(tmp_path)
    client = _SearchClient(
        {"plays": [_Hit("plays")], "likes": [_Hit("likes")], "graphonly": [_Hit("graphonly")],
         "both": [_Hit("both")]},
        media_by_tag={
            "#plays": [_Media(1, "", play_count=9)],
            "#likes": [_Media(40, "")],
            "#graphonly": [],
            "#both": [_Media(1, "", play_count=3)],
        },
    )
    ensure_source_lock(cfg, _src(), client=client,
                       research_fn=lambda _s, _e: ["plays", "likes", "graphonly", "both"],
                       **_ok_graph(missing=("graphonly",)))
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["pile"] == ["#plays", "#likes", "#graphonly", "#both"]
    assert rec["lock"] == ["#plays", "#both"]


def test_second_call_is_noop_when_researched_at_present(tmp_path):
    cfg = _cfg(tmp_path)
    client = _SearchClient({"music": [_Hit("music", id="1")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})
    calls = {"n": 0}

    def research(_s, _e):
        calls["n"] += 1
        return ["music"]

    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    first = json.loads(source_tag_locks_path(cfg).read_text())
    assert first["src_1"].get("catalog") == ["#music"]
    assert first["src_1"].get("catalog_at")
    assert "quality_pass" not in first["src_1"]
    client.search_calls.clear()
    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    assert calls["n"] == 1
    assert client.search_calls == []
    assert json.loads(source_tag_locks_path(cfg).read_text()) == first


def test_researched_catalog_still_searches_unmeasured_names(tmp_path):
    """researched_at does not skip catalog names that have no scrape number and no exact miss."""
    cfg = _cfg(tmp_path)
    wallpaper = ["#mohflow", "#newmusic", "#rapmusic", "#hiphop"]
    catalog = [
        "#mohflow", "#arabicrap", "#راب_عربي", "#newmusic",
        "#arabichiphop", "#arabtrap", "#rapmusic", "#arabicmusic",
        "#موسيقى_عربية", "#اغاني_راب", "#hiphop", "#musicvideo",
    ]
    miss = "#راب_عربي"
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        "src_1": {
            "pile": list(catalog),
            "lock": list(wallpaper),
            "researched_at": "2026-09-05T21:53:58.349106Z",
            "catalog": list(catalog),
            "catalog_at": "2026-09-05T21:53:58.349106Z",
            "measurements": {t: {"play_count": 10.0} for t in wallpaper},
        }
    }, ensure_ascii=False))
    search = {}
    media = {}
    for name in catalog:
        if name in wallpaper:
            continue
        query = name[1:]
        if name == miss:
            search[query] = []
        else:
            search[query] = [_Hit(query)]
            media[name] = [_Media(1, "", play_count=8)]
    client = _SearchClient(search, media_by_tag=media)
    calls = {"n": 0}

    def research(_s, _e):
        calls["n"] += 1
        return ["nope"]

    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    unmeasured = [n for n in catalog if n not in wallpaper]
    assert client.search_calls == [n[1:] for n in unmeasured]
    assert calls["n"] == 0
    from fanops.hashtags import lock_from_pile
    admitted = [n for n in catalog if n != miss]
    assert set(rec["lock"]) == set(admitted)
    assert rec["lock"] == lock_from_pile(admitted, rec["measurements"])
    assert rec["lock"] != wallpaper
    assert all(t in rec["lock"] for t in wallpaper)
    assert miss not in rec["lock"]
    assert rec.get("exact_miss") == [miss]
    assert rec["researched_at"]
    for name in admitted:
        assert rec["measurements"][name]["play_count"] > 0
    assert miss not in rec["measurements"]
    client.search_calls.clear()
    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    assert calls["n"] == 0
    assert client.search_calls == []
    assert load_source_tag_locks(cfg)["src_1"]["lock"] == rec["lock"]
    assert load_source_tag_locks(cfg)["src_1"].get("exact_miss") == [miss]


def _only_catalog(cfg, names, sid="src_1"):
    """The row a nomination leaves when no seat verified anything: the catalog, in progress."""
    rec = load_source_tag_locks(cfg)[sid]
    assert rec["catalog"] == names and rec["catalog_at"]
    assert rec["remaining"] == names and rec["verified"] == [] and rec["lock"] == []
    assert "researched_at" not in rec
    return rec


def test_scrape_unavailable_still_names_the_catalog(tmp_path):
    """No seat: the catalog is named and saved in progress, with no researched_at and no lock."""
    cfg = _cfg(tmp_path)
    seen = {"research": 0}

    def research(_s, _e):
        seen["research"] += 1
        return ["music"]

    def boom(_cfg):
        raise ScrapeUnavailable("no scrape session")

    assert ensure_source_lock(cfg, _src(), research_fn=research, open_client_fn=boom,
                              **_ok_graph()) is False
    assert seen["research"] == 1
    _only_catalog(cfg, ["#music"])
    assert SOURCE_TAG_LOCKS_NAME == "source_tag_locks.json"


def test_no_graph_still_stamps_researched_at(tmp_path):
    """Graph absence must not withhold researched_at after scrape finishes."""
    cfg = _cfg(tmp_path)
    seen = {"research": 0}

    def research(_s, _e):
        seen["research"] += 1
        return ["music"]

    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})
    ensure_source_lock(cfg, _src(), client=client, research_fn=research)
    assert seen["research"] == 1
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["lock"] == ["#music"]
    assert rec["pile"] == ["#music"]


def test_no_client_keeps_only_the_catalog(tmp_path):
    cfg = _cfg(tmp_path)
    ensure_source_lock(cfg, _src(), client=None, research_fn=lambda *_a: ["music"],
                       open_client_fn=lambda _cfg: None, **_ok_graph())
    _only_catalog(cfg, ["#music"])


def test_research_raise_stamps_only_the_failed_naming(tmp_path):
    """A nominator exception that is not a rate limit stamps `catalog_failed_at` and writes nothing else.
    Nothing is searched and no seat is used (False), so the walk goes on."""
    cfg = _cfg(tmp_path)
    client = _SearchClient({"music": [_Hit("music")]})

    def boom(_s, _e):
        raise RuntimeError("llm down")

    assert ensure_source_lock(cfg, _src(), client=client, research_fn=boom, **_ok_graph()) is False
    assert list(load_source_tag_locks(cfg)) == ["src_1"]
    assert list(load_source_tag_locks(cfg)["src_1"]) == ["catalog_failed_at"]
    assert client.search_calls == []


def test_shortlist_reply_without_names_is_not_an_answer(tmp_path, mocker):
    """A reply with no names list raises, so no catalog is recorded: only the failed naming is stamped.
    Only a real answer is final."""
    from claude_fakes import answer

    class R:
        returncode = 0
        stdout = answer({"tags": ["#torylanez"]})
        stderr = ""

    mocker.patch("fanops.llm.subprocess.run", return_value=R())
    from fanops.llm_errors import LlmSchemaError
    from fanops.source_tags_shortlist import shortlist_source_tags
    cfg = _cfg(tmp_path)
    with pytest.raises(LlmSchemaError):
        shortlist_source_tags(_src(), "the jury heard Tory Lanez testify", cfg=cfg)
    assert ensure_source_lock(cfg, _src(), research_fn=partial(shortlist_source_tags, cfg=cfg),
                              open_client_fn=lambda _cfg: None) is False
    assert list(load_source_tag_locks(cfg)["src_1"]) == ["catalog_failed_at"]
    logged = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    assert [r["err"] for r in logged if r.get("outcome") == "research_fail"] == ["LlmSchemaError"]


def test_nomination_and_stamp_in_one_call_keep_the_nominated_catalog(tmp_path):
    """One call, working seat: the stamp is written from the row the nomination saved.

    The catalog is on disk before Safari is touched, and no pre-nomination copy (pile, lock,
    exact_miss, empty catalog_at) reaches the walk or the stamp."""
    cfg = _cfg(tmp_path)
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        "src_1": {"pile": ["#whichwayamifacing"], "lock": ["#whichwayamifacing"],
                  "researched_at": "2026-08-19T00:00:00Z", "exact_miss": ["#torylanezcase"]},
    }))
    calls = []
    mid_walk = {}

    class _Watch(_SearchClient):
        def search_hashtags(self, query):
            if not mid_walk:
                mid_walk.update(load_source_tag_locks(cfg)["src_1"])
            return super().search_hashtags(query)

    client = _Watch(
        {"torylanez": [_Hit("torylanez")], "megantheestallion": [_Hit("megantheestallion")],
         "nohit": []},
        media_by_tag={"#torylanez": [_Media(1, "", play_count=50)],
                      "#megantheestallion": [_Media(1, "", play_count=40)]})

    def research(_s, _e):
        calls.append(1)
        return ["torylanez", "megantheestallion", "nohit"]

    assert ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph()) is True
    named = ["#torylanez", "#megantheestallion", "#nohit"]
    assert len(calls) == 1
    assert mid_walk["catalog"] == named and mid_walk["catalog_at"]
    assert mid_walk["remaining"] == named
    assert mid_walk["researched_at"] == "2026-08-19T00:00:00Z"
    assert mid_walk["lock"] == ["#whichwayamifacing"]
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["catalog"] == named
    assert rec["catalog_at"] == mid_walk["catalog_at"]
    assert rec["lock"] == ["#torylanez", "#megantheestallion"]
    assert rec["researched_at"] and rec["researched_at"] != "2026-08-19T00:00:00Z"
    assert rec["exact_miss"] == ["#nohit"]
    assert client.search_calls == ["torylanez", "megantheestallion", "nohit"]


def test_ingest_141_request_12_sidecar_ships_subset(tmp_path):
    from fanops.agentstep import latest_request_id, request_path, response_path
    from fanops.caption import ingest_captions
    from fanops.ledger import Ledger
    from fanops.models import CaptionItem, CaptionSet, Clip, ClipState, Moment, MomentState, Platform, Source
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7,
                          reason="r", transcript_excerpt="they slept on me", state=MomentState.decided))
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    lock = [f"#lock{i:02d}" for i in range(12)]
    pile = [f"#req{i:03d}" for i in range(141)]
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "src_1": {"pile": pile, "lock": lock, "researched_at": "2026-08-18T00:00:00Z"},
    }))
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    req_path = request_path(cfg, "captions", "clip_1")
    req = json.loads(req_path.read_text())
    req["surfaces"][0]["hashtag_store"] = pile
    req_path.write_text(json.dumps(req))
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(CaptionSet(request_id=rid, items=[
        CaptionItem(surface="a/instagram", caption="x",
                    hashtags=lock[:6] + pile[:8])]).model_dump_json())
    ingest_captions(led, cfg, "clip_1")
    shipped = led.clips["clip_1"].meta_captions["a/instagram"]["hashtags"]
    assert shipped == lock[:4]
    assert set(shipped) <= set(lock)
    assert not any(t.startswith("#req") for t in shipped)


def test_caption_menu_is_not_80_pile():
    from fanops.caption import ingest_captions
    req = inspect.getsource(request_captions)
    assert "_per_account_hashtag_stores" not in req
    assert "content_tag_candidates" not in req
    assert "ensure_source_lock" not in req
    regen = inspect.getsource(regenerate_caption)
    assert "_per_account_hashtag_stores" not in regen
    assert "content_tag_candidates" not in regen
    assert "ensure_source_lock" not in regen
    assert "ship_from_lock" in inspect.getsource(ingest_captions)
    assert "ship_from_lock" in regen
    assert "vet_hashtags_traced" not in inspect.getsource(ingest_captions)
    assert "vet_hashtags_traced" not in regen
    import fanops.source_tags_scrape as sts, fanops.source_tags_shortlist as stl
    import fanops.source_tags_sidecar as stc, fanops.source_tags_walk as stw
    st_src = "".join(inspect.getsource(m) for m in (sts, stl, stc, stw))
    assert "content_tag_candidates" not in st_src
    assert "_aligned_pool" not in st_src
    assert "_per_account_hashtag_stores" not in st_src
    assert "fail_open(\"source_tags.ensure\")" not in st_src
    assert "sleep" not in st_src
    assert "_SCRAPE_DAY_BUDGET" not in st_src


def test_search_hashtags_scrape_maps_incomplete_hits():
    class _C:
        def search_hashtags(self, query):
            assert query == "music"
            return [_Hit("alpha"), _Hit("beta", id="1"), _Hit(None), _Hit("gamma", id="2", media_count=9)]

    rows = search_hashtags_scrape(_C(), "#Music")
    assert {r["name"] for r in rows} == {"alpha", "beta", "gamma"}
    alpha = next(r for r in rows if r["name"] == "alpha")
    assert "id" not in alpha and "media_count" not in alpha
    assert all("play_count" not in r for r in rows)


def test_search_hashtags_scrape_client_error_raises():
    """RuntimeError from search_hashtags propagates. Was test_search_hashtags_scrape_fail_open."""
    class _Boom:
        def search_hashtags(self, query):
            raise RuntimeError("network")

    try:
        search_hashtags_scrape(_Boom(), "music")
    except RuntimeError as exc:
        assert str(exc) == "network"
        return
    raise AssertionError("RuntimeError must propagate out of search_hashtags_scrape")


def test_search_runtime_error_leaves_name_for_later_play_count(tmp_path):
    cfg = _cfg(tmp_path)
    calls = {"n": 0}

    def research(_s, _e):
        calls["n"] += 1
        if calls["n"] > 1:
            return ["other"]
        return ["plays", "later"]

    class _Client(_SearchClient):
        def __init__(self):
            super().__init__(
                {"plays": [_Hit("plays")], "later": [_Hit("later")]},
                media_by_tag={
                    "#plays": [_Media(1, "", play_count=1)],
                    "#later": [_Media(1, "", play_count=90)],
                },
            )
            self._broke = False

        def search_hashtags(self, query):
            if query == "plays" and not self._broke:
                self._broke = True
                self.search_calls.append(query)
                raise RuntimeError("network")
            return super().search_hashtags(query)

    client = _Client()
    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec.get("pile") == ["#plays", "#later"]
    assert rec.get("verified") == []
    assert rec.get("remaining") == ["#plays", "#later"]
    assert rec.get("catalog") == ["#plays", "#later"]
    assert rec.get("catalog_at")
    assert "researched_at" not in rec
    assert calls["n"] == 1
    assert not cfg.hashtags_path.exists()
    logged = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    search_fails = [r for r in logged if r.get("outcome") == "search_fail"]
    assert len(search_fails) == 1
    assert search_fails[0]["tag"] == "#plays" and search_fails[0]["err"] == "RuntimeError"

    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    rec2 = load_source_tag_locks(cfg)["src_1"]
    assert calls["n"] == 1
    assert rec2["lock"] == ["#later", "#plays"]
    assert rec2["measurements"]["#plays"]["play_count"] == 1.0
    assert rec2["measurements"]["#later"]["play_count"] == 90.0
    assert rec2.get("researched_at")
    assert not cfg.hashtags_path.exists()


def test_measure_runtime_error_keeps_name_pending(tmp_path):
    cfg = _cfg(tmp_path)
    calls = {"n": 0}

    def research(_s, _e):
        calls["n"] += 1
        if calls["n"] > 1:
            return ["other"]
        return ["plays"]

    class _Client(_SearchClient):
        def __init__(self):
            super().__init__(
                {"plays": [_Hit("plays")]},
                media_by_tag={"#plays": [_Media(1, "", play_count=9)]},
            )
            self._broke = False

        def hashtag_medias_top(self, name, amount=9):
            if not self._broke:
                self._broke = True
                raise RuntimeError("measure down")
            return super().hashtag_medias_top(name, amount)

    client = _Client()
    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec.get("verified") == ["#plays"]
    assert rec.get("remaining") == ["#plays"]
    assert "researched_at" not in rec
    assert calls["n"] == 1
    logged = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    fails = [r for r in logged if r.get("outcome") == "measure_fail"]
    assert len(fails) == 1
    assert fails[0]["tag"] == "#plays" and fails[0]["err"] == "RuntimeError"
    assert not any(r.get("outcome") == "stop_dead" for r in logged)

    ensure_source_lock(cfg, _src(), client=client, research_fn=research, **_ok_graph())
    rec2 = load_source_tag_locks(cfg)["src_1"]
    assert calls["n"] == 1
    assert rec2["lock"] == ["#plays"]
    assert rec2["measurements"]["#plays"]["play_count"] == 9.0
    assert rec2.get("researched_at")


def test_search_hashtags_scrape_reraises_login_required():
    from instagrapi.exceptions import LoginRequired

    class _Dead:
        def search_hashtags(self, query):
            raise LoginRequired("login_required")

    try:
        search_hashtags_scrape(_Dead(), "music")
    except LoginRequired:
        return
    assert False, "LoginRequired must not fail-open to []"


def test_search_hashtags_scrape_reraises_challenge_subclass():
    from fanops.ig_hashtag_scrape import scrape_session_dead, search_hashtags_scrape

    class ChallengeError(Exception):
        pass

    class ChallengeRedirection(ChallengeError):
        pass

    assert scrape_session_dead(ChallengeRedirection("redir"))

    class _Dead:
        def search_hashtags(self, query):
            raise ChallengeRedirection("redir")

    try:
        search_hashtags_scrape(_Dead(), "music")
    except ChallengeRedirection:
        return
    assert False, "Challenge subclass must not fail-open to []"


def test_ensure_source_lock_login_required_stops_the_tick(tmp_path, monkeypatch):
    """LoginRequired freezes that user and ends the walk. Same-tick rotate onto the
    next account is the burst instagrapi says to stop. The catalog was saved before the walk."""
    from instagrapi.exceptions import LoginRequired
    from fanops.ig_hashtag_scrape import scrape_session_path

    cfg = _cfg(tmp_path)

    class _Dead:
        def search_hashtags(self, query):
            raise LoginRequired("login_required")

    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        return _Dead()

    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "a,b")
    for u in ("a", "b"):
        p = scrape_session_path(cfg, u)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}")
    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: ["music"], open_client_fn=opener,
                       **_ok_graph())
    _only_catalog(cfg, ["#music"])
    assert seen == ["a"]


def test_ensure_source_lock_scrape_unavailable_stops_the_tick(tmp_path, monkeypatch):
    """Safari dying mid-walk used to fail-open search to [] and keep XHRing."""
    from fanops.ig_hashtag_scrape import ScrapeUnavailable, scrape_session_path

    cfg = _cfg(tmp_path)

    class _Dead:
        def search_hashtags(self, query):
            raise ScrapeUnavailable("safari scrape not ready")

    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        return _Dead()

    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "a,b")
    for u in ("a", "b"):
        p = scrape_session_path(cfg, u)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}")
    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: ["music"], open_client_fn=opener,
                       **_ok_graph())
    _only_catalog(cfg, ["#music"])
    assert seen == ["a"]


def test_ensure_source_lock_all_dead_keeps_only_the_catalog(tmp_path, monkeypatch):
    from instagrapi.exceptions import LoginRequired
    from fanops.ig_hashtag_scrape import scrape_session_path

    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "a,b")
    for u in ("a", "b"):
        p = scrape_session_path(cfg, u)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}")

    class _Dead:
        def search_hashtags(self, query):
            raise LoginRequired("login_required")

    def opener(_cfg, user=None):
        return _Dead()

    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: ["music"], open_client_fn=opener,
                       **_ok_graph())
    _only_catalog(cfg, ["#music"])


def _freeze_accounts(cfg, accounts: dict) -> None:
    from fanops.controlio import write_json_atomic
    from fanops.hashtag_scrape_policy import _cooldown_path
    write_json_atomic(_cooldown_path(cfg), {"accounts": accounts})


def test_lock_walk_skips_loginrequired_freeze(tmp_path, monkeypatch):
    """Lock walk uses healthy peers only — a LoginRequired freeze is not retried."""
    from datetime import datetime, timezone
    from fanops.hashtag_scrape_policy import _healthy_scrape_users
    from fanops.ig_hashtag_scrape import scrape_session_path
    from fanops.source_tags_walk import _iter_lock_clients

    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark,cisum,perca.late,wolf,ghost")
    now = datetime(2026, 8, 18, 14, 0, tzinfo=timezone.utc)
    until = "2099-01-01T00:00:00+00:00"
    for u in ("mark", "cisum", "perca.late", "wolf"):
        p = scrape_session_path(cfg, u)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}")
    _freeze_accounts(cfg, {
        "mark": {"until": until, "streak": 1, "reason": "LoginRequired"},
        "cisum": {"until": until, "streak": 2, "reason": "throttle"},
        "perca.late": {"until": until, "streak": 1, "reason": "checkpoint"},
        "wolf": {"until": until, "streak": 1, "reason": "ClientLoginRequired"},
        "ghost": {"until": until, "streak": 1, "reason": "ClientLoginRequired"},
    })
    assert _healthy_scrape_users(cfg, now) == []
    assert _healthy_scrape_users(cfg, now, require_budget_room=False) == []
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        raise ScrapeUnavailable("all frozen")

    opened = [getattr(c, "_fanops_scrape_user", None)
              for c in _iter_lock_clients(cfg, client=None, open_client_fn=opener)]
    assert opened == []
    assert seen == []  # empty blocked list does not fall through to opener(cfg)


def test_lock_walk_unfrozen_peer_not_loginrequired_freeze(tmp_path, monkeypatch):
    """One unfrozen session is walked; a LoginRequired-frozen peer is not."""
    from datetime import datetime, timezone
    from fanops.hashtag_scrape_policy import _healthy_scrape_users
    from fanops.ig_hashtag_scrape import scrape_session_path
    from fanops.source_tags_walk import _iter_lock_clients

    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark,cisum")
    now = datetime(2026, 8, 18, 14, 0, tzinfo=timezone.utc)
    for u in ("mark", "cisum"):
        p = scrape_session_path(cfg, u)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}")
    _freeze_accounts(cfg, {
        "mark": {"until": "2099-01-01T00:00:00+00:00", "streak": 1,
                 "reason": "LoginRequired"},
    })
    assert _healthy_scrape_users(cfg, now, require_budget_room=False) == ["cisum"]
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        return SimpleNamespace(_fanops_scrape_user=user)

    opened = [getattr(c, "_fanops_scrape_user", None)
              for c in _iter_lock_clients(cfg, client=None, open_client_fn=opener)]
    assert opened == ["cisum"]
    assert seen == ["cisum"]


def test_lock_walk_platform_error_freezes_and_rotates(tmp_path, monkeypatch):
    """Envelope probe ChallengeRequired must freeze that user and keep walking the peer."""
    from datetime import datetime, timezone, timedelta
    from instagrapi.exceptions import ChallengeRequired
    from fanops.hashtag_scrape_policy import _cooldown_path, _AUTH_DEATH_DELAY_S
    from fanops.source_tags_walk import _iter_lock_clients
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u1,u2")
    cfg = _cfg(tmp_path)
    t0 = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    seen = []

    def opener(_cfg, user=None, **_k):
        seen.append(user)
        if user == "u1":
            raise ChallengeRequired("challenge_required")
        return SimpleNamespace(_fanops_scrape_user=user)

    opened = [getattr(c, "_fanops_scrape_user", None)
              for c in _iter_lock_clients(cfg, client=None, open_client_fn=opener, now=t0)]
    assert seen == ["u1", "u2"]
    assert opened == ["u2"]
    rec = json.loads(_cooldown_path(cfg).read_text())["accounts"]["u1"]
    assert rec["reason"] == "auth_death"
    assert rec["until"] == (t0 + timedelta(seconds=_AUTH_DEATH_DELAY_S)).isoformat()


def _write_whisper(cfg, stem, text="hello world"):
    p = cfg.agent_io / "transcripts"
    p.mkdir(parents=True, exist_ok=True)
    (p / f"{stem}.json").write_text(json.dumps({
        "language": "en",
        "segments": [{"start": 0, "end": 2, "text": text}],
    }))


def test_lock_ready_sources_no_whisper_errors_no_stamp(tmp_path):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    # Newest-first: visit no-whisper src_1 first so no_transcript logs, then lock src_2.
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-09-01T00:00:00Z"))
    led.add_source(Source(id="src_2", source_path=str(tmp_path / "b.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-08-01T00:00:00Z"))
    led.save()
    _write_whisper(cfg, "b")
    lock_ready_sources(cfg, client=_SearchClient({"music": [_Hit("music")]},
                                                 media_by_tag={"#music": [_Media(1, "", play_count=8)]}),
                       research_fn=lambda *_a: ["music"], **_ok_graph())
    table = load_source_tag_locks(cfg)
    assert "src_1" not in table
    assert "src_2" in table
    assert table["src_2"]["researched_at"]
    assert "no_transcript" in cfg.log_path.read_text()


def test_lock_ready_no_seat_opens_safari_once_not_per_source(tmp_path, monkeypatch):
    """No Instagram seat: probe users once per tick, nominate one source per tick, do not walk every source.

    Live 2026-08-19: lock_ready_sources logged no_scrape on ~30 unfinished sources in 37s.
    Each source called open_web_session → #music XHR. That is what logged the Safari
    sessions out. A missing seat is one tick fact, not N probes.
    Naming needs no seat: the newest source without a catalog is nominated and the rest wait a
    tick. Its empty answer is kept without researched_at, so the next tick names the next source."""
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark,wolf")
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    for i, stem in enumerate(("a", "b", "c"), start=1):
        led.add_source(Source(id=f"src_{i}", source_path=str(tmp_path / f"{stem}.mp4"),
                              state=SourceState.catalogued))
        _write_whisper(cfg, stem)
    led.save()
    seen: list[str | None] = []
    named: list[str] = []

    def opener(_cfg, user=None, **_k):
        seen.append(user)
        raise ScrapeUnavailable("no scrape session — run fanops hashtags scrape-login")

    def research(source, _e):
        named.append(source.id)
        return [] if source.id == "src_3" else ["music"]

    lock_ready_sources(cfg, open_client_fn=opener, research_fn=research)
    assert seen == ["mark", "wolf"]
    assert named == ["src_3"]
    _only_catalog(cfg, [], sid="src_3")
    lock_ready_sources(cfg, open_client_fn=opener, research_fn=research)
    assert seen == ["mark", "wolf", "mark", "wolf"]
    assert named == ["src_3", "src_2"]
    _only_catalog(cfg, ["#music"], sid="src_2")
    assert "src_1" not in load_source_tag_locks(cfg)


def test_no_seat_names_tory_lanez_then_a_seat_verifies_it(tmp_path, monkeypatch, mocker):
    """Negative control: with no Instagram seat, a transcript naming Tory Lanez still puts
    #torylanez in the catalog (catalog_at set, no researched_at, no lock), where the per-platform
    activity pass finds it. The next seat verifies that catalog by exact search, with no second
    LLM call."""
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.source_tags_shortlist import shortlist_source_tags
    from fanops.tag_activity import candidate_tags
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark")
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a", text="The jury heard Tory Lanez fired at Megan Thee Stallion.")
    prompts = []

    def claude(prompt, schema, **_k):
        prompts.append(prompt)
        names = ["Tory Lanez", "#megantheestallion"] if "Tory Lanez" in prompt else []
        return {"names": names}, "m", False

    mocker.patch("fanops.llm.claude_json_meta", claude)
    seen = []

    def dead(_cfg, user=None, **_k):
        seen.append(user)
        raise ScrapeUnavailable("no scrape profile session — run fanops hashtags scrape-login")

    lock_ready_sources(cfg, open_client_fn=dead, research_fn=partial(shortlist_source_tags, cfg=cfg))
    named = ["#torylanez", "#megantheestallion"]
    _only_catalog(cfg, named)
    assert seen == ["mark"]
    assert candidate_tags(cfg) == named
    client = _SearchClient(
        {"torylanez": [_Hit("torylanez")], "megantheestallion": [_Hit("megantheestallion")]},
        media_by_tag={"#torylanez": [_Media(1, "", play_count=50)],
                      "#megantheestallion": [_Media(1, "", play_count=40)]})
    lock_ready_sources(cfg, client=client, research_fn=partial(shortlist_source_tags, cfg=cfg), **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert len(prompts) == 1
    assert client.search_calls == ["torylanez", "megantheestallion"]
    assert rec["catalog"] == named and rec["lock"] == named and rec["researched_at"]


def test_no_seat_nomination_keeps_a_researched_slogan_row_in_the_walk(tmp_path, monkeypatch):
    """A researched slogan row without catalog_at, named with no seat, keeps its researched_at and
    lock (nothing stamped, nothing built) and stays in progress, so the next seat searches the new
    catalog instead of skipping a researched row."""
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark")
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a", text="Rick Ross talks tiers")
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        "src_1": {"pile": ["#whichwayamifacing"], "lock": ["#whichwayamifacing"],
                  "researched_at": "2026-08-19T00:00:00Z"},
    }))
    calls = []

    def research(_s, _e):
        calls.append(1)
        return ["rickross"]

    def dead(_cfg, user=None, **_k):
        raise ScrapeUnavailable("no scrape profile session — run fanops hashtags scrape-login")

    lock_ready_sources(cfg, open_client_fn=dead, research_fn=research)
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["catalog"] == ["#rickross"] and rec["catalog_at"]
    assert rec["remaining"] == ["#rickross"]
    assert rec["researched_at"] == "2026-08-19T00:00:00Z"
    assert rec["lock"] == ["#whichwayamifacing"]
    client = _SearchClient({"rickross": [_Hit("rickross")]},
                           media_by_tag={"#rickross": [_Media(1, "", play_count=8)]})
    lock_ready_sources(cfg, client=client, research_fn=research, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert calls == [1]
    assert client.search_calls == ["rickross"]
    assert rec["lock"] == ["#rickross"] and rec["researched_at"] != "2026-08-19T00:00:00Z"


def test_lock_walk_records_why_scrape_was_unavailable(tmp_path, monkeypatch):
    """A refused seat logs its fixed reason with the source id and the user, at error.

    Main dropped the ScrapeUnavailable in _iter_lock_clients; run.log only said `<sid> no_scrape`."""
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    cfg = _cfg(tmp_path)
    reason = "scrape-reason-visible: unique refusal"

    def opener(_cfg, user=None, **_k):
        raise ScrapeUnavailable(reason)

    assert ensure_source_lock(cfg, _src("src_9"), open_client_fn=opener,
                              research_fn=lambda *_a: ["music"]) is False
    recs = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    assert [(r["unit_id"], r["level"], r["user"], r["reason"]) for r in recs
            if r.get("outcome") == "scrape_unavailable"] == [("src_9", "error", "u", reason)]
    assert [r["unit_id"] for r in recs if r.get("outcome") == "no_scrape"] == ["src_9"]


@pytest.mark.parametrize("where", ["search", "measure"])
def test_stop_dead_records_scrape_unavailable_text(tmp_path, where):
    """Both stop_dead branches carry ScrapeUnavailable's fixed text in `reason`, not only its class name."""
    cfg = _cfg(tmp_path)
    reason = f"scrape-reason-visible: {where} refusal"

    class _Refuses(_SearchClient):
        def search_hashtags(self, query):
            if where == "search":
                raise ScrapeUnavailable(reason)
            return super().search_hashtags(query)

    client = _Refuses({"music": [_Hit("music")]}, refuse=ScrapeUnavailable(reason))
    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda *_a: ["music"], **_ok_graph())
    recs = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    assert [(r["err"], r.get("reason")) for r in recs if r.get("outcome") == "stop_dead"] == [
        ("ScrapeUnavailable", reason)]


def test_stop_dead_keeps_platform_text_out_of_the_log(tmp_path):
    """A platform stop's text can carry Instagram's response; stop_dead records only its class name."""
    from fanops.ig_safari_shell import LoginRequired
    cfg = _cfg(tmp_path)
    raw = "instagram response text that must not reach run.log"

    class _Dead(_SearchClient):
        def search_hashtags(self, query):
            raise LoginRequired(raw)

    ensure_source_lock(cfg, _src(), client=_Dead({}), research_fn=lambda *_a: ["music"], **_ok_graph())
    text = cfg.log_path.read_text()
    recs = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert [(r["err"], r.get("reason")) for r in recs if r.get("outcome") == "stop_dead"] == [
        ("LoginRequired", "LoginRequired")]
    assert raw not in text


def test_lock_ready_closed_seat_refusals_log_at_info(tmp_path, monkeypatch):
    """One error line per scrape user names the real cause; the sources after it meet the closed seat at info.

    Main logged neither, and the closed seat's own text pointed at scrape-login whatever the cause.
    The sources after it carry catalogs: a source the tick does not name has nothing to scrape and never asks."""
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark,wolf")
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    for i, stem in enumerate(("a", "b", "c"), start=1):
        led.add_source(Source(id=f"src_{i}", source_path=str(tmp_path / f"{stem}.mp4"),
                              state=SourceState.catalogued, created_at=f"2026-09-0{i}T00:00:00Z"))
        _write_whisper(cfg, stem)
    led.save()
    named = {"pile": ["#music"], "verified": [], "remaining": ["#music"], "lock": [],
             "catalog": ["#music"], "catalog_at": "2026-09-04T00:00:00Z"}
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({"src_1": named, "src_2": named}))
    reason = "scrape-reason-visible: real refusal"

    def opener(_cfg, user=None, **_k):
        raise ScrapeUnavailable(reason)

    lock_ready_sources(cfg, open_client_fn=opener, research_fn=lambda *_a: ["music"])
    recs = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    refused = [r for r in recs if r.get("outcome") == "scrape_unavailable"]
    assert [(r["unit_id"], r["user"], r["reason"]) for r in refused if r["level"] == "error"] == [
        ("src_3", "mark", reason), ("src_3", "wolf", reason)]
    closed = [r for r in refused if r["level"] == "info"]
    assert [(r["unit_id"], r["user"]) for r in closed] == [
        ("src_2", "mark"), ("src_2", "wolf"), ("src_1", "mark"), ("src_1", "wolf")]
    assert all("closed earlier in this run" in r["reason"] and "scrape-login" not in r["reason"]
               for r in closed)


def test_lock_default_opener_is_open_client(tmp_path, monkeypatch):
    """Default lock opener (open_client_fn is None) is open_web_session. An explicit opener still wins."""
    import inspect
    from types import SimpleNamespace
    import fanops.ig_web_scrape as igw
    from fanops import source_tags_walk
    from fanops.ig_safari_shell import reset_safari_tick_slot
    from fanops.source_tags_walk import _iter_lock_clients
    src = inspect.getsource(source_tags_walk._iter_lock_clients)
    assert "open_client_fn or open_web_session" in src
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark")
    cfg = _cfg(tmp_path)
    seen = []

    def fake_open(_cfg, user=None, **_k):
        seen.append(user)
        return SimpleNamespace(_fanops_scrape_user=user)

    monkeypatch.setattr(igw, "open_web_session", fake_open)
    reset_safari_tick_slot()
    opened = list(_iter_lock_clients(cfg, client=None, open_client_fn=None))
    assert seen == ["mark"]
    assert [c._fanops_scrape_user for c in opened] == ["mark"]
    seen.clear()
    reset_safari_tick_slot()

    def explicit(_cfg, user=None, **_k):
        seen.append(user)
        return SimpleNamespace(_fanops_scrape_user="explicit")

    opened = list(_iter_lock_clients(cfg, client=None, open_client_fn=explicit))
    assert seen == ["mark"]
    assert [c._fanops_scrape_user for c in opened] == ["explicit"]




def test_lock_walk_marks_safari_tick_slot(tmp_path, monkeypatch):
    """HT5: opening Safari for lock walk claims the one-per-tick slot."""
    from fanops.ig_safari_shell import reset_safari_tick_slot, safari_tick_slot_claimed
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark")
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a")
    reset_safari_tick_slot()
    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})
    lock_ready_sources(cfg, open_client_fn=lambda c, user=None, **k: client,
                       research_fn=lambda *_a: ["music"], **_ok_graph())
    assert safari_tick_slot_claimed() == "lock"


def _lock_ready_ledger(tmp_path, monkeypatch):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark")
    monkeypatch.setenv("FANOPS_LOCK_TAGS_PER_PASS", "1")
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a")
    return cfg


def test_lock_ready_search_fail_resumes_across_ticks(tmp_path, monkeypatch):
    """First-name search_fail through lock_ready_sources keeps the pile until play_count lands."""
    from fanops.ig_safari_shell import reset_safari_tick_slot
    cfg = _lock_ready_ledger(tmp_path, monkeypatch)
    calls = {"n": 0}

    def research(_s, _e):
        calls["n"] += 1
        if calls["n"] > 1:
            return ["other"]
        return ["plays", "later"]

    class _Client(_SearchClient):
        def __init__(self):
            super().__init__(
                {"plays": [_Hit("plays")], "later": [_Hit("later")]},
                media_by_tag={
                    "#plays": [_Media(1, "", play_count=1)],
                    "#later": [_Media(1, "", play_count=90)],
                },
            )
            self._broke = False

        def search_hashtags(self, query):
            if query == "plays" and not self._broke:
                self._broke = True
                self.search_calls.append(query)
                raise RuntimeError("network")
            return super().search_hashtags(query)

    client = _Client()

    def opener(_cfg, user=None, **_k):
        return client

    reset_safari_tick_slot()
    lock_ready_sources(cfg, client=None, open_client_fn=opener,
                       research_fn=research, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec.get("pile") == ["#plays", "#later"]
    assert rec.get("verified") == []
    assert rec.get("remaining")[0] == "#plays"
    assert rec.get("remaining") == ["#plays", "#later"]
    assert rec.get("catalog") == ["#plays", "#later"]
    assert rec.get("catalog_at")
    assert "researched_at" not in rec
    assert calls["n"] == 1
    logged = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    assert [r for r in logged if r.get("outcome") == "search_fail"]

    reset_safari_tick_slot()
    lock_ready_sources(cfg, client=None, open_client_fn=opener,
                       research_fn=research, **_ok_graph())
    rec2 = load_source_tag_locks(cfg)["src_1"]
    assert calls["n"] == 1
    assert rec2["measurements"]["#plays"]["play_count"] == 1.0
    assert "researched_at" not in rec2
    assert rec2.get("remaining") == ["#later"]

    reset_safari_tick_slot()
    lock_ready_sources(cfg, client=None, open_client_fn=opener,
                       research_fn=research, **_ok_graph())
    rec3 = load_source_tag_locks(cfg)["src_1"]
    assert calls["n"] == 1
    assert rec3["measurements"]["#plays"]["play_count"] == 1.0
    assert rec3["measurements"]["#later"]["play_count"] == 90.0
    assert rec3.get("researched_at")
    assert rec3["lock"] == ["#later", "#plays"]


def test_lock_ready_measure_fail_resumes_across_ticks(tmp_path, monkeypatch):
    """measure_fail through lock_ready_sources stores play_count on the next tick, then stamps."""
    from fanops.ig_safari_shell import reset_safari_tick_slot
    cfg = _lock_ready_ledger(tmp_path, monkeypatch)
    calls = {"n": 0}

    def research(_s, _e):
        calls["n"] += 1
        if calls["n"] > 1:
            return ["other"]
        return ["plays"]

    class _Client(_SearchClient):
        def __init__(self):
            super().__init__(
                {"plays": [_Hit("plays")]},
                media_by_tag={"#plays": [_Media(1, "", play_count=9)]},
            )
            self._broke = False

        def hashtag_medias_top(self, name, amount=9):
            if not self._broke:
                self._broke = True
                raise RuntimeError("measure down")
            return super().hashtag_medias_top(name, amount)

    client = _Client()

    def opener(_cfg, user=None, **_k):
        return client

    reset_safari_tick_slot()
    lock_ready_sources(cfg, client=None, open_client_fn=opener,
                       research_fn=research, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec.get("pile") == ["#plays"]
    assert rec.get("remaining")[0] == "#plays"
    assert rec.get("catalog") == ["#plays"]
    assert rec.get("catalog_at")
    assert "researched_at" not in rec
    assert "play_count" not in (rec.get("measurements") or {}).get("#plays", {})
    assert calls["n"] == 1
    logged = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    assert [r for r in logged if r.get("outcome") == "measure_fail"]

    reset_safari_tick_slot()
    lock_ready_sources(cfg, client=None, open_client_fn=opener,
                       research_fn=research, **_ok_graph())
    rec2 = load_source_tag_locks(cfg)["src_1"]
    assert calls["n"] == 1
    assert rec2["measurements"]["#plays"]["play_count"] == 9.0
    assert rec2["lock"] == ["#plays"]
    assert rec2.get("researched_at")


def test_lock_ready_sources_at_most_one(tmp_path):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-08-01T00:00:00Z"))
    led.add_source(Source(id="src_2", source_path=str(tmp_path / "b.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-09-01T00:00:00Z"))
    led.save()
    _write_whisper(cfg, "a")
    _write_whisper(cfg, "b")
    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})
    lock_ready_sources(cfg, client=client, research_fn=lambda *_a: ["music"], **_ok_graph())
    table = load_source_tag_locks(cfg)
    assert set(table) == {"src_2"}
    assert table["src_2"]["researched_at"]
    lock_ready_sources(cfg, client=client, research_fn=lambda *_a: ["music"], **_ok_graph())
    table = load_source_tag_locks(cfg)
    assert set(table) == {"src_1", "src_2"}


def test_empty_nomination_does_not_starve_an_older_source(tmp_path):
    """Negative control: a valid answer with zero names is kept, so the walk moves on.

    On main an empty answer wrote nothing and ended the tick, so the newest source was asked
    again every tick and no older source got a turn (live: 57 ticks in a row on one source)."""
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_new", source_path=str(tmp_path / "new.mp4"),
                          state=SourceState.catalogued, created_at="2026-09-01T00:00:00Z"))
    led.add_source(Source(id="src_old", source_path=str(tmp_path / "old.mp4"),
                          state=SourceState.catalogued, created_at="2026-08-01T00:00:00Z"))
    led.save()
    _write_whisper(cfg, "new")
    _write_whisper(cfg, "old")
    named = []

    def research(source, _e):
        named.append(source.id)
        return [] if source.id == "src_new" else ["music"]

    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})
    lock_ready_sources(cfg, client=client, research_fn=research, **_ok_graph())
    lock_ready_sources(cfg, client=client, research_fn=research, **_ok_graph())
    table = load_source_tag_locks(cfg)
    assert named == ["src_new", "src_old"]
    assert table["src_new"]["catalog"] == [] and table["src_new"]["catalog_at"]
    assert table["src_new"]["lock"] == [] and table["src_new"]["researched_at"]
    assert table["src_old"]["lock"] == ["#music"]
    assert client.search_calls == ["music"]


def test_lock_ready_sources_newest_created_at_first(tmp_path):
    """Unlocked-with-json walk is newest created_at first (same comparator as produce_source_ids).

    Insert-order FIFO left a 2026-09-01 tape behind 25 older unlocked sources; one Safari
    attempt per tick meant it never got a seat."""
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_old", source_path=str(tmp_path / "old.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-08-01T00:00:00Z"))
    led.add_source(Source(id="src_new", source_path=str(tmp_path / "new.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-09-01T00:00:00Z"))
    led.save()
    _write_whisper(cfg, "old")
    _write_whisper(cfg, "new")
    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})
    lock_ready_sources(cfg, client=client, research_fn=lambda *_a: ["music"], **_ok_graph())
    table = load_source_tag_locks(cfg)
    assert set(table) == {"src_new"}
    assert table["src_new"]["researched_at"]


def test_lock_ready_sources_skips_pending_without_error_loop(tmp_path):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_p", source_path=str(tmp_path / "p.mp4"),
                          state=SourceState.pending))
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a")
    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})
    lock_ready_sources(cfg, client=client, research_fn=lambda *_a: ["music"], **_ok_graph())
    table = load_source_tag_locks(cfg)
    assert "src_p" not in table and "src_1" in table
    assert "src_p" not in cfg.log_path.read_text()


def test_advance_calls_lock_ready_after_produce():
    from fanops.pipeline import advance
    src = inspect.getsource(advance)
    assert src.index("produce.run_all") < src.index("lock_ready_sources")
    assert "research_fn" in src
    assert "shortlist_source_tags" in src


def test_advance_research_fn_names_the_transcript_subject(tmp_path, monkeypatch, mocker):
    """Negative control for the live wiring: the research_fn advance passes names the clip's subject.

    99e4152a made an empty catalog return [] while advance still passed one, so no source could
    research. A transcript that names Tory Lanez must reach the lock as #torylanez."""
    import fanops.pipeline as pipeline
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.source_tags_shortlist import shortlist_source_tags
    monkeypatch.delenv("FANOPS_POSTER", raising=False)
    monkeypatch.setattr(pipeline, "shortlist_source_tags", shortlist_source_tags)  # conftest stubs it
    passed = {}
    monkeypatch.setattr(pipeline, "lock_ready_sources", lambda _cfg, **kw: passed.update(kw))
    cfg = _cfg(tmp_path)
    pipeline.advance(cfg, base_time="2026-06-02T18:00:00Z")

    def claude(prompt, schema, **_k):
        names = ["Tory Lanez", "#megantheestallion"] if "Tory Lanez" in prompt else []
        return {"names": names}, "m", False

    mocker.patch("fanops.llm.claude_json_meta", claude)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a", text="The jury heard Tory Lanez fired at Megan Thee Stallion.")
    client = _SearchClient(
        {"torylanez": [_Hit("torylanez")], "megantheestallion": [_Hit("megantheestallion")]},
        media_by_tag={"#torylanez": [_Media(1, "", play_count=50)],
                      "#megantheestallion": [_Media(1, "", play_count=40)]})
    lock_ready_sources(cfg, client=client, research_fn=passed["research_fn"], **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["catalog"] == ["#torylanez", "#megantheestallion"]
    assert rec["lock"] == ["#torylanez", "#megantheestallion"]


def test_graph_refused_still_stamps(tmp_path):
    from fanops.meta_graph import GraphRefused
    cfg = _cfg(tmp_path)
    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})

    def resolve(_cfg, tag):
        raise GraphRefused("ig_hashtag_search", message="app not approved")

    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda *_a: ["music"],
                       resolve_fn=resolve, measure_fn=lambda *_a: (10.0, {}))
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["lock"] == ["#music"]


def _count_graph():
    resolves: list[str] = []
    measures: list[str] = []

    def resolve(_cfg, tag):
        resolves.append(tag)
        n = tag if str(tag).startswith("#") else f"#{tag}"
        return f"gid-{n}"

    def measure(_cfg, hid):
        measures.append(hid)
        return 10.0, {}

    return resolves, measures, {"resolve_fn": resolve, "measure_fn": measure}


def test_three_verified_names_six_graph_http(tmp_path):
    cfg = _cfg(tmp_path)
    names = ["a", "b", "c"]
    client = _SearchClient({n: [_Hit(n)] for n in names},
                           media_by_tag={f"#{n}": [_Media(1, "", play_count=8)] for n in names})
    resolves, measures, graph = _count_graph()
    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda *_a: names, **graph)
    assert len(resolves) == 3 and len(measures) == 3
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["lock"] == ["#a", "#b", "#c"]
    assert rec["researched_at"]


def test_stop_graph_at_twelve_play_rank_lock(tmp_path):
    cfg = _cfg(tmp_path)
    names = [f"t{i}" for i in range(16)]
    client = _SearchClient(
        {n: [_Hit(n)] for n in names},
        media_by_tag={f"#{n}": [_Media(1, "", play_count=i + 1)] for i, n in enumerate(names)},
    )
    resolves, measures, graph = _count_graph()
    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda *_a: names, **graph)
    assert [_norm_tag(t) for t in resolves] == [f"#t{i}" for i in range(12)]
    assert len(measures) == 12
    assert load_source_tag_locks(cfg)["src_1"]["lock"] == [f"#t{i}" for i in range(11, -1, -1)]


def _norm_tag(tag):
    from fanops.hashtags import _norm
    return _norm(tag)


def test_second_source_overlapping_tags_zero_extra_search(tmp_path):
    cfg = _cfg(tmp_path)
    names = ["a", "b", "c"]
    media = {f"#{n}": [_Media(1, "", play_count=8)] for n in names}
    client = _SearchClient({n: [_Hit(n)] for n in names}, media_by_tag=media)
    resolves, measures, graph = _count_graph()
    ensure_source_lock(cfg, _src(sid="src_1"), client=client, research_fn=lambda *_a: names, **graph)
    n_search, n_measure = len(resolves), len(measures)
    assert n_search == 3
    ensure_source_lock(cfg, _src(sid="src_2"), client=client, research_fn=lambda *_a: names, **graph)
    assert len(resolves) == n_search
    assert len(measures) == n_measure
    rec = load_source_tag_locks(cfg)["src_2"]
    assert rec["researched_at"]
    assert rec["lock"] == ["#a", "#b", "#c"]


def test_code_18_mid_pile_keeps_in_progress_no_rellm(tmp_path):
    from fanops.meta_graph import GraphQuotaExhausted
    cfg = _cfg(tmp_path)
    names = ["a", "b", "c"]
    client = _SearchClient({n: [_Hit(n)] for n in names},
                           media_by_tag={f"#{n}": [_Media(1, "", play_count=8)] for n in names})
    calls = {"n": 0}
    seen = []

    def research(_s, _e):
        calls["n"] += 1
        return names

    def resolve(_c, tag):
        seen.append(tag)
        from fanops.hashtags import _norm
        if _norm(tag) == "#c":
            raise GraphQuotaExhausted("ig_hashtag_search", code=18, subcode=2207034,
                                      message="resource limits")
        return f"gid-{tag}"

    ensure_source_lock(cfg, _src(), client=client, research_fn=research,
                       resolve_fn=resolve, measure_fn=lambda *_a: (10.0, {}))
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["pile"] == ["#a", "#b", "#c"]
    assert rec["lock"] == ["#a", "#b", "#c"]
    assert calls["n"] == 1
    first_seen = list(seen)
    ensure_source_lock(cfg, _src(), client=client, research_fn=research,
                       resolve_fn=resolve, measure_fn=lambda *_a: (10.0, {}))
    assert calls["n"] == 1
    assert seen == first_seen
    rec2 = load_source_tag_locks(cfg)["src_1"]
    assert rec2["researched_at"] == rec["researched_at"]


def test_lock_ready_after_quota_on_a_tries_b(tmp_path):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    from fanops.meta_graph import GraphQuotaExhausted
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_a", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-09-01T00:00:00Z"))
    led.add_source(Source(id="src_b", source_path=str(tmp_path / "b.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-08-01T00:00:00Z"))
    led.save()
    _write_whisper(cfg, "a")
    _write_whisper(cfg, "b")
    names_a = ["a1", "a2", "a3"]
    names_b = ["a1", "a2"]
    client = _SearchClient({n: [_Hit(n)] for n in names_a},
                           media_by_tag={f"#{n}": [_Media(1, "", play_count=8)] for n in names_a})
    attempted = []

    def research(source, _e):
        attempted.append(source.id)
        return names_a if source.id == "src_a" else names_b

    def resolve(_c, tag):
        from fanops.hashtags import _norm
        if _norm(tag) == "#a3":
            raise GraphQuotaExhausted("ig_hashtag_search", code=18, subcode=2207034,
                                      message="resource limits")
        return f"gid-{tag}"

    lock_ready_sources(cfg, client=client, research_fn=research, resolve_fn=resolve,
                       measure_fn=lambda *_a: (10.0, {}))
    assert attempted == ["src_a"]
    rec_a = load_source_tag_locks(cfg)["src_a"]
    assert rec_a["researched_at"]
    assert rec_a["lock"] == ["#a1", "#a2", "#a3"]
    lock_ready_sources(cfg, client=client, research_fn=research, resolve_fn=resolve,
                       measure_fn=lambda *_a: (10.0, {}))
    assert attempted == ["src_a", "src_b"]
    table = load_source_tag_locks(cfg)
    assert table["src_a"]["researched_at"]
    assert table["src_b"]["researched_at"]
    assert table["src_b"]["lock"] == ["#a1", "#a2"]


def test_scrape_only_writes_researched_at_and_lock(tmp_path):
    cfg = _cfg(tmp_path)
    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})
    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda *_a: ["music"])
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["lock"] == ["#music"]
    assert rec["pile"] == ["#music"]


def test_graph_quota_after_scrape_still_stamps(tmp_path):
    from fanops.meta_graph import GraphQuotaExhausted
    cfg = _cfg(tmp_path)
    names = ["a", "b"]
    client = _SearchClient({n: [_Hit(n)] for n in names},
                           media_by_tag={f"#{n}": [_Media(1, "", play_count=8)] for n in names})

    def resolve(_c, tag):
        raise GraphQuotaExhausted("ig_hashtag_search", code=18, subcode=2207034,
                                  message="resource limits")

    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda *_a: names,
                       resolve_fn=resolve, measure_fn=lambda *_a: (10.0, {}))
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["lock"] == ["#a", "#b"]


def test_graph_search_quota_status_ignores_graph_cache_mute(tmp_path):
    from datetime import datetime, timezone
    from fanops.source_tags_sidecar import GRAPH_TAG_CACHE_NAME, graph_search_quota_status, graph_tag_cache_path
    cfg = _cfg(tmp_path)
    p = graph_tag_cache_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    p.write_text(json.dumps({"tags": {}, "searches": [], "quota_exhausted_at": now}))
    assert graph_search_quota_status(cfg) == (0, 30, False)
    assert GRAPH_TAG_CACHE_NAME == "graph_hashtag_cache.json"


def test_graph_cache_write_strips_quota_exhausted_at(tmp_path):
    from datetime import datetime, timezone
    from fanops.source_tags_sidecar import _note_graph_id, graph_tag_cache_path, load_graph_tag_cache
    cfg = _cfg(tmp_path)
    p = graph_tag_cache_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    p.write_text(json.dumps({"tags": {}, "searches": [], "quota_exhausted_at": now}))
    _note_graph_id(cfg, "#music", "gid-#music")
    cache = load_graph_tag_cache(cfg)
    assert "quota_exhausted_at" not in cache
    assert cache["tags"]["#music"]["id"] == "gid-#music"


def test_graph_quota_exhausted_does_not_write_mute(tmp_path):
    from fanops.meta_graph import GraphQuotaExhausted
    from fanops.source_tags_sidecar import load_graph_tag_cache
    cfg = _cfg(tmp_path)
    names = ["a", "b"]
    client = _SearchClient({n: [_Hit(n)] for n in names},
                           media_by_tag={f"#{n}": [_Media(1, "", play_count=8)] for n in names})

    def resolve(_c, tag):
        raise GraphQuotaExhausted("ig_hashtag_search", code=18, subcode=2207034,
                                  message="resource limits")

    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda *_a: names,
                       resolve_fn=resolve, measure_fn=lambda *_a: (10.0, {}))
    cache = load_graph_tag_cache(cfg)
    assert "quota_exhausted_at" not in cache


def _leftover_quota_sidecar(cfg, sid="src_1", names=("#a", "#b"), measured=None):
    names = list(names)
    measured = list(names) if measured is None else list(measured)
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        sid: {
            "pile": names,
            "verified": names,
            "measurements": {n: {"play_count": 10.0} for n in measured},
            "remaining": names,
            "lock": [],
            "quota_exhausted_at": "2026-08-19T13:15:49.118016Z",
            "catalog": list(names),
            "catalog_at": "2026-08-19T13:15:49.118016Z",
        }
    }))


def test_leftover_quota_row_stamps_without_safari_or_graph(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    _freeze_accounts(cfg, {"u": {"until": "2099-01-01T00:00:00+00:00", "streak": 1,
                                 "reason": "LoginRequired"}})
    _leftover_quota_sidecar(cfg)
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        raise AssertionError("finished scrape must not open Safari")

    def resolve(_c, tag):
        raise AssertionError("Graph must not gate leftover lock")

    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: (_ for _ in ()).throw(
        AssertionError("must not re-LLM a leftover pile")), open_client_fn=opener,
                       resolve_fn=resolve, measure_fn=lambda *_a: (10.0, {}))
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["lock"] == ["#a", "#b"]
    assert rec.get("catalog") == ["#a", "#b"]
    assert rec.get("catalog_at")
    assert "quality_pass" not in rec
    assert "quota_exhausted_at" not in rec
    assert seen == []


def test_leftover_incomplete_without_safari_does_not_stamp(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    _freeze_accounts(cfg, {"u": {"until": "2099-01-01T00:00:00+00:00", "streak": 1,
                                 "reason": "LoginRequired"}})
    _leftover_quota_sidecar(cfg, names=("#a", "#b"), measured=("#a",))
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        return SimpleNamespace(_fanops_scrape_user=user)

    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: ["a", "b"], open_client_fn=opener,
                       **_ok_graph())
    rec = load_source_tag_locks(cfg).get("src_1") or {}
    assert not rec.get("researched_at")
    assert rec.get("quota_exhausted_at")
    assert seen == []


def test_lock_ready_stamps_leftover_quota_row_before_next_source(tmp_path):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_a", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-09-01T00:00:00Z"))
    led.add_source(Source(id="src_b", source_path=str(tmp_path / "b.mp4"),
                          state=SourceState.catalogued,
                          created_at="2026-08-01T00:00:00Z"))
    led.save()
    _write_whisper(cfg, "a")
    _write_whisper(cfg, "b")
    _leftover_quota_sidecar(cfg, sid="src_a", names=("#a",))
    attempted = []

    def research(source, _e):
        attempted.append(source.id)
        return ["music"]

    def resolve(_c, tag):
        raise AssertionError("Graph must not skip leftover A")

    lock_ready_sources(cfg, client=_SearchClient({"music": [_Hit("music")]},
                                                 media_by_tag={"#music": [_Media(1, "", play_count=8)]}),
                       research_fn=research, resolve_fn=resolve,
                       measure_fn=lambda *_a: (10.0, {}))
    table = load_source_tag_locks(cfg)
    assert table["src_a"]["researched_at"]
    assert table["src_a"]["lock"] == ["#a"]
    assert table["src_a"].get("catalog") == ["#a"]
    assert "quality_pass" not in table["src_a"]
    assert "src_b" not in table
    assert attempted == []


def test_lock_ready_skips_unfinished_leftover_to_stamp_complete(tmp_path, monkeypatch):
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    _freeze_accounts(cfg, {"u": {"until": "2099-01-01T00:00:00+00:00", "streak": 1,
                                 "reason": "LoginRequired"}})
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_a", source_path=str(tmp_path / "a.mp4"),
                          state=SourceState.catalogued))
    led.add_source(Source(id="src_b", source_path=str(tmp_path / "b.mp4"),
                          state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a")
    _write_whisper(cfg, "b")
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        "src_a": {
            "pile": ["#t0", "#t1", "#t2"],
            "verified": ["#t0"],
            "measurements": {"#t0": {"play_count": 8.0}},
            "remaining": ["#t1", "#t2"],
            "lock": [],
        },
        "src_b": {
            "pile": ["#b"],
            "verified": ["#b"],
            "measurements": {"#b": {"play_count": 10.0}},
            "remaining": ["#b"],
            "lock": [],
            "quota_exhausted_at": "2026-08-19T13:15:49.118016Z",
            "catalog": ["#b"],
            "catalog_at": "2026-08-19T13:15:49.118016Z",
        },
    }))
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        raise AssertionError("no safari")

    lock_ready_sources(cfg, research_fn=lambda *_a: (_ for _ in ()).throw(AssertionError("llm")),
                       open_client_fn=opener,
                       resolve_fn=lambda *_a: (_ for _ in ()).throw(AssertionError("graph")),
                       measure_fn=lambda *_a: (10.0, {}))
    table = load_source_tag_locks(cfg)
    assert not table["src_a"].get("researched_at")
    assert table["src_b"]["researched_at"]
    assert table["src_b"]["lock"] == ["#b"]
    assert seen == []


def test_empty_scrape_pass_stamps_empty_lock(tmp_path):
    cfg = _cfg(tmp_path)
    client = _SearchClient({"music": [_Hit("incomplete"), _Hit("full")]})
    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda *_a: ["music"])
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["lock"] == []
    assert rec["pile"] == ["#music"]


def test_graph_refused_does_not_wipe_scrape_admits(tmp_path):
    from fanops.meta_graph import GraphRefused
    cfg = _cfg(tmp_path)
    client = _SearchClient(
        {"plays": [_Hit("plays")], "likes": [_Hit("likes")]},
        media_by_tag={
            "#plays": [_Media(1, "", play_count=9)],
            "#likes": [_Media(40, "")],
        },
    )

    def resolve(_cfg, tag):
        raise GraphRefused("ig_hashtag_search", message="app not approved")

    ensure_source_lock(cfg, _src(), client=client,
                       research_fn=lambda *_a: ["plays", "likes"],
                       resolve_fn=resolve, measure_fn=lambda *_a: (10.0, {}))
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["lock"] == ["#plays"]
    assert "#likes" not in rec["lock"]


def test_request_captions_opens_without_researched_at(tmp_path):
    from fanops.agentstep import request_path
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Source
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7,
                          reason="r", transcript_excerpt="they slept on me", state=MomentState.decided))
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    assert request_path(cfg, "captions", "clip_1").exists()
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "src_1": {"pile": ["#x"], "lock": [], "researched_at": "2026-08-18T00:00:00Z"},
    }))
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    assert request_path(cfg, "captions", "clip_1").exists()


def _cooldown_used(cfg, user):
    from fanops.hashtag_scrape_policy import _cooldown_path
    p = _cooldown_path(cfg)
    if not p.exists():
        return 0
    raw = json.loads(p.read_text())
    rec = (raw.get("accounts") or {}).get(user) or {}
    return int(rec.get("used") or 0)


def test_injected_client_still_finishes_the_pile(tmp_path, monkeypatch):
    """Tests/manual inject a client — finish the pile. Tick (client is None) is one tag."""
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})
    client._fanops_scrape_user = "u"
    ensure_source_lock(cfg, _src(), client=client, research_fn=lambda *_a: ["music"],
                       **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["lock"] == ["#music"]
    assert _cooldown_used(cfg, "u") == 0


def test_unattended_lock_walks_budget_tags(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    names = [f"t{i}" for i in range(9)]
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        cli = _SearchClient({n: [_Hit(n)] for n in names},
                            media_by_tag={f"#{n}": [_Media(1, "", play_count=8)] for n in names})
        cli._fanops_scrape_user = user
        return cli

    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: names, open_client_fn=opener,
                       **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert not rec.get("researched_at")
    assert rec.get("verified") == ["#t0", "#t1", "#t2", "#t3"]
    assert rec.get("remaining") == [f"#t{i}" for i in range(4, 9)]
    assert seen == ["u"]
    from fanops.ig_safari_shell import reset_safari_tick_slot
    reset_safari_tick_slot()  # second unattended tick
    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: names, open_client_fn=opener,
                       **_ok_graph())
    rec2 = load_source_tag_locks(cfg)["src_1"]
    assert rec2.get("verified") == [f"#t{i}" for i in range(8)]
    assert rec2.get("remaining") == ["#t8"]
    assert not rec2.get("researched_at")
    recs = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    unfinished = [r for r in recs if r.get("outcome") == "scrape_unfinished"]
    assert unfinished
    assert all(r.get("level") != "error" for r in unfinished)
    assert not any(r.get("err") == "scrape_unfinished" for r in recs)


def test_unattended_exact_miss_pass_persists_and_advances(tmp_path, monkeypatch):
    """A pass that only exact-misses must land exact_miss and remaining. The next tick
    searches the rest of the catalog, not those misses, and does not re-research."""
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    monkeypatch.setenv("FANOPS_LOCK_TAGS_PER_PASS", "2")
    names = ["missa", "missb", "hitc", "hitd"]
    research_calls = {"n": 0}
    clients = []

    def research(_s, _e):
        research_calls["n"] += 1
        return list(names)

    def opener(_cfg, user=None):
        cli = _SearchClient(
            {"missa": [], "missb": [], "hitc": [_Hit("hitc")], "hitd": [_Hit("hitd")]},
            media_by_tag={"#hitc": [_Media(1, "", play_count=8)],
                          "#hitd": [_Media(1, "", play_count=9)]},
        )
        cli._fanops_scrape_user = user
        clients.append(cli)
        return cli

    ensure_source_lock(cfg, _src(), research_fn=research, open_client_fn=opener, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert research_calls["n"] == 1
    assert clients[-1].search_calls == ["missa", "missb"]
    assert rec.get("exact_miss") == ["#missa", "#missb"]
    assert rec.get("remaining") == ["#hitc", "#hitd"]
    assert not rec.get("researched_at")
    from fanops.ig_safari_shell import reset_safari_tick_slot
    reset_safari_tick_slot()
    ensure_source_lock(cfg, _src(), research_fn=research, open_client_fn=opener, **_ok_graph())
    assert research_calls["n"] == 1
    assert clients[-1].search_calls == ["hitc", "hitd"]
    rec2 = load_source_tag_locks(cfg)["src_1"]
    assert rec2.get("exact_miss") == ["#missa", "#missb"]
    assert "#missa" not in rec2.get("lock", []) and "#missb" not in rec2.get("lock", [])
    assert rec2.get("researched_at")


def test_lock_tags_per_pass_env_override(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    monkeypatch.setenv("FANOPS_LOCK_TAGS_PER_PASS", "2")
    names = ["t0", "t1", "t2", "t3"]
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        cli = _SearchClient({n: [_Hit(n)] for n in names},
                            media_by_tag={f"#{n}": [_Media(1, "", play_count=8)] for n in names})
        cli._fanops_scrape_user = user
        return cli

    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: names, open_client_fn=opener,
                       **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert not rec.get("researched_at")
    assert rec.get("verified") == ["#t0", "#t1"]
    assert rec.get("remaining") == ["#t2", "#t3"]
    assert seen == ["u"]


def test_all_peers_at_cap_skips_stamp(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    monkeypatch.setenv("FANOPS_HASHTAG_SCRAPE_TRY_CAP", "1")
    names = ["t0", "t1", "t2"]
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        cli = _SearchClient({n: [_Hit(n)] for n in names},
                            media_by_tag={f"#{n}": [_Media(1, "", play_count=8)] for n in names})
        cli._fanops_scrape_user = user
        return cli

    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: names, open_client_fn=opener,
                       **_ok_graph())
    rec = load_source_tag_locks(cfg).get("src_1") or {}
    assert not rec.get("researched_at")
    assert rec.get("verified") == ["#t0"]
    assert rec.get("remaining") == ["#t1", "#t2"]
    assert seen == ["u"]
    _freeze_accounts(cfg, {"u": {"until": "2099-01-01T00:00:00+00:00", "streak": 1,
                                 "reason": "LoginRequired"}})
    seen.clear()

    def dead(_cfg, user=None):
        seen.append(user)
        raise AssertionError("unfinished scrape must not stamp without a seat")

    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: names, open_client_fn=dead,
                       **_ok_graph())
    rec2 = load_source_tag_locks(cfg)["src_1"]
    assert not rec2.get("researched_at")
    assert rec2.get("remaining") == ["#t1", "#t2"]
    assert seen == []


def _write_meas(cfg, tags):
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text(json.dumps({
        t: {"graph_id": f"g-{t}", "measured_at": "2026-08-01T00:00:00Z",
            "play_count": play, "like_count": 2.0}
        for t, play in tags.items()
    }))


def _seed_source_with_tags(cfg, sid, tags, *, title="a session"):
    from fanops.ledger import Ledger
    from fanops.models import (Clip, ClipState, Moment, MomentState, Platform, Post,
                               Source, SourceState)
    led = Ledger.load(cfg)
    led.add_source(Source(id=sid, source_path=str(cfg.root / f"{sid}.mp4"),
                          title=title, state=SourceState.catalogued))
    led.add_moment(Moment(id=f"mom_{sid}", parent_id=sid, content_token="0-7",
                          start=0, end=7, reason="r", state=MomentState.decided))
    led.add_clip(Clip(id=f"clip_{sid}", parent_id=f"mom_{sid}", path="/c.mp4",
                      state=ClipState.rendered,
                      meta_captions={"a/instagram": {"caption": "x", "hashtags": list(tags)}}))
    led.add_post(Post(id=f"post_{sid}", parent_id=f"clip_{sid}", account="a",
                      account_id="id", platform=Platform.instagram, caption="x",
                      hashtags=list(tags)))
    led.save()
    return Ledger.load(cfg)


def test_hydrate_used_measured_writes_hydrated_at_not_researched_at(tmp_path):
    from fanops.caption_compose import posted_text_for, _source_lock_completed
    from fanops.ledger import Ledger
    from fanops.source_tags_shortlist import hydrate_locks_from_known
    cfg = _cfg(tmp_path)
    _write_meas(cfg, {"#hiphop": 90.0, "#lyrics": 50.0, "#rap": 999.0})
    led = _seed_source_with_tags(cfg, "src_1", ["#lyrics", "#hiphop", "#storeonly"])
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        raise AssertionError("used∩measured must not open Safari")

    n = hydrate_locks_from_known(cfg, led)
    rec = load_source_tag_locks(cfg)["src_1"]
    assert n == 1
    assert not rec.get("researched_at")
    assert rec["hydrated_at"]
    assert rec["lock"][0] == "#hiphop"
    assert "#lyrics" in rec["lock"]
    assert "#storeonly" in rec["lock"]
    assert "#rap" not in rec["lock"]
    assert not _source_lock_completed(cfg, _src("src_1"))
    lock_ready_sources(cfg, open_client_fn=opener, research_fn=lambda *_a: ["music"])
    assert seen == []
    assert not load_source_tag_locks(cfg)["src_1"].get("researched_at")
    post = Ledger.load(cfg).posts["post_src_1"]
    text = posted_text_for(cfg, Ledger.load(cfg), post)
    assert text == "x"                               # U3: a hydrated lock is not the posted line; tag_line's is


def test_hydrate_store_tag_not_on_source_stays_out(tmp_path):
    from fanops.source_tags_shortlist import hydrate_locks_from_known
    cfg = _cfg(tmp_path)
    _write_meas(cfg, {"#hiphop": 90.0, "#rap": 999.0})
    led = _seed_source_with_tags(cfg, "src_1", ["#hiphop"])
    hydrate_locks_from_known(cfg, led)
    assert load_source_tag_locks(cfg)["src_1"]["lock"] == ["#hiphop"]
    assert not load_source_tag_locks(cfg)["src_1"].get("researched_at")


def test_hydrate_merges_used_into_completed_lock(tmp_path):
    from fanops.source_tags_shortlist import hydrate_locks_from_known
    cfg = _cfg(tmp_path)
    _write_meas(cfg, {"#hiphop": 90.0})
    led = _seed_source_with_tags(cfg, "src_1", ["#hiphop"])
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "src_1": {"pile": ["#jussiesmollett"], "lock": ["#jussiesmollett"],
                  "researched_at": "2026-08-19T00:00:00Z"},
    }))
    hydrate_locks_from_known(cfg, led)
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["lock"] == ["#jussiesmollett"]
    assert rec["researched_at"] == "2026-08-19T00:00:00Z"
    assert not rec.get("hydrated_at")
    assert "#hiphop" not in rec["lock"]


def test_known_lock_caps_at_twelve(tmp_path):
    from fanops.source_tags_shortlist import known_lock
    used = [f"#u{i}" for i in range(20)]
    measurements = {t: {"play_count": float(i + 1)} for i, t in enumerate(used)}
    lock = known_lock([], measurements, used, n=12)
    assert len(lock) == 12
    assert lock[0] == "#u19"
    assert "#u0" not in lock


def test_pile_cache_hit_stamps_without_safari(tmp_path):
    cfg = _cfg(tmp_path)
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({
        "src_1": {"pile": ["#music"], "verified": [], "remaining": ["#music"], "lock": [],
                  "catalog": ["#music"], "catalog_at": "2026-08-19T13:15:49.118016Z"},
    }))
    _write_meas(cfg, {"#music": 8.0})
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        raise AssertionError("cache hit must not open Safari")

    ensure_source_lock(cfg, _src(), research_fn=lambda *_a: (_ for _ in ()).throw(
        AssertionError("must not re-LLM")), open_client_fn=opener, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    assert rec["lock"] == ["#music"]
    assert rec.get("catalog") == ["#music"]
    assert rec.get("catalog_at")
    assert "quality_pass" not in rec
    assert seen == []


def test_lock_ready_does_not_mass_stamp_via_hydrate(tmp_path):
    from fanops.source_tags_shortlist import hydrate_locks_from_known
    cfg = _cfg(tmp_path)
    _write_meas(cfg, {"#hiphop": 90.0, "#lyrics": 50.0})
    _seed_source_with_tags(cfg, "src_a", ["#hiphop"])
    _seed_source_with_tags(cfg, "src_b", ["#lyrics"])
    seen = []

    def opener(_cfg, user=None):
        seen.append(user)
        raise AssertionError("lock_ready must not open Safari for hydrate")

    lock_ready_sources(cfg, open_client_fn=opener, research_fn=lambda *_a: ["music"])
    table = load_source_tag_locks(cfg)
    assert "src_a" not in table and "src_b" not in table
    assert seen == []
    n = hydrate_locks_from_known(cfg, __import__("fanops.ledger", fromlist=["Ledger"]).Ledger.load(cfg))
    assert n == 2
    table = load_source_tag_locks(cfg)
    assert table["src_a"]["lock"] == ["#hiphop"]
    assert table["src_b"]["lock"] == ["#lyrics"]
    assert not table["src_a"].get("researched_at") and not table["src_b"].get("researched_at")
    assert table["src_a"]["hydrated_at"] and table["src_b"]["hydrated_at"]


def test_pool_shortlist_then_scrape_completes(tmp_path):
    """Pool stage: research_fn shortlist → Safari scrape → researched_at + lock ⊆ shortlist."""
    cfg = _cfg(tmp_path)
    shortlist = ["alpha", "beta", "gamma"]
    client = _SearchClient(
        {n: [_Hit(n)] for n in shortlist},
        media_by_tag={f"#{n}": [_Media(1, "", play_count=i + 1)] for i, n in enumerate(shortlist)},
    )
    ensure_source_lock(cfg, _src(), client=client,
                       research_fn=lambda _s, _e: shortlist, **_ok_graph())
    rec = load_source_tag_locks(cfg)["src_1"]
    assert rec["researched_at"]
    shortlist_norm = {f"#{n}" for n in shortlist}
    assert set(rec["lock"]) <= shortlist_norm
    assert rec.get("catalog") == [f"#{n}" for n in shortlist]


_KEPT = {
    "src_other": {
        "pile": ["#kept"],
        "lock": ["#kept"],
        "researched_at": "2026-01-01T00:00:00Z",
        "catalog": ["#kept"],
        "catalog_at": "2026-01-01T00:00:00Z",
    }
}


def _plant_other(cfg):
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(_KEPT))
    return p


def test_missing_sidecar_reads_empty_and_never_ships_the_stored_hashes(tmp_path):
    from fanops.caption_compose import posted_text_for
    cfg = _cfg(tmp_path)
    assert load_source_tag_locks(None) == {}
    assert not source_tag_locks_path(cfg).exists()
    assert load_source_tag_locks(cfg) == {}
    led = _seed_source_with_tags(cfg, "src_1", ["#keep"])
    post = led.posts["post_src_1"].model_copy(update={"caption": "stored line #keep"})
    assert posted_text_for(cfg, led, post) == "stored line"      # U3: no fallback to the stored hashes
    assert not source_tag_locks_path(cfg).exists()


def test_corrupt_sidecar_does_not_ship_as_a_missing_lock(tmp_path):
    from fanops.caption_compose import posted_text_for
    cfg = _cfg(tmp_path)
    led = _seed_source_with_tags(cfg, "src_1", ["#keep"])
    post = led.posts["post_src_1"].model_copy(update={"caption": "stored line #keep"})
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{")
    with pytest.raises(ControlFileError):
        posted_text_for(cfg, led, post)
    assert p.read_text() == "{"


def test_corrupt_or_non_object_sidecar_is_not_empty_and_not_replaced(tmp_path):
    from fanops.source_tags_sidecar import _stamp_source
    cfg = _cfg(tmp_path)
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    for body in ("{", "[]", "null"):
        p.write_text(body)
        with pytest.raises(ControlFileError):
            load_source_tag_locks(cfg)
        with pytest.raises(ControlFileError):
            _stamp_source(cfg, {}, "src_1", ["#music"], ["#music"],
                          catalog=["#music"], catalog_at="2026-01-02T00:00:00Z")
        with pytest.raises(ControlFileError):
            ensure_source_lock(cfg, _src(), research_fn=lambda *_a: ["music"])
        assert p.read_text() == body


def test_unreadable_sidecar_is_not_empty_and_not_replaced(tmp_path):
    cfg = _cfg(tmp_path)
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(_KEPT)
    p.write_text(body)
    p.chmod(0)
    called = {"n": 0}

    def research(*_a):
        called["n"] += 1
        return ["music"]

    try:
        with pytest.raises(ControlFileError):
            load_source_tag_locks(cfg)
        with pytest.raises(ControlFileError):
            ensure_source_lock(cfg, _src(), research_fn=research)
        assert called["n"] == 0
    finally:
        p.chmod(0o644)
    assert p.read_text() == body


def test_stamp_source_merges_into_latest_sidecar(tmp_path):
    from fanops.source_tags_sidecar import _stamp_source
    cfg = _cfg(tmp_path)
    p = _plant_other(cfg)
    stale: dict = {}
    _stamp_source(cfg, stale, "src_1", ["#music"], ["#music"],
                  catalog=["#music"], catalog_at="2026-01-02T00:00:00Z")
    table = json.loads(p.read_text())
    assert table["src_other"]["lock"] == ["#kept"]
    assert table["src_other"]["researched_at"] == "2026-01-01T00:00:00Z"
    assert table["src_1"]["lock"] == ["#music"]
    assert table["src_1"]["researched_at"]
    assert "src_other" not in stale


def test_ensure_source_lock_does_not_clobber_a_stamp_during_scrape(tmp_path):
    cfg = _cfg(tmp_path)
    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})

    class _Plant(_SearchClient):
        def search_hashtags(self, query):
            _plant_other(cfg)
            return super().search_hashtags(query)

    planted = _Plant(client.search_by_query, media_by_tag=client.media_by_tag)
    ensure_source_lock(cfg, _src(), client=planted, research_fn=lambda *_a: ["music"])
    table = json.loads(source_tag_locks_path(cfg).read_text())
    assert table["src_other"]["lock"] == ["#kept"]
    assert table["src_other"]["researched_at"] == "2026-01-01T00:00:00Z"
    assert table["src_1"]["lock"] == ["#music"]
    assert table["src_1"]["researched_at"]


def test_unfinished_scrape_does_not_clobber_a_stamp_during_the_walk(tmp_path, monkeypatch):
    from fanops.ig_safari_shell import reset_safari_tick_slot
    cfg = _cfg(tmp_path)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    names = [f"t{i}" for i in range(5)]

    def opener(_cfg, user=None):
        _plant_other(cfg)
        cli = _SearchClient({n: [_Hit(n)] for n in names},
                            media_by_tag={f"#{n}": [_Media(1, "", play_count=8)] for n in names})
        cli._fanops_scrape_user = user
        return cli

    reset_safari_tick_slot()
    try:
        ensure_source_lock(cfg, _src(), research_fn=lambda *_a: names, open_client_fn=opener)
    finally:
        reset_safari_tick_slot()
    table = json.loads(source_tag_locks_path(cfg).read_text())
    assert table["src_other"]["lock"] == ["#kept"]
    assert table["src_other"]["researched_at"] == "2026-01-01T00:00:00Z"
    assert not table["src_1"].get("researched_at")
    assert table["src_1"].get("verified")


def test_stamp_refuses_when_scrape_leaves_the_sidecar_corrupt(tmp_path):
    cfg = _cfg(tmp_path)
    p = source_tag_locks_path(cfg)
    client = _SearchClient({"music": [_Hit("music")]},
                           media_by_tag={"#music": [_Media(1, "", play_count=8)]})

    class _Tear(_SearchClient):
        def search_hashtags(self, query):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("{")
            return super().search_hashtags(query)

    torn = _Tear(client.search_by_query, media_by_tag=client.media_by_tag)
    with pytest.raises(ControlFileError):
        ensure_source_lock(cfg, _src(), client=torn, research_fn=lambda *_a: ["music"])
    assert p.read_text() == "{"


def test_a_rate_limited_nomination_records_nothing_against_the_source(tmp_path):
    """The LLM's rate or quota is not this video's failure: no research_fail, no row, and no seat used (False), so
    the walk goes on. Fails on 00b2777c, which logged research_fail for every nominator exception (three per
    canary tick)."""
    from fanops.llm_errors import LlmRateLimitError
    cfg = _cfg(tmp_path)

    def refused(_s, _e):
        raise LlmRateLimitError("claude rate-limited (status=429) after 4 retries: Error: usage limit")
    assert ensure_source_lock(cfg, _src(), research_fn=refused, open_client_fn=lambda _cfg: None) is False
    assert not source_tag_locks_path(cfg).exists()
    assert "research_fail" not in cfg.log_path.read_text()


def test_a_tripped_breaker_holds_the_nomination_without_spawning_claude(tmp_path, mocker):
    """The walk's real nominator waits on the root's breaker: no claude, no row, no research_fail, no Safari seat."""
    from fanops.ledger import Ledger
    from fanops.llm import claude_json
    from fanops.llm_errors import LlmRateLimitError
    from fanops.models import Source, SourceState
    from fanops.source_tags_shortlist import shortlist_source_tags
    from claude_fakes import claude
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"), state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a", text="The jury heard Tory Lanez fired at Megan Thee Stallion.")
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", {"type": "object"}, cfg=cfg)               # one refusal trips the root's breaker
    before, opened = len(spawns), []
    lock_ready_sources(cfg, research_fn=partial(shortlist_source_tags, cfg=cfg),
                       open_client_fn=lambda _cfg, user=None, **_k: opened.append(user))
    assert len(spawns) == before and opened == []
    assert not source_tag_locks_path(cfg).exists()
    assert "research_fail" not in cfg.log_path.read_text()


def _two_sources(cfg, tmp_path):
    """src_new (the newest) and src_old: catalogued, each with a transcript, neither named."""
    from fanops.ledger import Ledger
    from fanops.models import Source, SourceState
    led = Ledger.load(cfg)
    for sid, day in (("src_new", "02"), ("src_old", "01")):
        led.add_source(Source(id=sid, source_path=str(tmp_path / f"{sid}.mp4"), state=SourceState.catalogued,
                              created_at=f"2026-12-{day}T00:00:00Z"))
        _write_whisper(cfg, sid)
    led.save()


def _age_failed_naming(cfg, sid, age):
    """Move one row's `catalog_failed_at` `age` into the past: the walk reads the real clock."""
    from datetime import datetime, timezone
    from fanops.timeutil import iso_z
    table = load_source_tag_locks(cfg)
    table[sid]["catalog_failed_at"] = iso_z(datetime.now(timezone.utc) - age)
    source_tag_locks_path(cfg).write_text(json.dumps(table))


def test_a_failed_naming_waits_and_the_next_source_is_named(tmp_path):
    """Negative control: a nominator that fails for this video's own reason (a schema error) stamps its row
    `catalog_failed_at`; the next tick names the next source, and the failed one gets exactly one retry once
    RETRY_AFTER has passed. Fails on 3ad9adb2: the newest source was nominated, failed and ended the walk on
    every tick (canary u5b: three research_fail on one source, no nominator event for the other two)."""
    from datetime import timedelta
    from fanops.llm_errors import LlmSchemaError
    from fanops.source_tags_sidecar import RETRY_AFTER
    cfg = _cfg(tmp_path)
    _two_sources(cfg, tmp_path)
    named = []

    def research(source, _e):
        named.append(source.id)
        if source.id == "src_new":
            raise LlmSchemaError("shortlist reply has no names list (NoneType)")
        return ["music"]

    lock_ready_sources(cfg, research_fn=research)
    assert named == ["src_new"]
    assert list(load_source_tag_locks(cfg)) == ["src_new"]
    assert list(load_source_tag_locks(cfg)["src_new"]) == ["catalog_failed_at"]
    lock_ready_sources(cfg, research_fn=research)
    assert named == ["src_new", "src_old"]
    _only_catalog(cfg, ["#music"], sid="src_old")
    _age_failed_naming(cfg, "src_new", RETRY_AFTER - timedelta(minutes=1))
    lock_ready_sources(cfg, research_fn=research)
    assert named == ["src_new", "src_old"]                              # a minute short: still waiting
    _age_failed_naming(cfg, "src_new", RETRY_AFTER + timedelta(minutes=1))
    lock_ready_sources(cfg, research_fn=research)
    lock_ready_sources(cfg, research_fn=research)
    assert named == ["src_new", "src_old", "src_new"]                   # one retry; it failed again, so it waits


def test_a_held_naming_stamps_nothing_and_the_seat_goes_to_the_next_source(tmp_path, mocker, monkeypatch):
    """Negative control: a nomination the rate-limit breaker held is the LLM's, not this video's, so nothing is
    stamped. It used no seat, so the walk goes on and the next source's Safari scrape (the walk's non-LLM
    work) runs that tick. Fails on 3ad9adb2: the held nomination ended the walk on every tick of the outage."""
    from fanops.llm import claude_json
    from fanops.llm_errors import LlmRateLimitError
    from fanops.source_tags_shortlist import shortlist_source_tags
    from claude_fakes import claude
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "mark")
    cfg = _cfg(tmp_path)
    _two_sources(cfg, tmp_path)
    source_tag_locks_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    source_tag_locks_path(cfg).write_text(json.dumps({"src_old": {
        "pile": ["#music"], "verified": [], "remaining": ["#music"], "lock": [],
        "catalog": ["#music"], "catalog_at": "2026-12-01T00:00:00Z"}}))
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", {"type": "object"}, cfg=cfg)               # one refusal trips the root's breaker
    before, opened = len(spawns), []
    client = _SearchClient({"music": [_Hit("music")]}, media_by_tag={"#music": [_Media(1, "", play_count=8)]})

    def opener(_cfg, user=None, **_k):
        opened.append(user)
        return client

    lock_ready_sources(cfg, research_fn=partial(shortlist_source_tags, cfg=cfg), open_client_fn=opener,
                       **_ok_graph())
    table = load_source_tag_locks(cfg)
    assert len(spawns) == before and "src_new" not in table                # held: no claude, nothing stamped
    assert "research_fail" not in cfg.log_path.read_text()
    assert opened == ["mark"] and client.search_calls == ["music"]       # the tick's seat went to src_old
    assert table["src_old"]["lock"] == ["#music"] and table["src_old"]["researched_at"]


def test_a_landed_naming_clears_the_failed_stamp(tmp_path):
    """Positive control: once RETRY_AFTER has passed, a naming that lands rebuilds the row with its catalog and
    without `catalog_failed_at`."""
    from datetime import timedelta
    from fanops.ledger import Ledger
    from fanops.llm_errors import LlmSchemaError
    from fanops.models import Source, SourceState
    from fanops.source_tags_sidecar import RETRY_AFTER
    cfg = _cfg(tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path=str(tmp_path / "a.mp4"), state=SourceState.catalogued))
    led.save()
    _write_whisper(cfg, "a")
    replies = [LlmSchemaError("shortlist reply has no names list (NoneType)"), ["music"]]

    def research(_s, _e):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    lock_ready_sources(cfg, research_fn=research)
    assert list(load_source_tag_locks(cfg)["src_1"]) == ["catalog_failed_at"]
    _age_failed_naming(cfg, "src_1", RETRY_AFTER + timedelta(minutes=1))
    lock_ready_sources(cfg, research_fn=research)
    assert replies == []
    assert "catalog_failed_at" not in _only_catalog(cfg, ["#music"])
