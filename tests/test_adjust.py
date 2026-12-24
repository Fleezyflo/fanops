import json

import pytest

from fanops import cli_run
from fanops.adjust import amplify, classify_outcomes
from fanops.agentstep import latest_request_id, request_path, response_path
from fanops.clip import render_aspects_for
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    Clip,
    ClipState,
    Fmt,
    Moment,
    MomentDecision,
    MomentPick,
    MomentState,
    Platform,
    Post,
    PostState,
    Source,
    SourceState,
)
from fanops.moments import ingest_moments
from tests.fixtures.speech_segments import talk_seg


def _analyzed_post(led, lift, pid, cid, mid, sid):
    if sid not in led.sources:
        led.add_source(
            Source(
                id=sid,
                source_path="/s.mp4",
                state=SourceState.moments_decided,
                duration=30.0,
                language="en",
                transcript=[
                    talk_seg("they slept on me", start=14, end=18),
                    talk_seg("second wave line here", start=16, end=30),
                ],
                signal_peaks=[],
                meta={"transcribed": True},
            )
        )
    led.add_moment(
        Moment(
            id=mid,
            parent_id=sid,
            content_token="14-21",
            start=14,
            end=21,
            reason="punchline + beat drop",
            transcript_excerpt="they slept on me",
            state=MomentState.clipped,
        )
    )
    led.add_clip(Clip(id=cid, parent_id=mid, path="/c.mp4", state=ClipState.analyzed))
    led.add_post(
        Post(
            id=pid,
            parent_id=cid,
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.analyzed,
            metrics={"lift_score": lift, "saves": 1},
            public_url="https://www.instagram.com/p/1/",
        )
    )


def _pool(led, pairs, degraded=()):
    for pid, lift in pairs:
        metrics = {"lift_score": lift}
        if pid in degraded:
            metrics["lift_degraded"] = True
        led.add_post(
            Post(
                id=pid,
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.analyzed,
                metrics=metrics,
                public_url="https://www.instagram.com/p/c/",
            )
        )
    return led


_LIVE_SHAPE = [
    ("t1", 3.0),
    ("t2", 2.5),
    ("t3", 2.0),
    ("t4", 1.8),
    ("t5", 1.5),
    ("t6", 1.2),
    ("t7", 1.0),
    ("t8", 0.9),
    ("mid", 0.5),
    ("lo", 0.0),
]


def test_classify_excludes_failed_and_ranks_by_lift(tmp_path):
    led = Ledger.load(Config(root=tmp_path))
    _pool(led, [("p1", 300), ("p2", 5), ("p3", 250), ("p4", 1), ("p5", 200), ("p6", 150), ("p7", 100), ("p8", 60)])
    # a failed post with no lift_score must NOT be classified (FIX F22)
    led.add_post(
        Post(
            id="pf",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.failed,
            metrics={"error": "boom"},
            public_url="https://www.instagram.com/p/pf/",
        )
    )
    assert classify_outcomes(led, winner_pct=0.5) == ["p1", "p3", "p5", "p6"]


def test_classify_empty_population(tmp_path):
    led = Ledger.load(Config(root=tmp_path))
    assert classify_outcomes(led) == []


def test_classify_excludes_lift_degraded_from_winners(tmp_path):
    led = Ledger.load(Config(root=tmp_path))
    _pool(led, _LIVE_SHAPE, degraded={"t1"})
    assert classify_outcomes(led) == ["t2", "t3"]
    assert "t1" not in classify_outcomes(led, per_surface=True)


@pytest.mark.integration
def test_amplify_then_ingest_then_render_produces_new_clip(tmp_path, monkeypatch):
    # T2.3 sanctioned update: the subject here is amplify's FORWARD half (request -> ingest -> render),
    # not admission. Under FANOPS_QUEUE_GATE (default ON) a machine-origin re-open is now PARKED for an
    # operator release, so the gate is turned off explicitly to reach the path under test. The park
    # itself is asserted by tests/test_machine_reopen_admission.py.
    monkeypatch.setenv("FANOPS_QUEUE_GATE", "0")
    # FIX F60: prove the learning loop's forward half end to end.
    # CI-2/CI-1: this is an INTEGRATION test — render_aspects_for() below shells out to REAL
    # ffmpeg, which is the repo's literal definition of the `integration` marker. The no-toolchain
    # `unit` CI job (pytest -m "not integration") has no ffmpeg, so without this marker the call
    # raised FileNotFoundError. Marked integration -> runs in the `e2e` job (ffmpeg installed),
    # where it genuinely renders. The amplify->ingest forward half is ALSO covered as a true unit
    # test by test_amplify_preserves_winners_published_lineage (no render call), so the unit suite
    # keeps that coverage.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _analyzed_post(led, 400, "p1", "clip_1", "mom_1", "src_1")
    led = amplify(led, cfg, ["p1"])
    payload = json.loads(request_path(cfg, "moments", "src_1").read_text())
    assert "they slept on me" in payload["guidance"]
    assert led.sources["src_1"].state is SourceState.moments_requested
    # agent answers the amplify request with a NEW moment
    rid = latest_request_id(cfg, "moments", "src_1")
    response_path(cfg, "moments", "src_1").write_text(
        MomentDecision(
            source_id="src_1",
            request_id=rid,
            picks=[MomentPick(start=16.0, end=30.0, reason="second wave like the first")],
        ).model_dump_json()
    )
    led = ingest_moments(led, cfg, "src_1")
    new = [m for m in led.moments_of("src_1") if m.content_token == "16.00-30.00"]
    assert len(new) == 1
    led, _clips = render_aspects_for(led, cfg, new[0].id, aspects={Fmt.r9x16})  # REAL ffmpeg (integration)
    # The amplified moment is wired up for rendering and survives the render pass.
    assert new[0].id in {m.id for m in led.moments_of("src_1")}


@pytest.mark.parametrize(
    ("metrics", "mined"),
    [
        ({"reach": 900.0}, False),
        ({"saves": 0.0, "shares": 0.0, "reach": 900.0}, False),
        ({"saves": None, "reach": 900.0}, False),
        ({"saves": 1.0}, True),
        ({"shares": 1.0}, True),
    ],
)
def test_amplify_mines_a_winner_only_if_someone_saved_or_shared_it(tmp_path, metrics, mined):
    """Lift also counts reach and likes, so a post nobody wanted can rank among the winners. A save or a share is the
    sign that a viewer wanted the clip, so only then is its source mined for more."""
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _analyzed_post(led, 0.9, "win", "c_win", "m_win", "src_1")
    led.posts["win"].metrics = {"lift_score": 0.9, **metrics}
    led = amplify(led, cfg, ["win"])
    assert ("pending_reopen" in led.sources["src_1"].meta) is mined  # the queue gate parks the request on the source


@pytest.mark.parametrize("queue_gate", ["0", "1"], ids=["the request is asked", "the request waits for the operator"])
def test_a_result_changes_nothing_but_its_source(tmp_path, queue_gate):
    cfg = Config(tmp_path, env={"FANOPS_QUEUE_GATE": queue_gate})
    led = Ledger.load(cfg)
    _analyzed_post(led, 90.0, "p1", "c1", "m1", "s1")
    before = led._to_doc()
    amplify(led, cfg, ["p1"])
    after = led._to_doc()
    assert [name for name in after if after[name] != before[name]] == ["sources"]


def test_amplify_respects_per_source_budget(tmp_path):
    # E1 (amplify_cap): a source that has already been amplified up to max_amplify_per_source
    # must NOT be re-requested. src.meta['amplify_count'] tracks the per-source count; at the cap
    # amplify() skips the source entirely — no write_request, no state flip — so the source stays
    # in moments_decided (it was a winner, already decided), NOT moments_requested. This bounds an
    # autonomous LLM from growing one source's clips without limit.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="s1",
            source_path="/s.mp4",
            state=SourceState.moments_decided,
            duration=30.0,
            transcript=[{"start": 14, "end": 18, "text": "they slept on me"}],
            signal_peaks=[],
            meta={"amplify_count": 3},
        )
    )
    led.add_moment(
        Moment(
            id="m1",
            parent_id="s1",
            content_token="14.00-18.00",
            start=14,
            end=18,
            reason="punchline",
            transcript_excerpt="they slept on me",
            state=MomentState.clipped,
        )
    )
    led.add_clip(Clip(id="c1", parent_id="m1", path="/c.mp4", state=ClipState.analyzed))
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.analyzed,
            metrics={"lift_score": 400.0, "saves": 1},
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    led = amplify(led, cfg, ["p1"], max_amplify_per_source=3)
    # at the cap, the source is neither re-requested nor state-flipped
    assert led.sources["s1"].state is SourceState.moments_decided
    # the cap is not silently bumped past the ceiling
    assert led.sources["s1"].meta.get("amplify_count") == 3


def test_amplify_preserves_winners_published_lineage(tmp_path, monkeypatch):
    # CRITICAL: amplifying a winner must NOT delete the winner's own published/analyzed post.
    # The post is live on the platform; deleting its ledger record orphans it (untrackable).
    # T2.3 sanctioned update: gate OFF, so the machine re-open is SERVED rather than parked — the
    # lineage rule under test only fires once the request round-trips into ingest_moments.
    monkeypatch.setenv("FANOPS_QUEUE_GATE", "0")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="s1",
            source_path="/s.mp4",
            state=SourceState.moments_decided,
            duration=30.0,
            language="en",
            transcript=[
                talk_seg("they slept on me", start=14, end=18),
                talk_seg("second wave line here", start=16, end=30),
            ],
            signal_peaks=[],
        )
    )
    led.add_moment(
        Moment(
            id="m1",
            parent_id="s1",
            content_token="14.00-18.00",
            start=14,
            end=18,
            reason="punchline",
            transcript_excerpt="they slept on me",
            state=MomentState.clipped,
        )
    )
    led.add_clip(Clip(id="c1", parent_id="m1", path="/c.mp4", state=ClipState.analyzed))
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            submission_id="SUB123",
            metrics={"lift_score": 400.0, "saves": 1},
            public_url="https://www.instagram.com/p/p1/",
        )
    )
    led = amplify(led, cfg, ["p1"])
    rid = latest_request_id(cfg, "moments", "s1")
    response_path(cfg, "moments", "s1").write_text(
        MomentDecision(
            source_id="s1", request_id=rid, picks=[MomentPick(start=16.0, end=30.0, reason="second wave")]
        ).model_dump_json()
    )
    led = ingest_moments(led, cfg, "s1")
    # the winning published post + its clip MUST survive (still trackable on-platform)
    assert "p1" in led.posts and led.posts["p1"].state is PostState.published
    assert "c1" in led.clips
    # its moment is RETIRED (suppressed from future work) but not erased
    assert led.moments["m1"].state is MomentState.retired
    # the NEW amplify moment was still created
    assert any(m.content_token == "16.00-30.00" for m in led.moments_of("s1"))


def test_amplify_default_guidance_unchanged_without_extra(tmp_path, monkeypatch):
    # extra_guidance defaults to "" -> the written moment-request guidance must NOT contain any
    # injected hook block; behavior byte-identical to today (the existing callers pass nothing).
    # T2.3 sanctioned update: gate OFF so the request is written at all (the subject is its CONTENT).
    monkeypatch.setenv("FANOPS_QUEUE_GATE", "0")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _analyzed_post(led, 90.0, "p1", "c1", "m1", "s1")
    amplify(led, cfg, ["p1"])
    payload = json.loads(request_path(cfg, "moments", "s1").read_text())
    assert "lean toward" not in payload["guidance"].lower()
    assert payload["guidance"].startswith("AMPLIFY:")


def test_amplify_injects_extra_guidance(tmp_path, monkeypatch):
    # T2.3 sanctioned update: gate OFF so the request is written at all (the subject is its CONTENT).
    monkeypatch.setenv("FANOPS_QUEUE_GATE", "0")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    _analyzed_post(led, 90.0, "p1", "c1", "m1", "s1")
    amplify(led, cfg, ["p1"], extra_guidance="WINNING_HOOK_TEXT")
    payload = json.loads(request_path(cfg, "moments", "s1").read_text())
    assert "WINNING_HOOK_TEXT" in payload["guidance"]
    assert payload["guidance"].startswith("AMPLIFY:")  # base guidance still leads


# ======================= P4(a): account-aware (per-surface) WINNER ranking =======================
def _ap(led, pid, lift, account="a", platform=Platform.instagram):
    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account=account,
            account_id="1",
            platform=platform,
            caption="x",
            state=PostState.analyzed,
            metrics={"lift_score": lift},
            public_url="https://www.instagram.com/p/c/",
        )
    )


def test_per_surface_lets_a_small_accounts_best_win(tmp_path):
    # A1: @big (6 posts) would crowd @small (2 posts) out of the GLOBAL top winner_pct. per_surface=True
    # ranks each (account, platform) on its OWN pool, so @small's best (lift 40) wins in its bucket even
    # though it never wins globally.
    led = Ledger.load(Config(root=tmp_path))
    for pid, lift in [("b1", 300), ("b2", 250), ("b3", 200), ("b4", 150), ("b5", 120), ("b6", 100)]:
        _ap(led, pid, lift, account="big")
    _ap(led, "s1", 40, account="small")
    _ap(led, "s2", 5, account="small")
    assert classify_outcomes(led) == ["b1", "b2"]  # globally crowded out
    surf = classify_outcomes(led, per_surface=True)
    assert "s1" in surf  # wins on its own surface
    assert "b1" in surf  # @big's best still wins


def test_per_surface_single_post_surface_wins(tmp_path):
    # a surface with one measured post: that post is its best, however low it stands among all of them
    led = Ledger.load(Config(root=tmp_path))
    for pid, lift in [("b1", 300), ("b2", 250), ("b3", 200), ("b4", 150), ("b5", 120), ("b6", 100), ("b7", 80)]:
        _ap(led, pid, lift, account="big")
    _ap(led, "solo", 2, account="solo")
    assert "solo" not in classify_outcomes(led)
    assert "solo" in classify_outcomes(led, per_surface=True)


def test_per_surface_buckets_by_platform_not_just_account(tmp_path):
    # the bucket key is (account, platform): the same handle's IG and TikTok are distinct surfaces, so
    # each platform's best wins independently (matches the per-platform integration model).
    led = Ledger.load(Config(root=tmp_path))
    _ap(led, "ig1", 300, account="a", platform=Platform.instagram)
    _ap(led, "ig2", 250, account="a", platform=Platform.instagram)
    _ap(led, "tk1", 40, account="a", platform=Platform.tiktok)  # @a's best on TikTok (globally low)
    _ap(led, "tk2", 5, account="a", platform=Platform.tiktok)
    on = classify_outcomes(led, per_surface=True)
    assert "ig1" in on and "tk1" in on  # each platform's best wins


def test_the_learn_pass_ranks_each_surface_when_told_to(tmp_path):
    # A small account's best loses the ranking of all posts, wins its own surface, and its source is asked for more.
    env = {
        "FANOPS_ADJUST_PER_SURFACE": "on",
        "FANOPS_LEARN_AMPLIFY": "1",
        "FANOPS_QUEUE_GATE": "0",
        "FANOPS_ACCOUNT_CASTING": "0",
    }
    cfg = Config(tmp_path, env=env)
    led = Ledger.load(cfg)
    for pid, lift in [("b1", 300), ("b2", 250), ("b3", 200), ("b4", 150), ("b5", 120), ("b6", 100)]:
        _ap(led, pid, lift, account="big")
    _ap(led, "s2", 5, account="small")
    led.add_source(
        Source(
            id="s_small",
            source_path="/s.mp4",
            state=SourceState.moments_decided,
            duration=30.0,
            transcript=[{"start": 14, "end": 18, "text": "they slept on me"}],
            signal_peaks=[],
            meta={"transcribed": True},
        )
    )
    led.add_moment(
        Moment(
            id="m_s1",
            parent_id="s_small",
            content_token="14-21",
            start=14,
            end=21,
            reason="r",
            transcript_excerpt="they slept on me",
            state=MomentState.clipped,
        )
    )
    led.add_clip(Clip(id="c_s1", parent_id="m_s1", path="/c.mp4", state=ClipState.analyzed))
    led.add_post(
        Post(
            id="s1",
            parent_id="c_s1",
            account="small",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.analyzed,
            metrics={"lift_score": 40, "saves": 1},
            public_url="https://www.instagram.com/p/s1/",
        )
    )
    led.save()
    assert "s1" not in classify_outcomes(led)  # crowded out globally
    cli_run.learn_pass(cfg)
    again = Ledger.load(cfg)
    assert again.sources["s_small"].state is SourceState.moments_requested
    assert request_path(cfg, "moments", "s_small").exists()
