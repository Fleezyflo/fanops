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


@pytest.mark.parametrize(
    ("begging", "link_in_bio", "clean"),
    [
        pytest.param(
            "sorry pls stream my song 🥺",
            "link in bio, official drop from the label",
            "no warning. just impact. 🔥",
            id="english",
        ),
        # FIX F33: Arabic begging/please-stream must be caught too.
        # "please listen"
        # "link in bio"
        # clean bravado
        pytest.param("اسمعوا الأغنية من فضلكم 🥺", "لينك في البايو", "ما في تحذير. بس تأثير.", id="arabic"),
    ],
)
def test_brand_risk_flags_offbrand_captions(begging, link_in_bio, clean):
    assert brand_risk_flag(begging) is not None
    assert brand_risk_flag(link_in_bio) is not None
    assert brand_risk_flag(clean) is None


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


def test_request_captions_two_moments_differ_by_window(tmp_path, mocker):
    # Each moment carries its own window stills, start, and excerpt.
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

    def _frames(_cfg, src, start, end, segments=None):
        return [f"{src.id}:{start:.1f}-{end:.1f}.jpg"]

    mocker.patch("fanops.moments._window_frames", side_effect=_frames)
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("a", Platform.tiktok)])
    request_captions(led, cfg, "clip_2", [("a", Platform.instagram), ("a", Platform.tiktok)])
    p1 = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    p2 = json.loads(request_path(cfg, "captions", "clip_2").read_text())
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
            items=[CaptionItem(surface="a/instagram", caption="no warning. just impact.")],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    assert led.clips["clip_1"].state is ClipState.captioned
    assert led.clips["clip_1"].held is False
    mc = led.clips["clip_1"].meta_captions["a/instagram"]
    assert mc["caption"] == "no warning. just impact."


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
            items=[CaptionItem(surface="a/instagram", caption="#hiphop #rap")],
        ).model_dump_json()
    )
    led = ingest_captions(led, cfg, "clip_1")
    c = led.clips["clip_1"]
    assert c.held is True and c.state is ClipState.held
    assert "caption_tags_only" in (c.held_reason or "")
    mc = c.meta_captions["a/instagram"]
    assert mc["caption"] == "#hiphop #rap"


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
    led = request_captions(led, cfg, "c1", [("a", Platform.instagram)])
    return cfg, led


@pytest.mark.parametrize(
    "language",
    [
        pytest.param("fr", id="in_wrong_language_is_held"),
        # Normalization must NOT weaken the real control: fr vs en still holds (regression guard).
        # region tag on a TRUE mismatch
        pytest.param("fr-FR", id="genuine_mismatch_still_held_after_normalization"),
    ],
)
def test_a_caption_in_another_language_is_held(tmp_path, language):
    cfg, led = _seed_clip_awaiting_captions(tmp_path, src_lang="en")
    rid = latest_request_id(cfg, "captions", "c1")
    response_path(cfg, "captions", "c1").write_text(
        CaptionSet(
            request_id=rid, items=[CaptionItem(surface="a/instagram", caption="bonjour le monde", language=language)]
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


# --- no result of an earlier hook reaches the question ---


def _seed_variant_posts_for_at_a(led):
    # 3 "WIN" posts at lift 90 + 3 "LOSE" posts at lift 10 on @a/instagram: one hook far ahead of the other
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


def test_the_caption_question_names_no_learned_hook(tmp_path):
    """With the switches of the old learning steps still in the settings, and one hook far ahead of the other."""
    switches = {"FANOPS_VARIANT_LEARNING": "1", "FANOPS_VARIANT_UCB": "1", "FANOPS_VARIANT_TRANSFER": "1"}
    cfg = Config(tmp_path, env=switches)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    _seed_variant_posts_for_at_a(led)
    accounts = _accounts_with(cfg, [("a", "hype"), ("b", "hype")])
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("b", Platform.instagram)], accounts=accounts)
    asked = request_path(cfg, "captions", "clip_1").read_text()
    assert "learned" not in asked and "WIN" not in asked


def _accounts_with(cfg, handles_personas, platform=Platform.instagram):
    a = Accounts(cfg)
    a.accounts = [
        Account(
            handle=h, account_id=h.strip("@") or h, platforms=[platform], status=AccountStatus.active, persona=persona
        )
        for (h, persona) in handles_personas
    ]
    return a


# --- persona injection: the UI-set per-account fan voice must reach the caption request ----------
# Persona exists on Account and is shown in the Studio, but was never injected into the caption
# prompt (display-only). request_captions now carries each surface's persona into the payload so the
# model writes in that fan voice. Absent persona stays byte-identical to the pre-persona payload.


def test_request_captions_injects_persona_per_surface(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    accts = _accounts_with(cfg, [("a", "hype superfan")])
    led = request_captions(led, cfg, "clip_1", [("a", Platform.instagram)], accounts=accts)
    payload = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    sfc = payload["surfaces"][0]
    assert sfc["surface"] == "a/instagram"
    assert sfc["persona"] == "hype superfan"


def test_request_captions_no_persona_key_when_absent(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    accts = _accounts_with(cfg, [("a", None)])  # account with no persona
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


def test_posted_text_never_ships_the_stored_tags(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="hello there",
            hashtags=["#keep", "#invented"],
        )
    )
    assert posted_text_for(cfg, led, led.posts["p1"]) == "hello there"  # no tag line yet: held, bare sentence
    qualify(cfg, led, led.posts["p1"])
    assert posted_text_for(cfg, led, led.posts["p1"]) == "hello there\n" + line()
    assert led.posts["p1"].caption == "hello there"  # stored sentence unchanged


def test_compose_posted_caption_idempotent():
    once = compose_posted_caption("hello there", ["#keep", "#also"])
    assert once == "hello there\n#keep #also"
    assert compose_posted_caption(once, ["#keep", "#also"]) == once
    assert compose_posted_caption(once + " #extra", ["#keep"]) == "hello there\n#keep"


def test_posted_text_does_not_attach_another_videos_tags(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    megan = ["#fiveminuteslater", "#kelseyharris", "#timestampsdontlie", "#evidenceovernarrative"]
    jussie = ["#jussiesmollett", "#casedismissed", "#legalexplainer", "#smollettcase"]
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
            meta_captions={"a/instagram": {"caption": sent_m}},
        )
    )
    led.add_clip(
        Clip(
            id="clip_jussie",
            parent_id="mom_jussie",
            path="/j.mp4",
            state=ClipState.queued,
            meta_captions={"a/instagram": {"caption": sent_j}},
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


def test_a_tags_only_post_without_a_sentence_anywhere_ships_nothing(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    stale = "#realhiphop #undergroundhiphop #freestyle #bars"
    led.clips["clip_1"].meta_captions = {"a/instagram": {"caption": stale}}
    led.add_post(
        Post(
            id="p1",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=stale,
        )
    )
    assert posted_text_for(cfg, led, led.posts["p1"]) == ""


def test_posted_text_keeps_a_real_post_sentence_and_never_its_stale_tags(tmp_path):
    """A real post sentence stays, whatever its clip says by now. Its stored tags never ship; tag_line's do."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language="en"))
    led.add_moment(Moment(id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r"))
    led.add_clip(
        Clip(
            id="clip_1",
            parent_id="mom_1",
            path="/c.mp4",
            state=ClipState.queued,
            meta_captions={"a/instagram": {"caption": "Clip sentence not used."}},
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


def test_the_question_does_not_mention_hashtags(tmp_path):
    """`tag_line` decides the three tags of a post when it goes out. A model asked for tags spends half of its answer on
    picks that nobody posts, so the question is about the sentence alone."""
    from fanops.prompts import caption_prompt

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _clip(led, cfg)
    request_captions(led, cfg, "clip_1", [("a", Platform.instagram), ("a", Platform.tiktok)])
    asked = json.loads(request_path(cfg, "captions", "clip_1").read_text())
    assert "hashtag" not in json.dumps(asked) and "lock" not in json.dumps(asked)
    for frames in ([], ["/f/1.jpg"]):
        assert "hashtag" not in caption_prompt({**asked, "frames": frames}).lower()
    assert set(CaptionItem.model_json_schema()["properties"]) == {"surface", "caption", "language"}


def test_an_answer_is_stored_as_its_sentence(tmp_path):
    """Also an answer to an earlier release's question, which asked for picks, a hook, an axis and a rationale."""
    cfg, led = _seed_clip_awaiting_captions(tmp_path)
    old = {"hashtags": ["#rap"], "hook": "wait for the drop", "axis": "Hook String", "rationale": "other words"}
    item = {"surface": "a/instagram", "caption": " They slept on the pocket. ", "language": "en", **old}
    answer = {"request_id": latest_request_id(cfg, "captions", "c1"), "items": [item]}
    response_path(cfg, "captions", "c1").write_text(json.dumps(answer))
    led = ingest_captions(led, cfg, "c1")
    assert led.clips["c1"].state is ClipState.captioned
    assert led.clips["c1"].meta_captions == {"a/instagram": {"caption": "They slept on the pocket."}}
