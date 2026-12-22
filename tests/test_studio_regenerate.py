# tests/test_studio_regenerate.py — Regenerate (review-first milestone 3): re-run the caption model
# for ONE queued post from the browser, honoring the operator's typed guidance and re-applying the
# SAME brand-risk guard the pipeline uses — so "press regenerate and it gives it to me again" never
# bypasses the off-brand HOLD and never asks the operator to hand-write a caption.
from datetime import datetime, timezone, timedelta
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Source, Moment, Clip, Post, Platform, PostState, ClipState, MomentState, Fmt
from fanops.errors import ToolchainMissingError
from fanops.studio.actions_edit import regenerate_caption

NOW = datetime(2026, 6, 6, 12, 0, tzinfo=timezone.utc)
# Fixed far-future schedule so the seeded post stays editable (not imminent) under BOTH the unit
# tests (now=NOW) and the route tests (real wall-clock now, which NOW would already be behind).
FUTURE = "2099-01-01T00:00:00Z"


def _z(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _seed(cfg, caption="OLD", lang="en", state=PostState.queued):
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_1", source_path="/s.mp4", language=lang))
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="0-7",
            start=0,
            end=7,
            reason="r",
            transcript_excerpt="the beat drops here",
            state=MomentState.clipped,
        )
    )
    led.add_clip(Clip(id="clip_1", parent_id="mom_1", path="/c.mp4", aspect=Fmt.r9x16, state=ClipState.queued))
    led.add_post(
        Post(
            id="p_edit",
            parent_id="clip_1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption=caption,
            state=state,
            scheduled_time=FUTURE,
            public_url="https://www.instagram.com/p/p_edit/",
        )
    )
    led.save()
    return led


def _model(caption="A FRESH TAKE", hashtags=None, surface="a/instagram"):
    """A fake caption model: returns a CaptionSet-shaped dict for the post's surface (no network)."""

    def m(prompt, schema):
        return {"items": [{"surface": surface, "caption": caption, "hashtags": hashtags or [], "language": "en"}]}

    return m


def test_regenerate_rewrites_queued_post(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = regenerate_caption(cfg, "p_edit", "punchier", model=_model("PUNCHIER LINE", ["#hiphop", "#rap"]), now=NOW)
    assert res.ok is True
    p = Ledger.load(cfg).posts["p_edit"]
    # pipeline parity (ingest_captions contract): persist the model sentence; hashtags stay the
    # vetted <=4 array. Cold fixture (no corpus/store): unmeasured picks die and the tag line is
    # honest-empty. An empty sentence is rejected (caption_tags_only); a sentence with no surviving
    # tags is not. Non-empty tag survival is covered by
    # test_regenerate_payload_carries_corpus_and_vet_keeps_it.
    assert p.hashtags == [] and p.caption == "PUNCHIER LINE"
    assert res.detail["caption"] == p.caption


def test_regenerate_passes_operator_guidance_and_context_to_model(tmp_path):
    # The operator's typed hint AND the clip's transcript excerpt must both reach the model — that is
    # what makes the new take reflect "change this information" rather than a blind re-roll.
    cfg = Config(root=tmp_path)
    _seed(cfg)
    seen = {}

    def m(prompt, schema):
        seen["prompt"] = prompt
        return {"items": [{"surface": "a/instagram", "caption": "ok", "language": "en"}]}

    regenerate_caption(cfg, "p_edit", "mention the beat drop", model=m, now=NOW)
    assert "mention the beat drop" in seen["prompt"]  # operator hint reached the model
    assert "the beat drops here" in seen["prompt"]  # clip transcript excerpt is context


def test_regenerate_rejects_offbrand_without_persisting(tmp_path):
    # the SAME brand-risk guard the pipeline applies (caption.brand_risk_flag) — a regenerated
    # "link in bio" must be REJECTED, never written, so regenerate can't bypass the off-brand HOLD.
    cfg = Config(root=tmp_path)
    _seed(cfg, caption="CLEAN")
    res = regenerate_caption(cfg, "p_edit", "", model=_model("check the link in bio"), now=NOW)
    assert res.ok is False and "brand" in (res.error or "").lower()
    assert Ledger.load(cfg).posts["p_edit"].caption == "CLEAN"  # unchanged — no guardrail bypass


def test_regenerate_payload_carries_corpus_and_vet_keeps_it(tmp_path):
    # HV1-PR3: regen prompt/vet use the source lock, not the account corpus / 80-pile.
    import json as _json
    from fanops.source_tags_sidecar import source_tag_locks_path

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        _json.dumps(
            {
                "accounts": [
                    {
                        "handle": "a",
                        "platforms": ["instagram"],
                        "status": "active",
                        "hashtag_corpus": ["#alphacorpus", "#betacorpus"],
                    }
                ]
            }
        )
    )
    lock_path = source_tag_locks_path(cfg)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        _json.dumps(
            {
                "src_1": {
                    "pile": ["#locktag", "#alphacorpus"],
                    "lock": ["#locktag"],
                    "researched_at": "2026-08-17T00:00:00Z",
                },
            }
        )
    )
    _seed(cfg)
    seen = {}

    def m(prompt, schema):
        seen["prompt"] = prompt
        return {
            "items": [
                {
                    "surface": "a/instagram",
                    "caption": "x",
                    "language": "en",
                    "hashtags": ["#locktag", "#alphacorpus", "#j1", "#j2", "#j3"],
                }
            ]
        }

    res = regenerate_caption(cfg, "p_edit", "", model=m, now=NOW)
    assert res.ok is True
    assert "#locktag" in seen["prompt"]
    assert "UNION" not in seen["prompt"]
    p = Ledger.load(cfg).posts["p_edit"]
    assert "#locktag" in p.hashtags and len(p.hashtags) <= 4
    assert "#alphacorpus" not in p.hashtags
    assert not any(t.startswith("#j") for t in p.hashtags)


def test_regenerate_guards_non_queued(tmp_path):
    cfg = Config(root=tmp_path)
    led = _seed(cfg)
    led.posts["p_edit"] = led.posts["p_edit"].model_copy(update={"state": PostState.published})
    led.save()
    res = regenerate_caption(cfg, "p_edit", "", model=_model(), now=NOW)
    assert res.ok is False and "queued" in (res.error or "").lower()


def test_regenerate_guards_imminent(tmp_path):
    cfg = Config(root=tmp_path)
    led = _seed(cfg)
    led.posts["p_edit"].scheduled_time = _z(NOW + timedelta(minutes=1))
    led.save()
    res = regenerate_caption(cfg, "p_edit", "", model=_model(), now=NOW)
    assert res.ok is False and "imminent" in (res.error or "").lower()


def test_regenerate_unknown_post(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)
    res = regenerate_caption(cfg, "nope", "", model=_model(), now=NOW)
    assert res.ok is False and "no such post" in (res.error or "").lower()


def test_regenerate_surfaces_missing_claude(tmp_path):
    # No `claude` on PATH -> the model raises ToolchainMissingError; surface a clean, actionable
    # message (run autopilot), never a 500, and never touch the caption.
    cfg = Config(root=tmp_path)
    _seed(cfg, caption="KEEP")

    def boom(prompt, schema):
        raise ToolchainMissingError("claude not found on PATH")

    res = regenerate_caption(cfg, "p_edit", "", model=boom, now=NOW)
    assert res.ok is False and "claude" in (res.error or "").lower()
    assert Ledger.load(cfg).posts["p_edit"].caption == "KEEP"  # unchanged


def test_regenerate_picks_exact_surface_among_many(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg)

    def m(prompt, schema):
        # the b/youtube decoy is OFF-BRAND: picking it would REJECT, so res.ok proves a/instagram won
        return {
            "items": [
                {"surface": "b/youtube", "caption": "check the link in bio", "language": "en"},
                {"surface": "a/instagram", "caption": "RIGHT", "hashtags": ["#hiphop"], "language": "en"},
            ]
        }

    res = regenerate_caption(cfg, "p_edit", "", model=m, now=NOW)
    assert res.ok is True and res.detail["caption"] == "RIGHT"


def test_regenerate_accepts_lone_item_on_surface_mismatch(tmp_path):
    # Single-surface regen: if the model returns exactly ONE item whose surface label differs from
    # ours (off-by-format), accept it rather than failing — the production happy path (one surface).
    cfg = Config(root=tmp_path)
    _seed(cfg)

    def m(prompt, schema):
        return {"items": [{"surface": "wrong/label", "caption": "LONE", "hashtags": ["#hiphop"], "language": "en"}]}

    res = regenerate_caption(cfg, "p_edit", "", model=m, now=NOW)
    assert res.ok is True and res.detail["caption"] == "LONE"


def test_regenerate_rejects_tags_only_without_persisting(tmp_path):
    # Same stem as ingest HOLD: a tags-only model caption is rejected, never written as language.
    cfg = Config(root=tmp_path)
    _seed(cfg, caption="CLEAN")
    res = regenerate_caption(cfg, "p_edit", "", model=_model("#hiphop #rap", ["#hiphop", "#rap"]), now=NOW)
    assert res.ok is False and "caption_tags_only" in (res.error or "")
    assert Ledger.load(cfg).posts["p_edit"].caption == "CLEAN"  # unchanged — no tag-line manufacture


def test_regenerate_malformed_model_output_rejected(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, caption="KEEP")

    def m(prompt, schema):
        return {"items": [{"surface": "a/instagram"}]}  # missing required caption

    res = regenerate_caption(cfg, "p_edit", "", model=m, now=NOW)
    assert res.ok is False
    assert Ledger.load(cfg).posts["p_edit"].caption == "KEEP"  # unchanged


# ---- Flask wiring ----
def test_regenerate_route_unknown_post_shows_clean_error(tmp_path):
    from fanops.studio.app import create_app

    cfg = Config(root=tmp_path)
    _seed(cfg)
    app = create_app(cfg)
    app.config.update(TESTING=True)
    r = app.test_client().post("/regenerate/nope", data={"guidance": ""})
    assert r.status_code == 200 and b"no such post" in r.data


def test_review_card_renders_regenerate_button(tmp_path):
    # Review shows awaiting_approval posts (the approve worklist); the edit/regenerate controls work pre-approval.
    from fanops.studio.app import create_app

    cfg = Config(root=tmp_path)
    _seed(cfg, state=PostState.awaiting_approval)
    app = create_app(cfg)
    app.config.update(TESTING=True)
    r = app.test_client().get("/review?view=list")
    assert r.status_code == 200 and b"Regenerate" in r.data


# --- MOL-512 (C-2): regenerate vets from the account's persona aligned pool -------------------


def test_regenerate_vets_from_persona_aligned_store_not_global(tmp_path):
    """HV1-PR3: regen vets the source lock, not the persona aligned pool or global cache."""
    import json as _json
    from fanops.source_tags_sidecar import source_tag_locks_path
    from datetime import timezone as _tz

    cfg = Config(root=tmp_path)
    now = datetime.now(_tz.utc).isoformat()
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text(
        _json.dumps(
            {
                "#hiphop": {"graph_id": "1", "like_count": 100, "measured_at": now, "media_count": 50_000.0},
                "#detroitrap": {
                    "graph_id": "2",
                    "like_count": 900,
                    "measured_at": now,
                    "media_count": 50_000.0,
                    "from": {"#hiphop": 2},
                },
                "#podcast": {"graph_id": "3", "like_count": 200, "measured_at": now, "media_count": 50_000.0},
                "#interview": {
                    "graph_id": "4",
                    "like_count": 800,
                    "measured_at": now,
                    "media_count": 50_000.0,
                    "from": {"#podcast": 2},
                },
                "#globalwinner": {"graph_id": "5", "like_count": 9999, "measured_at": now, "media_count": 50_000.0},
            }
        )
    )
    lock_path = source_tag_locks_path(cfg)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        _json.dumps(
            {
                "src_1": {
                    "pile": ["#detroitrap", "#interview"],
                    "lock": ["#detroitrap"],
                    "researched_at": "2026-08-17T00:00:00Z",
                },
            }
        )
    )
    _seed(cfg)
    res = regenerate_caption(
        cfg, "p_edit", "", model=_model("x", ["#detroitrap", "#interview", "#globalwinner", "#podcast"]), now=NOW
    )
    assert res.ok is True
    tags = Ledger.load(cfg).posts["p_edit"].hashtags
    assert "#detroitrap" in tags
    assert "#interview" not in tags and "#podcast" not in tags and "#globalwinner" not in tags


def test_regenerate_waits_on_a_tripped_breaker(tmp_path, mocker):
    """Regenerate's default model goes through the gates' door: under a tripped rate-limit breaker it spawns
    no claude, says why, and keeps the caption. Fails on 00b2777c: the click reached the LLM whatever its quota."""
    import pytest
    from fanops.llm import claude_json
    from fanops.llm_errors import LlmRateLimitError
    from claude_fakes import claude

    cfg = Config(root=tmp_path)
    _seed(cfg, caption="KEEP")
    spawns = []
    mocker.patch("fanops.llm.subprocess.run", side_effect=claude(spawns, {"refuse": True}))
    mocker.patch("fanops.llm._sleep")
    with pytest.raises(LlmRateLimitError):
        claude_json("q", {"type": "object"}, cfg=cfg)
    before = len(spawns)
    res = regenerate_caption(cfg, "p_edit", "", now=NOW)
    assert res.ok is False and "held until" in (res.error or "")
    assert len(spawns) == before and Ledger.load(cfg).posts["p_edit"].caption == "KEEP"
