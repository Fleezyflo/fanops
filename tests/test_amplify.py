"""More clips of a video whose clip viewers wanted: a pass offers them, nothing is asked before the operator presses Find more
clips, and what comes is added to the clips that the video has."""

import json

import pytest

from fanops.accounts import Accounts
from fanops.adjust import ask_for_more, offers
from fanops.agentstep import gate_keys_for, request_path
from fanops.cli_run import learn_pass
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import MomentState, Platform, PostState, SourceState
from fanops.moments import ingest_moments
from fanops.studio import actions_run
from fanops.studio.app import create_app
from tests.claude_fakes import Claude, answer, editor
from tests.conftest import at_72h, on_zernio, post_waits
from tests.fakes import FakeHost, video_tools
from tests.fixtures.speech_segments import talk_seg

SAID = [talk_seg(f"line {n}", start=10.0 * n, end=10.0 * n + 9) for n in range(12)]
ENV = {"FANOPS_SMART_FRAMING": "0", "FANOPS_ISOLATE_VOCALS": "0"}


def _went_out(cfg, pid, counts, *, source="src_1", start=0.0, **post):
    """A post that went out more than 72 hours ago, with these numbers then and now."""
    link = {"public_url": f"https://www.instagram.com/p/{pid}/", "published_at": "2026-01-01T00:00:00Z"}
    row = {"state": PostState.analyzed, **at_72h(**counts), **link, **post}
    clip = {"meta_captions": {"a/instagram": {"caption": "x"}}}
    post_waits(cfg, pid, source=source, start=start, clip=clip, **row)


@pytest.fixture
def cfg(tmp_path):
    """Two videos of account `a`. The clip of the first that shows 0 to 7 was shared twice and beats two of three others."""
    cfg = Config(tmp_path, env=dict(ENV), host=FakeHost(run=video_tools()))
    on_zernio(cfg, "a/instagram", "b/instagram", account_id="1")
    _went_out(cfg, "good", {"shares": 2, "views": 50}, start=0.0)
    _went_out(cfg, "seen", {"views": 40}, start=20.0)
    _went_out(cfg, "other", {"views": 9000}, source="src_2")
    _went_out(cfg, "last", {"views": 3}, source="src_2", start=20.0)
    with Ledger.transaction(cfg) as led:
        for video in led.sources.values():
            video.transcript, video.meta = SAID, {"transcribed": True}
            led.set_source_state(video.id, SourceState.moments_decided)
    return cfg


def _offers(cfg):
    return {
        video: [w.post.id for w in wanted] for video, wanted in offers(Ledger.load(cfg), Accounts.load(cfg)).items()
    }


def _asked(cfg):
    return json.loads(request_path(cfg, "moments", "src_1.a").read_text())


def _answered(cfg, *picks):
    """Ask for more of the first video and take these picks, `(start, end)`."""
    with Ledger.transaction(cfg) as led:
        assert ask_for_more(led, cfg, "src_1")
    said = [{"start": start, "end": end, "reason": "lands"} for start, end in picks]
    to = request_path(cfg, "moments", "src_1.a")
    reply = {"source_id": "src_1", "request_id": _asked(cfg)["request_id"], "picks": said}
    to.with_name(to.name.replace(".request.", ".response.")).write_text(json.dumps(reply))
    with Ledger.transaction(cfg) as led:
        ingest_moments(led, cfg, "src_1")
    return Ledger.load(cfg)


def _lines(cfg, stage):
    return [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["stage"] == stage]


def test_a_shared_clip_makes_one_offer(cfg):
    before = Ledger.load(cfg)._to_doc()
    learn_pass(cfg)
    learn_pass(cfg)
    assert _offers(cfg) == {"src_1": ["good"]}
    (offered,) = _lines(cfg, "amplify")  # said once, however many passes see it
    assert (offered["outcome"], offered["video"], offered["standing"]) == ("offered", "src_1", "67")
    assert Ledger.load(cfg)._to_doc() == before and not request_path(cfg, "moments", "src_1.a").exists()
    with Ledger.transaction(cfg) as led:
        assert ask_for_more(led, cfg, "src_1") and not ask_for_more(led, cfg, "src_1")
    assert _offers(cfg) == {}


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"metrics": {"views": 50}}, id="nobody saved or shared it"),
        pytest.param({"metrics_series": []}, id="too young to compare"),
        pytest.param({"account": "gone"}, id="its account is not active"),
    ],
)
def test_no_offer(cfg, change):
    with Ledger.transaction(cfg) as led:
        led.posts["good"] = led.posts["good"].model_copy(update=change)
    assert _offers(cfg) == {}


def test_no_offer_for_a_post_in_the_lower_half_or_a_video_that_is_gone(cfg):
    for n in range(4):
        _went_out(cfg, f"better{n}", {"saves": 9}, source="src_3", start=20.0 * n)
    with Ledger.transaction(cfg) as led:
        led.set_source_state("src_3", SourceState.moments_decided)
    assert _offers(cfg).keys() == {"src_3"}
    (cfg.sources / "src_3.mp4").unlink()
    assert _offers(cfg) == {}


def test_the_request_keeps_the_brand_brief(cfg):
    cfg.context_path.write_text("A Syrian rapper. Never call him humble.")
    with Ledger.transaction(cfg) as led:
        ask_for_more(led, cfg, "src_1")
    assert gate_keys_for(cfg, "moments", "src_1.") == ["src_1.a"]  # not the account that has no such clip
    asked = _asked(cfg)
    assert "Never call him humble" in asked["guidance"]
    assert asked["more_like"] == [{"ranges": [[0.0, 7.0]], "reason": "why good"}]
    assert sorted(asked["taken"]) == [[0.0, 7.0], [20.0, 27.0]]
    assert _lines(cfg, "amplify")[-1]["outcome"] == "released"


def test_new_picks_do_not_repeat_old_ranges(cfg):
    led = _answered(cfg, (1.0, 9.0), (40.0, 49.0), (18.0, 29.0))
    new = [m for m in led.moments_of("src_1") if m.state is MomentState.picked]
    assert [(m.start, m.end, m.affinities) for m in new] == [(40.0, 49.0, ["a"])]
    assert _lines(cfg, "amplify")[-1]["new"] == "1"


def test_more_clips_leave_the_others_in_use(cfg):
    before = Ledger.load(cfg)
    led = _answered(cfg, (40.0, 49.0))
    assert led.sources["src_1"].state is SourceState.picks_decided
    kept = before.moments_of("src_1")
    good = next(m for m in kept if m.id == "m_good")
    assert led.moments["m_good"] == good.model_copy(update={"asked_for_more": True})
    assert [led.moments[m.id] for m in kept if m is not good] == [m for m in kept if m is not good]
    assert led.clips == before.clips and led.posts == before.posts


@pytest.mark.parametrize("picks", [[], [(1.0, 9.0)]], ids=["nothing", "only what is a clip already"])
def test_a_video_that_gives_nothing_more_goes_back_to_its_clips(cfg, picks):
    before = Ledger.load(cfg)
    led = _answered(cfg, *picks)
    assert led.sources["src_1"].state is SourceState.moments_decided and led.clips == before.clips
    assert led.moments.keys() == before.moments.keys()
    assert _lines(cfg, "amplify")[-1]["new"] == "0"


def test_the_make_page_says_what_viewers_wanted(cfg):
    page = create_app(cfg).test_client().get("/run").get_data(as_text=True)
    assert "Viewers wanted these — 1" in page and "Find more clips" in page
    assert "About src_1" in page and "2 shares, better than 67% of the posts of a on instagram" in page


def test_the_button_makes_the_new_clip(cfg):
    cfg.host.programs["claude"] = Claude(editor((40.0, 49.0), hook="WAIT FOR IT", surface="a/instagram"))
    done = actions_run.release_reopens(cfg, source_ids=["src_1", "src_2"])
    assert (done.ok, done.error, done.detail["released"], done.ids) == (True, None, 1, ("src_1",))
    led = Ledger.load(cfg)
    (new,) = [m for m in led.moments_of("src_1") if m.start == 40.0]
    assert (new.state, new.hook) == (MomentState.clipped, "WAIT FOR IT")
    (clip,) = [c for c in led.clips.values() if c.parent_id == new.id]
    assert [(p.account, p.platform, p.state) for p in led.posts.values() if p.parent_id == clip.id] == [
        ("a", Platform.instagram, PostState.awaiting_approval)
    ]


def test_a_question_that_is_given_up_leaves_the_clips_alone(cfg):
    cfg.host.programs["claude"] = Claude(answer({"picks": "none"}))
    before = Ledger.load(cfg)
    actions_run.release_reopens(cfg, source_ids=["src_1"])
    for _ in range(2):  # a question is tried once in a pass
        actions_run.run_prepare(cfg)
    led = Ledger.load(cfg)
    assert "in 3 tries" in _lines(cfg, "amplify")[-1]["reason"]
    assert led.sources["src_1"].state is SourceState.moments_decided and led.clips == before.clips
