# tests/test_persona_corpus.py
# Caption hashtags are the source lock (`ship_from_lock`). Persona.hashtag_corpus is leftover
# unused state (hydrated onto Account at load). request_captions carries the lock, not corpus.
import json
from datetime import datetime, timezone
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, Moment, Source, MomentState, ClipState, Platform, CaptionSet, CaptionItem
from fanops.accounts import Accounts, Account
from fanops import personas as core
from fanops import persona_directives
from fanops import persona_store
from fanops.prompts import caption_prompt
from fanops.agentstep import response_path, request_path, latest_request_id
from fanops.caption import request_captions, ingest_captions
from fanops.source_tags_sidecar import source_tag_locks_path

STORE = ["#hiphop", "#rap"]  # the measurement cache as an ordered menu


# --- vet_hashtags(corpus=...) — the deterministic gate -----------------------------------------


def test_persona_facts_failopen_on_weird_corpus(tmp_path):
    # D6: persona_facts is the Personas-page transparency read. Call the real compiler on a real Persona
    # (hashtag_corpus is leftover unused state — caption tags are the source lock).
    cfg = Config(root=tmp_path)
    p = core.Persona(id="p", voice="v", cut_policy=["storytelling"], hashtag_corpus=["#detroitrap", "not-a-real-tag"])
    facts = persona_directives.persona_facts(cfg, p)
    assert facts["framing"] == "top" and facts["lead_tags"] == []


# --- Account hydrates its corpus from the linked persona ---------------------------------------


def test_account_hydrates_hashtag_corpus_from_persona(tmp_path):
    cfg = Config(root=tmp_path)
    pid = persona_store.add_persona(cfg, name="P1", voice="v1", niche=["hiphop"])
    persona_store.apply_auto_corpus(cfg, pid, tags=["#detroitrap"], meta={})
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "platforms": ["instagram"], "status": "active", "persona_id": pid}]})
    )
    a = Accounts.load(cfg).accounts[0]
    assert a.hashtag_corpus == ["#detroitrap"]


def test_unlinked_account_corpus_is_empty(tmp_path):
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "platforms": ["instagram"], "status": "active"}]})
    )
    assert Accounts.load(cfg).accounts[0].hashtag_corpus == []


# --- caption request/ingest carry + apply the corpus -------------------------------------------


def _write_lock(cfg, sid, lock, pile=None):
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                sid: {"pile": list(pile or lock), "lock": list(lock), "researched_at": "2026-08-17T00:00:00Z"},
            }
        )
    )


def _clip(led, transcript="they slept on me", cfg=None):
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt=transcript,
            state=MomentState.decided,
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    if cfg is not None:
        _write_lock(cfg, "src_1", [])


def _write_meas_tags(cfg, tags, sizes=None):
    now = "2026-07-01T00:00:00+00:00"
    sizes = sizes or {}
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text(
        json.dumps(
            {
                t: {"graph_id": f"g{t}", "like_count": 100, "media_count": sizes.get(t, 1000.0), "measured_at": now}
                for t in tags
            }
        )
    )


def _accounts_with_corpus(cfg, corpus):
    a = Accounts(cfg)
    a.accounts = [Account(handle="a", platforms=[Platform.instagram], hashtag_corpus=corpus)]
    return a


def test_request_captions_carries_source_measured_lead_not_persona_corpus(tmp_path):
    """HV1-PR3: request carries no content_tags / no ASR corpus lead (lock only)."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, transcript="detroit rap bars fire", cfg=cfg)
    _write_meas_tags(
        cfg, ["#detroit", "#rap", "#bars", "#fire", "#alphacorpus"], {"#detroit": 5000.0, "#alphacorpus": 10.0}
    )
    accts = _accounts_with_corpus(cfg, ["#alphacorpus", "#betacorpus", "#gammacorpus"])
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)], accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "content_tags" not in payload
    assert "corpus" not in payload["surfaces"][0]
    assert accts.accounts[0].hashtag_corpus == ["#alphacorpus", "#betacorpus", "#gammacorpus"]


def test_request_captions_omits_corpus_when_no_measured_overlap(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg=cfg)
    accts = _accounts_with_corpus(cfg, ["#detroitrap"])
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)], accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "corpus" not in payload["surfaces"][0]  # cold cache / no overlap -> no key


def test_ingest_uses_source_corpus_lead_not_persona_monopoly(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, transcript="detroit rap bars fire", cfg=cfg)
    lock = ["#detroit", "#rap"]
    _write_lock(cfg, "src_1", lock)
    _write_meas_tags(
        cfg, ["#detroit", "#rap", "#bars", "#fire", "#alphacorpus"], {"#detroit": 9000.0, "#alphacorpus": 5.0}
    )
    accts = _accounts_with_corpus(cfg, ["#alphacorpus", "#betacorpus"])
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)], accounts=accts)
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(
                    surface="a/instagram",
                    caption="they slept on me",
                    language="en",
                    hashtags=["#detroit", "#alphacorpus", "#betacorpus"],
                ),
            ],
        ).model_dump_json()
    )
    ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    shipped = c.meta_captions["a/instagram"]["hashtags"]
    assert "#detroit" in shipped
    assert "#alphacorpus" not in shipped and "#betacorpus" not in shipped
    assert c.held is False and c.state is ClipState.captioned


# --- the prompt surfaces the corpus rule -------------------------------------------------------


def test_caption_prompt_has_no_corpus_preference_rule():
    payload = {
        "language": "en",
        "surfaces": [{"surface": "a/instagram", "platform": "instagram", "corpus": ["#detroitrap"]}],
    }
    out = caption_prompt(payload)
    assert "prefer the tags in that surface's `corpus`" not in out.lower()
    assert "UNION" not in out


# --- MOL-513 (C-3): per-surface hashtag_store = persona aligned pool -------------------------


def _write_meas(cfg, rows):
    """rows: {tag: (like_count, from_anchor_or_None)} — fresh evidence for _aligned_pool."""
    now = datetime.now(timezone.utc).isoformat()
    data = {}
    for tag, (metric, src) in rows.items():
        rec = {
            "graph_id": "id-" + tag.lstrip("#"),
            "like_count": metric,
            "measured_at": now,
            "media_count": 50_000.0,
        }  # MOL-714: non-niche needs volume floor
        if src:
            rec["from"] = {src: 2}  # MOL-665: relatedness bar needs hits>=2
        data[tag] = rec
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text(json.dumps(data))


def test_request_captions_carries_per_surface_aligned_store(tmp_path):
    # HV1-PR3: both surfaces of a source get the SAME lock, not per-persona aligned pools.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg=cfg)
    lock = ["#lockone", "#locktwo"]
    _write_lock(cfg, "src_1", lock)
    pid_a = persona_store.add_persona(cfg, name="Hip", voice="va", niche=["hiphop"], id="pa")
    pid_b = persona_store.add_persona(cfg, name="Pod", voice="vb", niche=["podcast"], id="pb")
    _write_meas(
        cfg,
        {
            "#hiphop": (100, None),
            "#detroitrap": (900, "#hiphop"),
            "#podcast": (200, None),
            "#interview": (800, "#podcast"),
            "#globalwinner": (9999, None),
        },
    )
    a = Accounts(cfg)
    a.accounts = [
        Account(handle="a", platforms=[Platform.instagram], persona_id=pid_a),
        Account(handle="b", platforms=[Platform.instagram], persona_id=pid_b),
    ]
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("b", Platform.instagram)], accounts=a)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "hashtag_store" not in payload  # root key gone (MOL-513)
    by = {s["surface"]: s for s in payload["surfaces"]}
    sa, sb = by["a/instagram"]["hashtag_store"], by["b/instagram"]["hashtag_store"]
    assert sa == lock and sb == lock
    assert "corpus" not in by["a/instagram"] and "content_tags" not in payload
    prompt = caption_prompt(payload)
    a_rule = prompt.split('For surface "a/instagram"', 1)[1].split('For surface "b/instagram"', 1)[0]
    assert "#lockone" in a_rule and "#locktwo" in a_rule


def test_request_captions_omits_hashtag_store_when_no_aligned_pool(tmp_path):
    import inspect
    from fanops.caption import request_captions as req_fn

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg=cfg)
    # Empty completed lock -> empty/absent store. Never fail-open to the 80-pile.
    accts = _accounts_with_corpus(cfg, [])
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)], accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "hashtag_store" not in payload
    assert "hashtag_store" not in payload["surfaces"][0]
    assert "_per_account_hashtag_stores" not in inspect.getsource(req_fn)


# --- MOL-511 (C-1): ingest consumes the per-surface hashtag_store written by C-3 -----------------


def test_ingest_uses_request_hashtag_store_not_global_cache(tmp_path):
    # HV1-PR3: request writes the source lock on every surface; ingest vets that lock.
    # Off-lock tags die on both surfaces even when they sit in the global cache.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg=cfg)
    lock = ["#detroitrap"]
    _write_lock(cfg, "src_1", lock)
    _write_meas(
        cfg,
        {
            "#hiphop": (100, None),
            "#detroitrap": (900, "#hiphop"),
            "#podcast": (200, None),
            "#interview": (800, "#podcast"),
            "#globalwinner": (9999, None),
        },
    )
    a = Accounts(cfg)
    a.accounts = [
        Account(handle="a", platforms=[Platform.instagram]),
        Account(handle="b", platforms=[Platform.instagram]),
    ]
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("b", Platform.instagram)], accounts=a)
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(
                    surface="a/instagram", caption="x", hashtags=["#detroitrap", "#interview", "#globalwinner"]
                ),
                CaptionItem(
                    surface="b/instagram", caption="x", hashtags=["#detroitrap", "#interview", "#globalwinner"]
                ),
            ],
        ).model_dump_json()
    )
    ingest_captions(led, cfg, "clip_1")
    ta = led.clips["clip_1"].meta_captions["a/instagram"]["hashtags"]
    tb = led.clips["clip_1"].meta_captions["b/instagram"]["hashtags"]
    assert ta == tb
    assert "#detroitrap" in ta
    assert "#interview" not in ta and "#globalwinner" not in ta


def test_ingest_stores_agent_picks_intersect_lock(tmp_path):
    """Agent picks off-lock are trimmed; survivors are like_rank_key, not pick order."""
    from fanops.hashtags import like_rank_key, ship_from_lock

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg=cfg)
    lock = ["#alpha", "#beta", "#gamma", "#delta"]
    _write_lock(cfg, "src_1", lock)
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    picks = ["#gamma", "#invented", "#alpha", "#offmenu", "#beta"]
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(surface="a/instagram", caption="x", hashtags=picks),
            ],
        ).model_dump_json()
    )
    ingest_captions(led, cfg, "clip_1")
    shipped = led.clips["clip_1"].meta_captions["a/instagram"]["hashtags"]
    assert shipped == ship_from_lock(picks, lock, artist_name=cfg.artist_name, measurements={})
    assert shipped == sorted(["#gamma", "#alpha", "#beta"], key=lambda t: like_rank_key(t, None))


# --- MOL-512 (C-2): persona_facts lead_tags use this persona's aligned pool --------------------


def test_persona_facts_lead_tags_are_not_the_caption_menu(tmp_path):
    """persona_facts must not present corpus / aligned-pool tags as caption leads."""
    cfg = Config(root=tmp_path)
    pid = persona_store.add_persona(cfg, name="Hip", voice="va", niche=["hiphop"], id="pa")
    _write_meas(
        cfg,
        {
            "#hiphop": (100, None),
            "#detroitrap": (900, "#hiphop"),
            "#podcast": (200, None),
            "#interview": (800, "#podcast"),
            "#globalwinner": (9999, None),
        },
    )
    per = core.Personas.load(cfg).get(pid)
    assert persona_directives.persona_facts(cfg, per)["lead_tags"] == []


# --- HV1-PR3: caption menu is the source lock ---------------------------------------------------


def test_request_captions_lock_is_same_on_every_surface(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg=cfg)
    lock = ["#alpha", "#beta", "#gamma"]
    _write_lock(cfg, "src_1", lock)
    _write_meas_tags(cfg, lock, {"#alpha": 100.0})
    accts = Accounts(cfg)
    accts.accounts = [
        Account(handle="a", platforms=[Platform.instagram]),
        Account(handle="b", platforms=[Platform.tiktok]),
    ]
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("b", Platform.tiktok)], accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "content_tags" not in payload
    assert "corpus" not in payload
    for s in payload["surfaces"]:
        assert s["hashtag_store"] == lock
        assert "corpus" not in s
    assert set(payload.get("hashtag_metrics", {})).issubset(set(lock))


def test_request_without_lock_drops_invented_tags_sentence_stays(tmp_path):
    import inspect
    from fanops.caption import request_captions as req_fn

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg=cfg)
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "hashtag_store" not in payload["surfaces"][0]
    assert "_per_account_hashtag_stores" not in inspect.getsource(req_fn)
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(
                    surface="a/instagram", caption="they slept. not anymore.", hashtags=["#invented", "#music"]
                ),
            ],
        ).model_dump_json()
    )
    ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.held is False
    mc = c.meta_captions["a/instagram"]
    assert mc["caption"] == "they slept. not anymore."
    assert mc["hashtags"] == []


def test_request_without_lock_tags_only_still_holds(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg=cfg)
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(surface="a/instagram", caption="#invented #music", hashtags=["#invented", "#music"]),
            ],
        ).model_dump_json()
    )
    ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.held is True and c.state is ClipState.held
    assert "caption_tags_only" in (c.held_reason or "")
