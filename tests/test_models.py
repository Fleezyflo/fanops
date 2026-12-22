# tests/test_models.py
import pytest
from pydantic import ValidationError

from fanops.models import (
    CaptionItem,
    CaptionSet,
    Clip,
    ClipState,
    Moment,
    MomentDecision,
    MomentPick,
    MomentRequest,
    MomentState,
    Platform,
    Post,
    PostState,
    Source,
    SourceState,
    on_screen_hook,
    realized_seconds,
)


def test_on_screen_hook_drops_a_decision_envelope():
    echo = '{"hook": null, "hook_frames_unread": true, "request_id": null}'
    assert on_screen_hook(echo) is None
    assert on_screen_hook('{"hook": "the part you replay", "request_id": "r1"}') == "the part you replay"
    assert on_screen_hook("the part you replay") == "the part you replay"
    assert on_screen_hook("  ") is None
    assert on_screen_hook('{"score": 1}') == '{"score": 1}'


def test_source_defaults_catalogued():
    s = Source(id="src_1", source_path="/s/x.mp4")
    assert s.state is SourceState.catalogued and s.transcript is None


def test_moment_hook_strategy_defaults_none():
    m = Moment(id="m1", parent_id="src_1", start=0.0, end=10.0, reason="x")
    assert m.hook_strategy is None  # M2: router annotation; old ledgers load (no migration)


def test_stitch_plan_defaults_suggested():
    from fanops.models import StitchPlan, StitchState

    sp = StitchPlan(id="sp1", clip_id="c1", strategy_key="impact_cut")
    assert sp.state is StitchState.suggested  # born suggested (operator-approval gated)
    assert sp.asset_ids == [] and sp.plan_params == {}
    assert sp.base_fingerprint is None and sp.error_reason is None


def test_stitch_plan_id_is_deterministic_and_content_addressed():
    from fanops.models import stitch_plan_id

    a = stitch_plan_id("clip_1", ["asset_b", "asset_a"], "impact_cut", {"cut": 1.0})
    b = stitch_plan_id("clip_1", ["asset_a", "asset_b"], "impact_cut", {"cut": 1.0})  # asset order swapped
    c = stitch_plan_id("clip_1", ["asset_a"], "impact_cut", {"cut": 1.0})  # different asset set
    d = stitch_plan_id("clip_2", ["asset_a", "asset_b"], "impact_cut", {"cut": 1.0})  # different clip
    assert a == b  # deterministic + asset-order-independent (dedup key)
    assert a != c and a != d  # different pairing / clip -> different id
    assert a.startswith("stitch_")


def test_unit_parent_chain():
    s = Source(id="src_1", source_path="/s/x.mp4")
    m = Moment(
        id="mom_1",
        parent_id=s.id,
        start=1.0,
        end=8.0,
        reason="punchline + beat drop",
        transcript_excerpt="they slept on me",
    )
    c = Clip(id="clip_1", parent_id=m.id, path="/c/clip_1.mp4")
    p = Post(id="post_1", parent_id=c.id, account="a", account_id="98432", platform=Platform.instagram, caption="x")
    assert m.parent_id == s.id and c.parent_id == m.id and p.parent_id == c.id


def test_post_submission_started_at_is_additive_with_default():
    # MOL-709: additive Optional[str]=None — an old ledger row lacking the key loads as None, so there is
    # no migration and no SCHEMA_VERSION bump (precedent: reconcile_candidate_id / media_id / product_type).
    p = Post(id="post_1", parent_id="clip_1", account="a", account_id="98432", platform=Platform.instagram, caption="x")
    assert p.submission_started_at is None
    from fanops.ledger import SCHEMA_VERSION

    assert SCHEMA_VERSION == 12, "MOL-824 renamed Post.product_type→post_type with a v12 migration"


def test_post_postiz_state_defaults_none_on_old_ledger_rows():
    # MOL-784: additive Optional[str]=None. A PRODUCTION row written before the field existed must load
    # unchanged — the ledger is never wiped or migrated, so back-compat is the whole contract here.
    p = Post(id="post_1", parent_id="clip_1", account="a", account_id="98432", platform=Platform.instagram, caption="x")
    assert p.postiz_state is None
    old = Post.model_validate(
        {
            "id": "post_2",
            "parent_id": "clip_1",
            "account": "a",
            "account_id": "98432",
            "platform": "instagram",
            "caption": "x",
        }
    )
    assert old.postiz_state is None  # no key on disk -> None, not a ValidationError


def test_post_postiz_state_round_trips_the_raw_backend_string():
    # the value contract: Postiz's own vocabulary verbatim, plus the "absent" sentinel (no row in the
    # mirrored window). Stored and re-read unchanged — never re-mapped onto PostState.
    p = Post.model_validate(
        {
            "id": "post_3",
            "parent_id": "clip_1",
            "account": "a",
            "account_id": "98432",
            "platform": "instagram",
            "caption": "x",
            "postiz_state": "PUBLISHED",
        }
    )
    assert p.postiz_state == "PUBLISHED"
    assert p.model_dump()["postiz_state"] == "PUBLISHED"
    assert (
        Post(
            id="post_4",
            parent_id="clip_1",
            account="a",
            account_id="98432",
            platform=Platform.instagram,
            caption="x",
            postiz_state="absent",
        ).postiz_state
        == "absent"
    )


def test_moment_requires_reason():
    with pytest.raises(ValidationError):
        Moment(id="m", parent_id="src", start=0.0, end=5.0)  # no reason


def test_clip_hold_and_retire_are_first_class():
    c = Clip(id="c", parent_id="m", path="/c.mp4", held=True, held_reason="begging")
    assert c.held is True and c.held_reason == "begging"
    assert ClipState.held.value == "held" and ClipState.retired.value == "retired"


def test_post_failed_is_distinct_from_analyzed():
    assert PostState.failed.value == "failed"
    assert PostState.analyzed.value == "analyzed"
    assert PostState.failed is not PostState.analyzed


def test_post_carries_account_id_and_media():
    p = Post(
        id="p",
        parent_id="c",
        account="a",
        account_id="98432",
        platform=Platform.tiktok,
        caption="x",
        media_urls=["https://h/v.mp4"],
    )
    assert p.account_id == "98432" and p.media_urls == ["https://h/v.mp4"]


def test_every_unit_has_error_state():
    assert SourceState.error and MomentState.error and ClipState.error and PostState.error


def test_moment_request_carries_request_id():
    req = MomentRequest(
        source_id="src_1",
        request_id="r1",
        duration=42.0,
        transcript=[{"start": 0.0, "end": 3.0, "text": "intro"}],
        signal_peaks=[{"t": 16.0, "kind": "loudness"}],
    )
    assert req.request_id == "r1"
    dec = MomentDecision(
        source_id="src_1",
        request_id="r1",
        picks=[MomentPick(start=14.0, end=21.0, reason="bar lands, beat drops", transcript_excerpt="they slept on me")],
    )
    assert dec.request_id == "r1" and dec.picks[0].end == 21.0


def test_caption_set_roundtrip():
    cs = CaptionSet(
        request_id="rc1",
        items=[CaptionItem(surface="a/instagram", caption="no warning. just impact.", hashtags=["#mohflow"])],
    )
    assert cs.items[0].surface == "a/instagram" and cs.request_id == "rc1"


def test_moment_pick_rejects_non_finite_timestamps():
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValidationError):
            MomentPick(start=bad, end=5.0, reason="r")
        with pytest.raises(ValidationError):
            MomentPick(start=0.0, end=bad, reason="r")


# ---- M1b (frame-seeing two-pass): pick gate / hook gate split ----
def test_moment_state_has_picked():
    # a moment is BORN `picked` in pass-1 (window chosen, hook NOT yet authored) — NOT renderable;
    # pass-2 (moment_hooks) promotes it to `decided`. Render keys on `decided`, so a picked moment waits.
    assert MomentState.picked.value == "picked"


def test_source_state_has_picks_decided():
    # pass-1 reconciled picks into `picked` moments; the per-pick hook gates are now in flight.
    assert SourceState.picks_decided.value == "picks_decided"


def test_moment_pick_is_pick_only_no_hook_fields():
    # the pick pass chooses WINDOWS only; hook authoring moved to the frame-seeing moment_hooks gate.
    assert "hook" not in MomentPick.model_fields
    assert "hooks_by_persona" not in MomentPick.model_fields
    p = MomentPick(start=14.0, end=21.0, reason="bar lands, beat drops")
    assert not hasattr(p, "hook")


def test_moment_hook_decision_carries_hook_only():
    from fanops.models import MomentHookDecision

    d = MomentHookDecision(request_id="r1", hook="the line you replay")
    assert d.hook == "the line you replay"
    assert "hooks_by_persona" not in MomentHookDecision.model_fields
    # a CLEAN pick: the author legitimately returns no hook (better clean than slop) — still valid.
    d2 = MomentHookDecision(request_id="r2")
    assert d2.hook is None


# ---- MOL-142 (P1 schema): MomentPick.personas owner + MomentRequest full spec ----
def test_pick_personas_field_retained():
    assert "personas" in MomentPick.model_fields
    p = MomentPick(start=1.0, end=5.0, reason="r", personas=["a"])
    assert p.personas == ["a"]


def test_pick_validator_rejects_multi_owner():
    with pytest.raises(ValidationError):
        MomentPick(start=1.0, end=5.0, reason="r", personas=["a", "b"])


def test_request_personas_carries_full_spec():
    spec = {
        "handle": "@a",
        "directive": "champions punchlines",
        "band": "7-21s",
        "framing": "top",
        "selection_scope": "subject_locked",
        "hook_angle": "curiosity",
        "corpus": ["#tag1"],
    }
    req = MomentRequest(source_id="src_1", request_id="r1", duration=42.0, personas=[spec])
    assert set(req.personas[0].keys()) == {
        "handle",
        "directive",
        "band",
        "framing",
        "selection_scope",
        "hook_angle",
        "corpus",
    }


def test_moment_hook_request_carries_window_and_frames():
    from fanops.models import MomentHookRequest

    r = MomentHookRequest(
        source_id="src_1",
        moment_id="moment_x",
        token="14.00-21.00",
        request_id="r1",
        start=14.0,
        end=21.0,
        reason="bar lands",
        transcript_excerpt="they slept on me",
        frames=["/k/a.jpg"],
        personas=[{"handle": "@a", "persona": "underground"}],
    )
    assert r.frames == ["/k/a.jpg"] and r.start == 14.0 and r.moment_id == "moment_x"


def test_post_has_no_variant_fields():
    from fanops.models import Platform, Post, PostState

    assert "variant_key" not in Post.model_fields
    assert "variant_hook" not in Post.model_fields
    p = Post(
        id="p2",
        parent_id="c1",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        state=PostState.queued,
        public_url="https://www.instagram.com/p/p2/",
    )
    assert p.clip_profile is None


# ---- M1 (structural-hooks): asset origin (native vs third-party) ----
# origin_kind is a THIRD axis, distinct from source_origin (drop|url|scan, HOW it arrived) and the
# P1 creative-provenance (first_frame_kind, attribution). WRITE-ONCE at catalogue.
def test_source_origin_kind_defaults_native():
    s = Source(id="src_1", source_path="/s/x.mp4")  # old ledgers (no field) load as native
    assert s.origin_kind == "native"


def test_source_origin_kind_accepts_third_party():
    s = Source(id="src_1", source_path="/s/x.mp4", origin_kind="third_party")
    assert s.origin_kind == "third_party"


def test_source_origin_kind_rejects_unknown_value():
    with pytest.raises(ValidationError):  # a Literal -> bad value rejected at construct/load
        Source(id="src_1", source_path="/s/x.mp4", origin_kind="borrowed")


def test_source_state_has_retired_and_discovered():
    # retired = removed (never deleted); discovered = a rebuild orphan, inert until an operator confirms
    assert SourceState.retired.value == "retired" and SourceState.discovered.value == "discovered"


# ---- content-lifecycle Phase 2: created_at (Source+Post) + published_at (Post) day-anchor ----
def test_source_post_created_at_default_none():
    # Optional[str]=None so an OLD-shape ledger row (no created_at/published_at) loads unchanged.
    s = Source(id="src_1", source_path="/s/x.mp4")
    assert s.created_at is None
    p = Post(id="p", parent_id="c", account="a", account_id="1", platform=Platform.instagram, caption="x")
    assert p.created_at is None and p.published_at is None
    # old-shape dicts (no new keys) validate
    s2 = Source.model_validate({"id": "src_2", "source_path": "/s/y.mp4"})
    p2 = Post.model_validate(
        {"id": "p2", "parent_id": "c", "account": "a", "account_id": "1", "platform": "tiktok", "caption": "x"}
    )
    assert s2.created_at is None and p2.created_at is None and p2.published_at is None


def test_source_post_created_at_round_trip():
    s = Source(id="src_1", source_path="/s/x.mp4", created_at="2026-06-19T10:00:00Z")
    p = Post(
        id="p",
        parent_id="c",
        account="a",
        account_id="1",
        platform=Platform.instagram,
        caption="x",
        created_at="2026-06-19T11:00:00Z",
        published_at="2026-06-19T12:00:00Z",
    )
    assert s.created_at == "2026-06-19T10:00:00Z"
    assert p.created_at == "2026-06-19T11:00:00Z" and p.published_at == "2026-06-19T12:00:00Z"


# ---- MOL-176 (S1): segments schema + envelope + realized duration ----
def test_pick_segments_default_empty():
    # empty segments -> byte-identical single-window pick (no supercut)
    p = MomentPick(start=14.0, end=21.0, reason="bar lands, beat drops")
    assert p.segments == [] and p.start == 14.0 and p.end == 21.0
    assert realized_seconds(p) == pytest.approx(7.0)


def test_pick_segments_envelope_and_realized():
    # non-empty segments -> start/end are the envelope; realized = sum of spans (not envelope width)
    p = MomentPick(start=99.0, end=99.0, reason="supercut", segments=[(10.0, 12.0), (20.0, 23.5), (40.0, 41.0)])
    assert p.start == 10.0 and p.end == 41.0  # envelope, not caller's 99
    assert realized_seconds(p) == pytest.approx(6.5)  # 2+3.5+1, not 31


@pytest.mark.parametrize(
    "segments",
    [
        pytest.param([(5.0, 7.0), (2.0, 4.0)], id="out_of_order"),
        pytest.param([(1.0, 5.0), (4.0, 8.0)], id="overlapping"),
    ],
)
def test_pick_segments_reject_a_bad_order(segments):
    with pytest.raises(ValidationError):
        MomentPick(start=0.0, end=10.0, reason="r", segments=segments)


def test_pick_segments_reject_too_short():
    with pytest.raises(ValidationError):
        MomentPick(start=0.0, end=10.0, reason="r", segments=[(1.0, 1.3)])  # < _MIN_MOMENT_S


def test_moment_segments_additive_old_ledger_loads():
    # old ledgers (no segments key) load with default []
    m = Moment.model_validate({"id": "m1", "parent_id": "src_1", "start": 1.0, "end": 8.0, "reason": "x"})
    assert m.segments == [] and m.start == 1.0 and m.end == 8.0


# ---- MOL-146 (P5): Moment owner-stamped cut spec at pick birth ----
def test_moment_has_clip_profile_and_framing_fields():
    assert "clip_profile" in Moment.model_fields and "framing" in Moment.model_fields
    m = Moment(id="m1", parent_id="src_1", start=1.0, end=8.0, reason="x")
    assert m.clip_profile is None and m.framing is None
    m2 = Moment.model_validate({"id": "m1", "parent_id": "src_1", "start": 1.0, "end": 8.0, "reason": "x"})
    assert m2.clip_profile is None and m2.framing is None  # old ledgers load


def test_segments_tuple_json_roundtrip():
    p = MomentPick(start=0.0, end=0.0, reason="r", segments=[(1.0, 3.0), (5.0, 7.0)])
    raw = p.model_dump()
    assert raw["segments"] == [[1.0, 3.0], [5.0, 7.0]]  # JSON lists
    p2 = MomentPick.model_validate(raw)
    assert p2.segments == [(1.0, 3.0), (5.0, 7.0)] and p2 == p


# ---- MOL-155 (P14): dead casting-request models removed; flip fields retained ----
def test_casting_request_models_gone():
    import fanops.models as m

    for gone in ("MomentCastingRequest", "MomentCastingDecision"):
        assert gone not in dir(m), f"{gone} should be removed from fanops.models"


def test_moment_request_personas_retained():
    assert "personas" in MomentRequest.model_fields
    assert "personas" in MomentPick.model_fields


def test_old_casting_response_extra_ignored():
    # stale on-disk casting artifacts may carry selections/reach_prior; live models ignore unknown keys.
    d = MomentDecision.model_validate(
        {"source_id": "s", "request_id": "r", "picks": [], "selections": {"a": ["m1"]}, "reach_prior": 0.5}
    )
    assert d.picks == [] and "selections" not in d.model_dump()
