import json

import pytest
from tag_line_fakes import line, qualify

from fanops.accounts import Account, Accounts, AccountStatus
from fanops.agentstep import latest_request_id, request_path, response_path
from fanops.caption import ingest_captions, request_captions
from fanops.caption_compose import compose_posted_caption, posted_text_for
from fanops.caption_ingest import brand_risk_flag, is_tags_only_caption
from fanops.config import Config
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
    SourceState,
)
from fanops.source_tags_sidecar import source_tag_locks_path


def _ensure_completed_lock(cfg, sid="src_1", lock=()):
    """HV1-WALK: completed sidecar (researched_at + lock list). Empty list is a completed empty lock."""
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    table = {}
    if p.exists():
        try:
            raw = json.loads(p.read_text())
            table = raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            table = {}
    rec = table.get(sid)
    if isinstance(rec, dict) and isinstance(rec.get("researched_at"), str) and rec.get("researched_at", "").strip():
        return
    tags = list(lock)
    table[sid] = {"pile": tags, "lock": tags, "researched_at": "2026-08-17T00:00:00Z"}
    p.write_text(json.dumps(table))


def _clip(led, cfg):
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt="they slept on me",
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    _ensure_completed_lock(cfg, "src_1")


def test_brand_risk_flags_offbrand_english():
    assert brand_risk_flag("sorry pls stream my song 🥺") is not None
    assert brand_risk_flag("link in bio, official drop from the label") is not None
    assert brand_risk_flag("no warning. just impact. 🔥") is None


def test_brand_risk_flags_offbrand_arabic():
    # FIX F33: Arabic begging/please-stream must be caught too.
    assert brand_risk_flag("اسمعوا الأغنية من فضلكم 🥺") is not None  # "please listen"
    assert brand_risk_flag("لينك في البايو") is not None  # "link in bio"
    assert brand_risk_flag("ما في تحذير. بس تأثير.") is None  # clean bravado


def test_request_captions_writes_surfaces_and_language(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    surfaces = [("a", Platform.instagram), ("a", Platform.tiktok)]
    led = request_captions(led, cfg, "clip_1", surfaces)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert {s["surface"] for s in payload["surfaces"]} == {"a/instagram", "a/tiktok"}
    assert payload["transcript_excerpt"] == "they slept on me"
    assert payload["language"] == "en"
    assert led.clips["clip_1"].state is ClipState.captions_requested


def test_request_captions_two_moments_share_lock_and_differ_by_window(tmp_path, mocker):
    # One source lock on every surface. Each moment carries its own window stills, start, and excerpt.
    # The on-screen hook is not the caption sentence and is not a caption-item field.
    from tests.fixtures.speech_segments import talk_seg

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    media = tmp_path / "source.mp4"
    media.write_bytes(b"x")
    led.add_source(
        Source(
            id="src_1",
            source_path=str(media),
            language="en",
            duration=80.0,
            transcript=[
                talk_seg("opening bar lands here", start=1.0, end=6.0),
                talk_seg("later verse hits different", start=32.0, end=38.0),
            ],
            signal_peaks=[
                {"t": 3.0, "kind": "scene_cut", "score": 0.8},
                {"t": 35.0, "kind": "scene_cut", "score": 0.4},
                {"t": 70.0, "kind": "scene_cut", "score": 0.1},
            ],
        )
    )
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="opening",
            transcript_excerpt="stale one",
            hook="DO NOT COPY THIS HOOK",
        )
    )
    led.add_moment(
        Moment(
            id="mom_2",
            parent_id="src_1",
            content_token="30-40",
            start=30,
            end=40,
            reason="later",
            transcript_excerpt="stale two",
            hook="ALSO NOT THE CAPTION",
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c1.mp4", state=ClipState.rendered))
    led.add_clip(Clip(id="clip_2", parent_id="mom_2", path="/c2.mp4", state=ClipState.rendered))
    lock = ["#alpha", "#beta", "#gamma"]
    _ensure_completed_lock(cfg, "src_1", lock=tuple(lock))

    def _frames(_cfg, src, start, end, segments=None):
        return [f"{src.id}:{start:.1f}-{end:.1f}.jpg"]

    mocker.patch("fanops.moments._window_frames", side_effect=_frames)
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("a", Platform.tiktok)])
    request_captions(led, cfg, "clip_2", [("a", Platform.instagram), ("a", Platform.tiktok)])
    p1 = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    p2 = json.loads(request_path(cfg, "captions", "clip_2").read_text())
    stores_1 = [s["hashtag_store"] for s in p1["surfaces"]]
    stores_2 = [s["hashtag_store"] for s in p2["surfaces"]]
    assert stores_1 == stores_2 == [lock, lock]
    assert p1["frames"] != p2["frames"]
    assert p1["start"] != p2["start"]
    assert p1["transcript_excerpt"] != p2["transcript_excerpt"]
    assert "opening bar" in p1["transcript_excerpt"]
    assert "later verse" in p2["transcript_excerpt"]
    assert "hook" not in p1 and "hook" not in p2
    assert "DO NOT COPY THIS HOOK" not in p1["transcript_excerpt"]
    assert [p["t"] for p in p1["signal_peaks"]] == [3.0]
    assert [p["t"] for p in p2["signal_peaks"]] == [35.0]


def test_ingest_captions_clean_advances_and_stores(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[CaptionItem(surface="a/instagram", caption="no warning. just impact.", hashtags=["#mohflow"])],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    assert led.clips["clip_1"].state is ClipState.captioned
    assert led.clips["clip_1"].held is False
    mc = led.clips["clip_1"].meta_captions["a/instagram"]
    assert mc["caption"] == "no warning. just impact."  # stored sentence, not join(tags)
    assert len(mc["hashtags"]) <= 4 and all(t.startswith("#") for t in mc["hashtags"])  # vetted, capped


def test_ingest_captions_records_raw_model_hashtags(tmp_path):
    # finding #3 (surface the RAW output): the model's own tag picks are kept beside the vetted line so
    # Studio can show picked-vs-vetted — even a non-vetted word the vet filter drops must be visible.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(
                    surface="a/instagram", caption="no warning. just impact.", hashtags=["#mohflow", "#somerandomword"]
                )
            ],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    mc = led.clips["clip_1"].meta_captions["a/instagram"]
    assert mc["hashtags_raw"] == ["#mohflow", "#somerandomword"]  # raw picks preserved verbatim
    assert "#somerandomword" not in mc["hashtags"]  # but the vetted line still drops it


def test_is_tags_only_caption():
    assert is_tags_only_caption("") is True
    assert is_tags_only_caption("   ") is True
    assert is_tags_only_caption("#hiphop #rap") is True
    assert is_tags_only_caption("#hiphop, #rap!") is True
    assert is_tags_only_caption("they slept. not anymore.") is False
    assert is_tags_only_caption("they slept. #hiphop") is False


def test_ingest_captions_missing_surface_falls_back_to_seed_not_held(tmp_path):
    # Seed-tag manufacture is gone: a missing requested surface HOLDs caption_missing_language.
    # Brand-risk on a present item still wins (see test_ingest_captions_brandrisk_wins_over_missing).
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("a", Platform.tiktok)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="a/instagram", caption="only IG was answered")]
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.held is True and c.state is ClipState.held
    assert "caption_missing_language" in (c.held_reason or "")
    assert c.meta_captions["a/instagram"]["caption"] == "only IG was answered"
    assert "a/tiktok" not in c.meta_captions  # no manufactured seed line


def test_ingest_captions_empty_items_falls_back_all_surfaces(tmp_path):
    # items:[] is missing language — HOLD, do not synthesize a tag-line caption.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(CaptionSet(request_id=rid, items=[]).model_dump_json())
    led = ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.held is True and c.state is ClipState.held
    assert "caption_missing_language" in (c.held_reason or "")
    assert "a/instagram" not in c.meta_captions


def test_ingest_captions_tags_only_holds(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[CaptionItem(surface="a/instagram", caption="#hiphop #rap", hashtags=["#hiphop", "#rap"])],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.held is True and c.state is ClipState.held
    assert "caption_tags_only" in (c.held_reason or "")
    mc = c.meta_captions["a/instagram"]
    assert mc["caption"] == "#hiphop #rap"  # model text, not join(vetted)
    assert mc["caption"] != " ".join(mc["hashtags"])  # cold vet is [] — not stored as language


def test_ingest_captions_offbrand_holds(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="a/instagram", caption="pls stream 🥺 sorry")]
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.held is True and "bravado" in (c.held_reason or "")
    assert c.state is ClipState.held


def test_ingest_captions_brandrisk_wins_over_missing(tmp_path):
    # When a caption is off-brand AND another surface is missing, the brand-risk reason wins.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("a", Platform.tiktok)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="a/instagram", caption="pls stream 🥺")]
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.held is True
    assert "bravado" in (c.held_reason or "") and "missing caption" not in (c.held_reason or "")


def test_ingest_captions_multi_surface_clean_advances(tmp_path):
    # All requested surfaces answered, none off-brand -> captioned (completeness satisfied).
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("a", Platform.tiktok)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(surface="a/instagram", caption="no warning. just impact."),
                CaptionItem(surface="a/tiktok", caption="they slept. not anymore."),
            ],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.state is ClipState.captioned and c.held is False
    assert set(c.meta_captions) == {"a/instagram", "a/tiktok"}


def test_ingest_captions_vets_hashtags_max4_and_drops_random(tmp_path):
    # The operator rule: <=4 hashtags, HARD, and only source-lock members (never random AI words).
    # Non-empty 6-tag lock: ship_from_lock caps at 4; invented / off-lock die.
    from fanops.hashtags import ship_from_lock

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    lock = ["#hiphop", "#rap", "#rapper", "#bars", "#newmusic", "#mohflow"]
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "src_1": {"pile": lock, "lock": lock, "researched_at": "2026-08-17T00:00:00Z"},
            }
        )
    )
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    rid = latest_request_id(cfg, "captions", "clip_1")
    sentence = "they slept. not anymore."
    picks = [*lock, "#inventedslogan"]
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="a/instagram", caption=sentence, hashtags=picks)]
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    mc = led.clips["clip_1"].meta_captions["a/instagram"]
    assert mc["caption"] == sentence
    assert mc["hashtags"] == ship_from_lock(picks, lock)
    assert len(mc["hashtags"]) == 4
    assert "#inventedslogan" not in mc["hashtags"]


def test_ingest_captions_noop_without_response(tmp_path):
    # No response on disk -> ledger untouched, not held (stale/pending guard).
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    led = ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.state is ClipState.captions_requested and c.held is False


def _seed_clip_awaiting_captions(tmp_path, src_lang="en"):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="s1",
            source_path="/s.mp4",
            state=SourceState.moments_decided,
            language=src_lang,
            transcript=[{"start": 0, "end": 1, "text": "x"}],
        )
    )
    led.add_moment(
        Moment(id="m1", parent_id="s1", content_token="0-4", start=0, end=4, reason="r", state=MomentState.clipped)
    )
    led.add_clip(Clip(id="c1", parent_id="m1", path="/c.mp4", state=ClipState.rendered))
    _ensure_completed_lock(cfg, "s1")
    led = request_captions(led, cfg, "c1", [("a", Platform.instagram)])
    return cfg, led


def test_caption_in_wrong_language_is_held(tmp_path):
    cfg, led = _seed_clip_awaiting_captions(tmp_path, src_lang="en")
    rid = latest_request_id(cfg, "captions", "c1")
    response_path(cfg, "captions", "c1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="a/instagram", caption="bonjour le monde", language="fr")]
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "c1")
    assert led.clips["c1"].state is ClipState.held
    assert "language" in (led.clips["c1"].held_reason or "").lower()


def test_caption_with_unknown_surface_key_is_held_with_specific_reason(tmp_path):
    cfg, led = _seed_clip_awaiting_captions(tmp_path, src_lang="en")
    rid = latest_request_id(cfg, "captions", "c1")
    # typo: '@accounts/instagram' instead of the requested '@a/instagram'
    response_path(cfg, "captions", "c1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="@accounts/instagram", caption="hi", language="en")]
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "c1")
    assert led.clips["c1"].state is ClipState.held
    reason = led.clips["c1"].held_reason or ""
    assert "@accounts/instagram" in reason  # names the BAD surface, not a generic "missing"


# --- C2 hardening (Phase C adversarial finding): the language match must normalize IETF tags ---
# A skeptic proved the naive exact-string `!=` HELD legitimate same-language captions whose tag
# carried a region subtag or different casing (en-US / EN / "en " vs en). That is a harmful
# false-positive: it blocks correct work and, for an autonomous run, silently wedges the clip.


@pytest.mark.parametrize("item_lang", ["en-US", "EN", "en-GB", "en ", " en", "En"])
def test_caption_same_base_language_with_region_or_case_is_not_held(tmp_path, item_lang):
    # en-US / EN / en-GB / "en " are all ENGLISH — they must NOT be held against an `en` source.
    cfg, led = _seed_clip_awaiting_captions(tmp_path, src_lang="en")
    rid = latest_request_id(cfg, "captions", "c1")
    response_path(cfg, "captions", "c1").write_text(
        CaptionSet(
            request_id=rid,
            items=[CaptionItem(surface="a/instagram", caption="no warning. just impact.", language=item_lang)],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "c1")
    assert led.clips["c1"].state is ClipState.captioned  # not a false-positive hold
    assert led.clips["c1"].held is False


def test_caption_genuine_mismatch_still_held_after_normalization(tmp_path):
    # Normalization must NOT weaken the real control: fr vs en still holds (regression guard).
    cfg, led = _seed_clip_awaiting_captions(tmp_path, src_lang="en")
    rid = latest_request_id(cfg, "captions", "c1")
    response_path(cfg, "captions", "c1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="a/instagram", caption="bonjour le monde", language="fr-FR")]
        ).model_dump_json()
    )  # region tag on a TRUE mismatch
    led = ingest_captions(led, cfg, "c1")
    assert led.clips["c1"].state is ClipState.held
    assert "language" in (led.clips["c1"].held_reason or "").lower()


# --- T2 (audit b): the off-brand HOLD lists are operator-tunable via 00_control/tuning.json ---
# Contract: when an override KEY is present it REPLACES the in-code default for that list (the
# clearest, most predictable contract — the operator sees exactly the set they wrote). Absent
# file or absent key -> the in-code DEFAULT list is used, so existing behavior is unchanged.


def _write_tuning(cfg, obj):
    cfg.control.mkdir(parents=True, exist_ok=True)
    cfg.tuning_path.write_text(json.dumps(obj))


def test_offbrand_lists_overridable_from_tuning_json(tmp_path):
    cfg = Config(root=tmp_path)
    # Custom EN list contains a benign word ("bananas") and does NOT contain the default "sorry".
    _write_tuning(cfg, {"offbrand_en": [r"\bbananas\b"]})
    # the override fires on its own pattern...
    assert brand_risk_flag("bananas for breakfast", cfg) is not None
    # ...and the DEFAULT-only pattern no longer fires (proves REPLACE, not merge).
    assert brand_risk_flag("sorry pls stream", cfg) is None


def test_defaults_unchanged_without_tuning_json(tmp_path):
    # No tuning.json on disk -> brand_risk_flag(cfg) behaves exactly like the no-cfg default path.
    cfg = Config(root=tmp_path)
    assert not cfg.tuning_path.exists()
    assert brand_risk_flag("sorry pls stream 🥺", cfg) is not None  # default EN still catches
    assert brand_risk_flag("لينك في البايو", cfg) is not None  # default AR still catches
    assert brand_risk_flag("no warning. just impact. 🔥", cfg) is None  # clean stays clean
    # and the legacy no-cfg call is untouched (existing callers/tests keep working).
    assert brand_risk_flag("sorry pls stream 🥺") is not None
    assert brand_risk_flag("no warning. just impact. 🔥") is None


# --- variation v2 (Task 4): request_captions injects the GATED learned-hook hint per surface ---
# This is where the A/B loop CLOSES: a hook that earned a trustworthy win (>= MIN_POSTS analyzed
# posts AND beating the runner-up by >= MIN_GAP) is fed back into the next caption request payload
# (as `learned_hooks`, which caption_prompt renders — variation v2 Task 3). Gated OFF by default,
# fail-open: any error building the hint -> no hint, and the clip STILL advances (request written).


def _seed_variant_posts_for_at_a(led):
    # 3 "WIN" posts at lift 90 + 3 "LOSE" posts at lift 10 on @a/instagram -> best_hooks -> ["WIN"]
    src = "src_1"
    if not led.sources.get(src):
        led.add_source(Source(id=src, source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_win", parent_id=src, content_token="0-7", start=0, end=7, reason="r", hook="WIN"))
    led.add_clip(Clip(id="clip_win", parent_id="mom_win", path="/c_win.mp4"))
    for i in range(3):
        led.add_post(
            Post(
                id=f"p{i}",
                parent_id="clip_win",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.analyzed,
                metrics={"lift_score": 90.0},
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )
    led.add_moment(Moment(id="mom_lose", parent_id=src, content_token="0-7", start=0, end=7, reason="r", hook="LOSE"))
    led.add_clip(Clip(id="clip_lose", parent_id="mom_lose", path="/c_lose.mp4"))
    for i in range(3, 6):
        led.add_post(
            Post(
                id=f"p{i}",
                parent_id="clip_lose",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.analyzed,
                metrics={"lift_score": 10.0},
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )


def test_request_captions_injects_learned_hint_when_gate_met(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_VARIANT_LEARNING", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    _seed_variant_posts_for_at_a(led)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    # the learned hint reached the agent request ON DISK -> the loop is closed.
    assert "WIN" in payload["learned_hooks"]
    assert led.clips["clip_1"].state is ClipState.captions_requested


def test_request_captions_no_hint_when_learning_off(monkeypatch, tmp_path):
    monkeypatch.delenv("FANOPS_VARIANT_LEARNING", raising=False)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    _seed_variant_posts_for_at_a(led)  # same past-gate ledger
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    # OFF -> today's behavior: no learned_hooks key at all (byte-identical to pre-v2).
    assert "learned_hooks" not in payload


def test_request_captions_below_gate_emits_no_hint(monkeypatch, tmp_path):
    # Learning ON but the surface has too few analyzed posts -> gate not met -> no hint (loop stays
    # open for this surface until data accrues). The noise guard, exercised through request_captions.
    monkeypatch.setenv("FANOPS_VARIANT_LEARNING", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led.add_moment(Moment(id="mom_p0", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", hook="WIN"))
    led.add_clip(Clip(id="clip_p0", parent_id="mom_p0", path="/c_p0.mp4"))
    led.add_post(
        Post(
            id="p0",
            parent_id="clip_p0",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.analyzed,
            metrics={"lift_score": 90.0},
            public_url="https://www.instagram.com/p/p0/",
        )
    )  # only 1
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "learned_hooks" not in payload


def test_request_captions_dedups_hint_across_surfaces(monkeypatch, tmp_path):
    # Two surfaces whose winning hook is the same must yield a single, de-duplicated learned hint.
    monkeypatch.setenv("FANOPS_VARIANT_LEARNING", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    _seed_variant_posts_for_at_a(led)  # @a/instagram -> WIN
    # same WIN winner on @a/tiktok
    src = "src_1"
    led.add_moment(Moment(id="mom_twin", parent_id=src, content_token="0-7", start=0, end=7, reason="r", hook="WIN"))
    led.add_clip(Clip(id="clip_twin", parent_id="mom_twin", path="/c_twin.mp4"))
    for i in range(3):
        led.add_post(
            Post(
                id=f"t{i}",
                parent_id="clip_twin",
                account="a",
                account_id="1",
                platform=Platform.tiktok,
                caption="x",
                state=PostState.analyzed,
                metrics={"lift_score": 90.0},
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )
    led.add_moment(Moment(id="mom_tlose", parent_id=src, content_token="0-7", start=0, end=7, reason="r", hook="LOSE"))
    led.add_clip(Clip(id="clip_tlose", parent_id="mom_tlose", path="/c_tlose.mp4"))
    for i in range(3, 6):
        led.add_post(
            Post(
                id=f"t{i}",
                parent_id="clip_tlose",
                account="a",
                account_id="1",
                platform=Platform.tiktok,
                caption="x",
                state=PostState.analyzed,
                metrics={"lift_score": 10.0},
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("a", Platform.tiktok)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert payload["learned_hooks"] == ["WIN"]  # one entry, not ["WIN", "WIN"]


# --- transfer: request_captions injects the cross-surface prior for a COLD recipient ----------


def _transfer_accounts(cfg, handles_personas, platform=Platform.instagram):
    a = Accounts(cfg)
    a.accounts = [
        Account(
            handle=h, account_id=h.strip("@") or h, platforms=[platform], status=AccountStatus.active, persona=persona
        )
        for (h, persona) in handles_personas
    ]
    return a


def _win_surface_for(led, account, platform, hook, *, n=3):
    src = "src_1"
    if not led.sources.get(src):
        led.add_source(Source(id=src, source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(id=f"m_{account}_{hook}", parent_id=src, content_token="0-7", start=0, end=7, reason="r", hook=hook)
    )
    led.add_clip(Clip(id=f"c_{account}_{hook}", parent_id=f"m_{account}_{hook}", path=f"/c_{account}_{hook}.mp4"))
    for i in range(n):
        led.add_post(
            Post(
                id=f"{account}_{platform.value}_{i}",
                parent_id=f"c_{account}_{hook}",
                account=account,
                account_id="x",
                platform=platform,
                caption="x",
                state=PostState.analyzed,
                metrics={"lift_score": 90.0},
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )
    led.add_moment(
        Moment(id=f"m_{account}_LOSE", parent_id=src, content_token="0-7", start=0, end=7, reason="r", hook="LOSE")
    )
    led.add_clip(Clip(id=f"c_{account}_LOSE", parent_id=f"m_{account}_LOSE", path=f"/c_{account}_LOSE.mp4"))
    for i in range(n):
        led.add_post(
            Post(
                id=f"{account}_{platform.value}_l{i}",
                parent_id=f"c_{account}_LOSE",
                account=account,
                account_id="x",
                platform=platform,
                caption="x",
                state=PostState.analyzed,
                metrics={"lift_score": 10.0},
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )


def test_request_captions_injects_transferred_prior_for_cold_surface(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    accts = _transfer_accounts(cfg, [("a", "hype"), ("b", "hype"), ("c", "hype")])
    _win_surface_for(led, "a", Platform.instagram, "STYLE")
    _win_surface_for(led, "b", Platform.instagram, "STYLE")  # 2 donors -> STYLE qualifies
    from fanops.track import _stamp_metrics_confirmed

    _stamp_metrics_confirmed(cfg)  # transfer is VALIDATION-FROZEN — open the gate
    # request captions for the COLD recipient @c.
    led = request_captions(led, cfg, "clip_1", [("c", Platform.instagram)], accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert payload["learned_hooks_transferred"] == ["STYLE"]
    assert "learned_hooks" not in payload  # @c has no OWN winner


def test_request_captions_no_transfer_when_flag_off(monkeypatch, tmp_path):
    monkeypatch.delenv("FANOPS_VARIANT_TRANSFER", raising=False)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    accts = _transfer_accounts(cfg, [("a", "hype"), ("b", "hype"), ("c", "hype")])
    _win_surface_for(led, "a", Platform.instagram, "STYLE")
    _win_surface_for(led, "b", Platform.instagram, "STYLE")
    led = request_captions(led, cfg, "clip_1", [("c", Platform.instagram)], accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "learned_hooks_transferred" not in payload  # OFF -> byte-identical to today


def test_request_captions_no_accounts_means_no_transfer(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    _seed_variant_posts_for_at_a(led)
    # no accounts arg -> backward-compatible default None -> transfer inert (no key).
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "learned_hooks_transferred" not in payload


def test_request_captions_own_winner_takes_precedence_over_transfer(monkeypatch, tmp_path):
    # The recipient has its OWN winner -> it gets learned_hooks (v2) and NO transferred prior
    # (own-wins rule, the anti-homogenization guarantee proven through the request payload).
    monkeypatch.setenv("FANOPS_VARIANT_LEARNING", "1")
    monkeypatch.setenv("FANOPS_VARIANT_TRANSFER", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    accts = _transfer_accounts(cfg, [("a", "hype"), ("b", "hype"), ("c", "hype")])
    _win_surface_for(led, "a", Platform.instagram, "STYLE")
    _win_surface_for(led, "b", Platform.instagram, "STYLE")
    _win_surface_for(led, "c", Platform.instagram, "OWN")  # @c has its OWN winner
    from fanops.track import _stamp_metrics_confirmed

    _stamp_metrics_confirmed(cfg)  # open the validation gate so transfer COULD fire —
    led = request_captions(
        led, cfg, "clip_1", [("c", Platform.instagram)], accounts=accts
    )  # the OWN-WINS rule is what suppresses it
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert payload["learned_hooks"] == ["OWN"]  # own signal present
    assert "learned_hooks_transferred" not in payload  # borrowed signal suppressed (own-wins, not the freeze)


def test_ingest_captions_ignores_legacy_caption_hook(tmp_path):
    # ROOT FIX: the caption gate no longer authors a hook (the frame-seeing moment gate does). Even if a
    # (legacy) response still carries a hook, ingest_captions IGNORES it and stores None.
    from fanops.config import Config
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Moment, MomentState, Source

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(id="m1", parent_id="s1", content_token="0-5", start=0, end=5, reason="r", state=MomentState.decided)
    )
    led.add_clip(Clip(id="c1", parent_id="m1", path="/c.mp4", state=ClipState.captions_requested))
    from fanops import caption as capmod

    _ensure_completed_lock(cfg, "s1")
    led = capmod.request_captions(led, cfg, "c1", [("a", Platform.instagram)])
    # write a response carrying a hook (raw dict — CaptionItem.hook is optional)
    rid = json.loads(request_path(cfg, "captions", "c1").read_text())["request_id"]
    resp = {
        "request_id": rid,
        "items": [
            {
                "surface": "a/instagram",
                "caption": "they slept on me, watch",
                "hashtags": ["#x"],
                "language": "en",
                "hook": "THEY SLEPT ON ME",
            }
        ],
    }
    response_path(cfg, "captions", "c1").write_text(json.dumps(resp))
    led = capmod.ingest_captions(led, cfg, "c1")
    assert led.clips["c1"].meta_captions["a/instagram"]["hook"] is None  # caption hook ignored (moment gate owns hooks)


# ---- variation v3 (UCB bandit): the flag selects ucb_rank over best_hooks for the OWN-surface bias.
# A surface engineered so UCB's pick DIFFERS from greedy's: 8x LEAD@60 + 1x NEW@59. Greedy's gap
# (1.0) < MIN_GAP 10 -> best_hooks returns [] (no hint). UCB explores the under-sampled NEW (its
# optimism bonus beats LEAD's thin mean lead) -> picks NEW. So UCB-on yields "NEW", UCB-off yields none.
def _seed_thinlead_for_at_a(led):
    src = "src_1"
    if not led.sources.get(src):
        led.add_source(Source(id=src, source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_lead", parent_id=src, content_token="0-7", start=0, end=7, reason="r", hook="LEAD"))
    led.add_clip(Clip(id="clip_lead", parent_id="mom_lead", path="/c_lead.mp4"))
    for i in range(1, 9):
        led.add_post(
            Post(
                id=f"L{i}",
                parent_id="clip_lead",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.analyzed,
                metrics={"lift_score": 60.0},
                public_url="https://www.instagram.com/p/clip_1/",
            )
        )
    led.add_moment(Moment(id="mom_new", parent_id=src, content_token="0-7", start=0, end=7, reason="r", hook="NEW"))
    led.add_clip(Clip(id="clip_new", parent_id="mom_new", path="/c_new.mp4"))
    led.add_post(
        Post(
            id="N1",
            parent_id="clip_new",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.analyzed,
            metrics={"lift_score": 59.0},
            public_url="https://www.instagram.com/p/N1/",
        )
    )


def test_request_captions_ucb_picks_challenger_when_flag_on(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_VARIANT_LEARNING", "1")
    monkeypatch.setenv("FANOPS_VARIANT_UCB", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    _seed_thinlead_for_at_a(led)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "NEW" in payload.get("learned_hooks", [])  # UCB exploration pick reached the request
    assert "LEAD" not in payload.get("learned_hooks", [])  # greedy's would-be leader did NOT


def test_request_captions_greedy_when_ucb_off(monkeypatch, tmp_path):
    monkeypatch.setenv("FANOPS_VARIANT_LEARNING", "1")
    monkeypatch.delenv("FANOPS_VARIANT_UCB", raising=False)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    _seed_thinlead_for_at_a(led)  # same ledger
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    # greedy: gap 1.0 < MIN_GAP 10 -> best_hooks [] -> no hint at all (UCB-off = v2 behavior)
    assert "learned_hooks" not in payload


def test_request_captions_no_hint_when_learning_off_even_with_ucb(monkeypatch, tmp_path):
    monkeypatch.delenv("FANOPS_VARIANT_LEARNING", raising=False)  # master gate OFF
    monkeypatch.setenv("FANOPS_VARIANT_UCB", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    _seed_thinlead_for_at_a(led)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "learned_hooks" not in payload  # learning off -> neither scorer runs


# --- persona injection: the UI-set per-account fan voice must reach the caption request ----------
# Persona exists on Account and is shown in the Studio, but was never injected into the caption
# prompt (display-only). request_captions now carries each surface's persona into the payload so the
# model writes in that fan voice. Absent persona stays byte-identical to the pre-persona payload.


def test_request_captions_injects_persona_per_surface(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    accts = _transfer_accounts(cfg, [("a", "hype superfan")])
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)], accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    sfc = payload["surfaces"][0]
    assert sfc["surface"] == "a/instagram"
    assert sfc["persona"] == "hype superfan"


def test_request_captions_no_persona_key_when_absent(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    accts = _transfer_accounts(cfg, [("a", None)])  # account with no persona
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)], accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "persona" not in payload["surfaces"][0]  # None persona -> no key


def test_request_captions_no_persona_key_without_accounts(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])  # no accounts arg
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "persona" not in payload["surfaces"][0]  # backward-compatible default


# --- M2: em-dash / overlong-hook sanitation at caption ingest ------------------------------------
# REMOVED with the root fix: the caption gate no longer authors a hook, so the caption-hook em-dash
# sanitize AND the 7-word truncation (the mid-sentence chop bug) no longer exist. Hook sanitization now
# lives on the frame-seeing moment gate (tests/test_hook_authorship.py::test_ingest_sanitizes_persona_hooks).


# --- persona differentiation: per-account tag_lean threaded request -> ingest ---
# (Account/Accounts already imported above for the transfer tests)


def _accts(cfg, rows):
    a = Accounts(cfg)
    a.accounts = [Account(**r) for r in rows]
    return a


def test_ingest_captions_no_accounts_is_byte_identical(tmp_path):
    # no accounts -> no lean/corpus; content is a CLIP-level signal so it still applies (the clip's own
    # transcript drives its tags regardless of accounts). The expected line carries that same content.
    from fanops.hashtags import ship_from_lock

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])  # no accounts -> no lean
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "tag_lean" not in payload["surfaces"][0]  # absent key, byte-identical request
    rid = latest_request_id(cfg, "captions", "clip_1")
    tags = ["#hiphop", "#bars", "#viral", "#rap"]
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="a/instagram", caption="c", hashtags=tags)]
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    mc = led.clips["clip_1"].meta_captions["a/instagram"]["hashtags"]
    assert mc == ship_from_lock(tags, [])  # empty completed lock → no tags


# ---- MOL-168 / AGENT-6: caption platform is REQUEST-record-authoritative; no tail-parse or instagram-coerce ----
def test_caption_platform_from_request_only():
    from fanops.caption_ingest import _platform_for_surface

    # the surface KEY tail says instagram, but the request recorded tiktok -> the request wins (vet truth)
    assert _platform_for_surface("a/instagram", {"a/instagram": "tiktok"}) == Platform.tiktok
    # a mangled model surface string is IRRELEVANT when the request carries the platform
    assert _platform_for_surface("a/nonsense", {"a/nonsense": "tiktok"}) == Platform.tiktok


def test_caption_missing_platform_errors():
    from fanops.caption_ingest import _platform_for_surface

    with pytest.raises(ValueError, match="missing platform"):
        _platform_for_surface("a/tiktok", {})
    with pytest.raises(ValueError, match="invalid platform"):
        _platform_for_surface("a/tiktok", {"a/tiktok": "garbage"})


def test_caption_missing_platform_errors_end_to_end(tmp_path):
    # ingest must surface the malformed request visibly (pipeline quarantines -> clip error)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    req = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    del req["surfaces"][0]["platform"]  # corrupt: hand-edited / legacy request
    request_path(cfg, "captions", "clip_1").write_text(json.dumps(req))
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(request_id=rid, items=[CaptionItem(surface="a/instagram", caption="#hiphop")]).model_dump_json()
    )
    with pytest.raises(ValueError, match="missing platform"):
        ingest_captions(led, cfg, "clip_1")


def test_platform_derived_from_request_not_model_string(tmp_path):
    # Ingest no longer vets; request platform is still required. A diverged key/platform
    # must not raise, and ingest must not coerce the surface tail over the request record.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    req = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    req["surfaces"][0]["platform"] = "tiktok"
    request_path(cfg, "captions", "clip_1").write_text(json.dumps(req))
    rid = latest_request_id(cfg, "captions", "clip_1")
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="a/instagram", caption="a sentence", hashtags=["#hiphop"])]
        ).model_dump_json()
    )
    ingest_captions(led, cfg, "clip_1")
    assert led.clips["clip_1"].meta_captions["a/instagram"]["hashtags"] == []
    assert led.clips["clip_1"].state is ClipState.captioned


# --- U3: compose the stored sentence (hashes stripped) + tag_line's three, at send/display only ---------


def test_compose_posted_caption_joins_sentence_and_lock_tags():
    assert compose_posted_caption("hello there", ["#keep", "#also"]) == "hello there\n#keep #also"


def test_compose_posted_caption_strips_hashes_from_sentence():
    assert compose_posted_caption("hello #keep #also", ["#keep", "#also"]) == "hello\n#keep #also"
    assert compose_posted_caption("hello #orphan", ["#keep"]) == "hello\n#keep"


def test_compose_posted_caption_without_tags_strips_every_stored_hash():
    """No fallback: a stored hash never ships, tags or no tags (the post is held until three qualify)."""
    assert compose_posted_caption("hello there", []) == "hello there"
    assert compose_posted_caption("hello #keep", []) == "hello"
    assert compose_posted_caption("#beatmaking #songwriting #music #musicblog", []) == ""
    assert compose_posted_caption("hello there", None) == "hello there"


def test_posted_text_never_ships_the_stored_or_lock_tags(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    p = source_tag_locks_path(cfg)
    p.write_text(
        json.dumps(
            {
                "src_1": {
                    "pile": ["#keep", "#also"],
                    "lock": ["#keep", "#also"],
                    "researched_at": "2026-08-17T00:00:00Z",
                },
            }
        )
    )
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="hello there",
            hashtags=["#keep", "#invented", "#offlock"],
        )
    )
    assert posted_text_for(cfg, led, led.posts["p1"]) == "hello there"  # no tag line yet: held, bare sentence
    qualify(cfg, led, led.posts["p1"])
    assert posted_text_for(cfg, led, led.posts["p1"]) == "hello there\n" + line()
    assert led.posts["p1"].caption == "hello there"  # stored sentence unchanged
    assert led.posts["p1"].hashtags == ["#keep", "#invented", "#offlock"]


def test_compose_posted_caption_idempotent():
    once = compose_posted_caption("hello there", ["#keep", "#also"])
    assert once == "hello there\n#keep #also"
    assert compose_posted_caption(once, ["#keep", "#also"]) == once
    assert compose_posted_caption(once + " #extra", ["#keep"]) == "hello there\n#keep"


def _locks(cfg, rows: dict) -> None:
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rows))


def _locked_row(tags: list[str]) -> dict:
    return {"pile": tags, "lock": tags, "researched_at": "2026-08-17T00:00:00Z"}


def _play_line(tags) -> str:
    """Unmeasured lock row: like_rank_key is the zero key, so the line is tag order."""
    from fanops.hashtags import like_rank_key

    return " ".join(sorted(tags, key=lambda t: like_rank_key(t, None)))


def test_posted_text_stale_tag_line_uses_clip_meta(tmp_path):
    """A minted post can still hold a generic tag line after ingest wrote clip-fit tags."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    tags = ["#fiveminuteslater", "#kelseyharris", "#timestampsdontlie", "#evidenceovernarrative"]
    _locks(cfg, {"src_megan": _locked_row([*tags, "#90shiphop"])})
    sentence = "Inside that five-minute SUV panic, Kelsey Harris had no time to build a lie."
    led.add_source(Source(id="src_megan", source_path="/megan.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_megan",
            parent_id="src_megan",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt="gunshots",
        )
    )
    led.add_clip(
        Clip(
            id="clip_megan",
            parent_id="mom_megan",
            path="/megan.mp4",
            state=ClipState.queued,
            meta_captions={"a/instagram": {"caption": sentence, "hashtags": tags}},
        )
    )
    stale = ["#realhiphop", "#undergroundhiphop", "#freestyle", "#bars"]
    led.add_post(
        Post(
            id="p_megan",
            parent_id="clip_megan",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=" ".join(stale),
            hashtags=stale,
        )
    )
    # One lock tag on the stale line must not beat the clip sentence.
    overlap = ["#pressconference", "#boldstatement", "#90shiphop", "#realrap"]
    led.add_post(
        Post(
            id="p_overlap",
            parent_id="clip_megan",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=" ".join(overlap),
            hashtags=overlap,
        )
    )
    text = posted_text_for(cfg, led, led.posts["p_megan"])
    assert text == sentence  # the clip sentence; the line is tag_line's (none yet)
    assert "#realhiphop" not in text and "#freestyle" not in text
    overlap_text = posted_text_for(cfg, led, led.posts["p_overlap"])
    assert overlap_text == text
    assert "#90shiphop" not in overlap_text and "#pressconference" not in overlap_text
    qualify(cfg, led, led.posts["p_megan"])
    assert posted_text_for(cfg, led, led.posts["p_megan"]) == sentence + "\n" + line()


def test_posted_text_does_not_attach_another_videos_tags(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    megan = ["#fiveminuteslater", "#kelseyharris", "#timestampsdontlie", "#evidenceovernarrative"]
    jussie = ["#jussiesmollett", "#casedismissed", "#legalexplainer", "#smollettcase"]
    _locks(cfg, {"src_megan": _locked_row(megan), "src_jussie": _locked_row(jussie)})
    sent_m = "Inside that five-minute SUV panic, Kelsey Harris had no time to build a lie."
    sent_j = "If you are completely innocent, you demand a trial."
    led.add_source(Source(id="src_megan", source_path="/megan.mp4", language="en"))
    led.add_source(Source(id="src_jussie", source_path="/jussie.mp4", language="en"))
    led.add_moment(Moment(id="mom_megan", parent_id="src_megan", content_token="0-7", start=0, end=7, reason="r"))
    led.add_moment(Moment(id="mom_jussie", parent_id="src_jussie", content_token="0-7", start=0, end=7, reason="r"))
    led.add_clip(
        Clip(
            id="clip_megan",
            parent_id="mom_megan",
            path="/m.mp4",
            state=ClipState.queued,
            meta_captions={"a/instagram": {"caption": sent_m, "hashtags": megan}},
        )
    )
    led.add_clip(
        Clip(
            id="clip_jussie",
            parent_id="mom_jussie",
            path="/j.mp4",
            state=ClipState.queued,
            meta_captions={"a/instagram": {"caption": sent_j, "hashtags": jussie}},
        )
    )
    stale = ["#realhiphop", "#undergroundhiphop", "#freestyle", "#bars"]
    for pid, cid in (("p_megan", "clip_megan"), ("p_jussie", "clip_jussie")):
        led.add_post(
            Post(
                id=pid,
                parent_id=cid,
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption=" ".join(stale),
                hashtags=list(stale),
            )
        )
    qualify(cfg, led, led.posts["p_megan"], megan[:3])
    qualify(cfg, led, led.posts["p_jussie"], jussie[:3])
    text_m = posted_text_for(cfg, led, led.posts["p_megan"])
    text_j = posted_text_for(cfg, led, led.posts["p_jussie"])
    assert text_m == sent_m + "\n" + line(megan[:3])
    assert text_j == sent_j + "\n" + line(jussie[:3])
    assert "#kelseyharris" not in text_j and "#jussiesmollett" not in text_m
    assert "#realhiphop" not in text_m and "#freestyle" not in text_j


def test_posted_text_aspect_clip_reads_same_moment_seed(tmp_path):
    """post.parent_id is the aspect render; the clip-fit line lives on the seed sibling."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    tags = ["#fiveminuteslater", "#kelseyharris", "#timestampsdontlie", "#evidenceovernarrative"]
    _locks(cfg, {"src_megan": _locked_row(tags)})
    sentence = "Inside that five-minute SUV panic, Kelsey Harris had no time to build a lie."
    led.add_source(Source(id="src_megan", source_path="/megan.mp4", language="en"))
    led.add_moment(Moment(id="mom_megan", parent_id="src_megan", content_token="0-7", start=0, end=7, reason="r"))
    led.add_clip(
        Clip(
            id="clip_seed",
            parent_id="mom_megan",
            path="/seed.mp4",
            state=ClipState.queued,
            meta_captions={"@a/instagram": {"caption": sentence, "hashtags": tags}},
        )
    )
    led.add_clip(Clip(id="clip_aspect", parent_id="mom_megan", path="/aspect.mp4", state=ClipState.queued))
    stale = ["#realhiphop", "#freestyle", "#bars", "#undergroundhiphop"]
    led.add_post(
        Post(
            id="p_aspect",
            parent_id="clip_aspect",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=" ".join(stale),
            hashtags=stale,
        )
    )
    qualify(cfg, led, led.posts["p_aspect"])
    text = posted_text_for(cfg, led, led.posts["p_aspect"])
    assert text == sentence + "\n" + line()
    assert "#realhiphop" not in text


def test_posted_text_empty_intersection_drops_stored_tag_line(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _locks(cfg, {"src_1": _locked_row(["#kelseyharris", "#fiveminuteslater"])})
    stale = ["#realhiphop", "#undergroundhiphop", "#freestyle", "#bars"]
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r"))
    led.add_clip(
        Clip(
            id="clip_1",
            parent_id="mom_1",
            path="/c.mp4",
            state=ClipState.queued,
            meta_captions={"a/instagram": {"caption": " ".join(stale), "hashtags": stale}},
        )
    )
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=" ".join(stale),
            hashtags=stale,
        )
    )
    text = posted_text_for(cfg, led, led.posts["p1"])
    assert text == ""
    assert "#realhiphop" not in text and "#freestyle" not in text
    assert "#kelseyharris" not in text


def test_posted_text_empty_lock_never_ships_the_stored_tag_line(tmp_path):
    """An empty lock never ships the stored hashes (#1378). The clip's surface sentence replaces the
    tags-only stored line whatever the lock holds: neither the lock nor the entry's picks decide the
    sentence (finding A, Dec 21). With no tag active the post is held."""
    from fanops.caption_compose import send_decision

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led.clips["clip_1"].meta_captions = {
        "a/instagram": {"caption": "A real sentence from the clip.", "hashtags": ["#kelseyharris"]},
    }
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="#beatmaking #songwriting",
            hashtags=["#beatmaking", "#songwriting"],
        )
    )
    text = posted_text_for(cfg, led, led.posts["p1"])
    assert text == "A real sentence from the clip."  # nothing of the stored line survives
    assert send_decision(cfg, led, led.posts["p1"]).reason.startswith("tags_incomplete")


def test_posted_text_keeps_a_real_post_sentence_and_never_its_stale_tags(tmp_path):
    """A real post sentence stays. Neither its stored tags nor the clip's lock picks ship; tag_line's do."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    tags = ["#fiveminuteslater", "#kelseyharris", "#timestampsdontlie", "#evidenceovernarrative"]
    _locks(cfg, {"src_1": _locked_row(tags)})
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r"))
    led.add_clip(
        Clip(
            id="clip_1",
            parent_id="mom_1",
            path="/c.mp4",
            state=ClipState.queued,
            meta_captions={"a/instagram": {"caption": "Clip sentence not used.", "hashtags": tags}},
        )
    )
    sentence = "Focus on the pocket here."
    stale = ["#realhiphop", "#undergroundhiphop", "#freestyle", "#bars"]
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=sentence,
            hashtags=stale,
        )
    )
    qualify(cfg, led, led.posts["p1"])
    text = posted_text_for(cfg, led, led.posts["p1"])
    assert text == sentence + "\n" + line()
    assert "#realhiphop" not in text and "#freestyle" not in text and "#kelseyharris" not in text
    assert "Clip sentence not used." not in text


def test_posted_text_keeps_post_sentence_when_its_tags_hit_the_lock(tmp_path):
    """A regenerate wrote a sentence plus on-lock tags. Older clip meta must not replace it."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    lock = ["#mohflow", "#rapmusic", "#hiphop", "#newmusic", "#oldmeta"]
    _locks(cfg, {"src_1": _locked_row(lock)})
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r"))
    led.add_clip(
        Clip(
            id="clip_1",
            parent_id="mom_1",
            path="/c.mp4",
            state=ClipState.queued,
            meta_captions={"a/instagram": {"caption": "Older clip sentence.", "hashtags": ["#oldmeta"]}},
        )
    )
    sentence = "Focus on the pocket here."
    picks = ["#mohflow", "#rapmusic", "#hiphop", "#newmusic"]
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=sentence,
            hashtags=picks,
        )
    )
    text = posted_text_for(cfg, led, led.posts["p1"])
    assert text == sentence  # its picks stay stored; the line is tag_line's (none yet)
    assert "#mohflow" not in text and "#mohflowmusic" not in text
    assert "#oldmeta" not in text


# --- HV1-WALK B: caption gate stays closed until the source lock row is completed ----------------


def test_request_captions_no_sidecar_opens_empty_menu(tmp_path):
    """D2: missing lock must still open the captions gate (empty menu)."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt="they slept on me",
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    assert request_path(cfg, "captions", "clip_1").exists()
    assert led.clips["clip_1"].state is ClipState.captions_requested
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "hashtag_store" not in payload["surfaces"][0]


def test_refresh_never_reopens_a_captioned_clip_when_its_lock_completes(tmp_path):
    """D3 (Sep 15) re-asked a clip captioned before its lock existed, so its picks could come from the
    lock. Picks never ship since #1378, and the re-ask rewrote the sentence approved posts ship
    (finding A, Dec 21): a completed lock is no reason to ask again."""
    from fanops.accounts import Accounts
    from fanops.log import get_logger
    from fanops.pipeline import _stage_refresh_caption_requests
    from fanops.source_tags_sidecar import source_tag_locks_path

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active", "persona": "x"}
                ],
            }
        )
    )
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt="they slept on me",
            state=MomentState.decided,
        )
    )
    led.add_clip(
        Clip(
            id="clip_1",
            parent_id="mom_1",
            path="/c.mp4",
            state=ClipState.captioned,
            meta_captions={"a/instagram": {"caption": "x", "hashtags": []}},
        )
    )
    led.save()
    p = source_tag_locks_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "src_1": {"pile": ["#x"], "lock": ["#x"], "researched_at": "2026-08-18T00:00:00Z"},
            }
        )
    )
    led = _stage_refresh_caption_requests(led, cfg, Accounts.load(cfg), get_logger(cfg))
    assert led.clips["clip_1"].state is ClipState.captioned
    assert not request_path(cfg, "captions", "clip_1").exists()


def test_request_captions_empty_completed_lock_opens(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)  # researched_at + lock: []
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    assert request_path(cfg, "captions", "clip_1").exists()
    assert led.clips["clip_1"].state is ClipState.captions_requested
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "hashtag_store" not in payload["surfaces"][0]  # empty lock omits the menu key


def test_e2e_rendered_to_captioned_with_lock(tmp_path):
    """Completed source lock → caption gate → mock agent response → captioned + hashtags stored."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    lock = ["#wildclips", "#legendary", "#hiphopnews"]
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
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt="they slept on me",
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", state=ClipState.rendered))
    assert led.clips["clip_1"].state is ClipState.rendered
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)])
    assert led.clips["clip_1"].state is ClipState.captions_requested
    rid = latest_request_id(cfg, "captions", "clip_1")
    picks = ["#legendary", "#wildclips"]
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid,
            items=[
                CaptionItem(surface="a/instagram", caption="no warning.", hashtags=picks),
            ],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    assert led.clips["clip_1"].state is ClipState.captioned
    mc = led.clips["clip_1"].meta_captions["a/instagram"]
    assert mc["hashtags"] == picks
    assert mc["caption"] == "no warning."


def test_consecutive_clips_can_differ_via_agent(tmp_path):
    """Same lock, different agent picks → different shipped lines; no ingest rotation mechanism."""
    import inspect

    from fanops.caption import ingest_captions as ingest_fn

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    lock = ["#wildclips", "#legendary", "#boldstatement", "#hiphopnews", "#pressconference", "#realrap"]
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
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt="clip one",
        )
    )
    led.add_moment(
        Moment(
            id="mom_2",
            parent_id="src_1",
            content_token="7-14",
            start=7,
            end=14,
            reason="r",
            transcript_excerpt="clip two",
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c1.mp4", state=ClipState.rendered))
    led.add_clip(Clip(id="clip_2", parent_id="mom_2", path="/c2.mp4", state=ClipState.rendered))
    request_captions(led, cfg, "clip_1", [("cisumwolfhom", Platform.instagram)])
    rid1 = latest_request_id(cfg, "captions", "clip_1")
    picks_a = ["#wildclips", "#legendary", "#boldstatement", "#hiphopnews"]
    response_path(cfg, "captions", "clip_1").write_text(
        CaptionSet(
            request_id=rid1,
            items=[
                CaptionItem(surface="cisumwolfhom/instagram", caption="x", hashtags=picks_a),
            ],
        ).model_dump_json()
    )
    ingest_captions(led, cfg, "clip_1")
    request_captions(led, cfg, "clip_2", [("cisumwolfhom", Platform.instagram)])
    rid2 = latest_request_id(cfg, "captions", "clip_2")
    picks_b = ["#pressconference", "#legendary", "#hiphopnews", "#realrap"]
    response_path(cfg, "captions", "clip_2").write_text(
        CaptionSet(
            request_id=rid2,
            items=[
                CaptionItem(surface="cisumwolfhom/instagram", caption="y", hashtags=picks_b),
            ],
        ).model_dump_json()
    )
    ingest_captions(led, cfg, "clip_2")
    tags_a = led.clips["clip_1"].meta_captions["cisumwolfhom/instagram"]["hashtags"]
    tags_b = led.clips["clip_2"].meta_captions["cisumwolfhom/instagram"]["hashtags"]
    assert tags_a != tags_b
    assert tags_a == _play_line(picks_a).split()
    assert tags_b == _play_line(picks_b).split()
    src = inspect.getsource(ingest_fn)
    assert "pass_recent" not in src
    assert "rotate_tag_line" not in src
