"""How a question is answered, and how it is given up (`responder`). Every test starts a `claude` on its FakeHost."""

import json
import subprocess

import pytest

from fanops.agentstep import attempts, latest_request_id, pending, read_response, request_path, write_request
from fanops.cli_run import cmd_run_pass
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    CaptionSet,
    Clip,
    ClipState,
    Moment,
    MomentDecision,
    MomentHookDecision,
    MomentState,
    Source,
    SourceState,
)
from fanops.pipeline import reconcile_source_progress, resume_source
from fanops.responder import LlmResponder
from fanops.studio import actions_run
from tests.claude_fakes import (
    LOGIN_REFUSAL,
    QUOTA_REFUSAL,
    RPM_REFUSAL,
    Claude,
    answer,
    expire,
    outcomes,
    result_line,
    stream,
)
from tests.conftest import on_zernio
from tests.fakes import FakeHost, video_tools

PICK = {"start": 1.0, "end": 4.0, "reason": "the bar lands"}
HOOK_KEY = "src_1.10.00-28.00"
CAPTION = {"surface": "a/instagram", "caption": "the drop", "language": "en"}


def _world(tmp_path, answers, **login):
    """A FanOps whose claude gives these `answers`."""
    claude = Claude(answers, **login)
    return Config(tmp_path, host=FakeHost(run={"claude": claude, **video_tools()})), claude


def _video(cfg, sid="src_1", state=SourceState.moments_requested):
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id=sid, source_path="/s.mp4", state=state, language="en"))


def _ask_picks(cfg, *keys):
    for key in keys or ("src_1",):
        write_request(cfg, kind="moments", key=key, payload={"duration": 10.0})


def _ask_hook(cfg, token="10.00-28.00"):
    """A picked moment that waits for its hook."""
    start, end = map(float, token.split("-"))
    with Ledger.transaction(cfg) as led:
        led.add_moment(
            Moment(
                id=f"m{token}",
                parent_id="src_1",
                content_token=token,
                start=start,
                end=end,
                reason="r",
                state=MomentState.picked,
            )
        )
    write_request(cfg, kind="moment_hooks", key=f"src_1.{token}", payload={"start": start, "end": end})


def _ask_caption(cfg):
    """A clip that waits for its one sentence."""
    with Ledger.transaction(cfg) as led:
        led.add_moment(
            Moment(
                id="m2", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
            )
        )
        led.add_clip(Clip(id="clip_1", parent_id="m2", path="/c.mp4", state=ClipState.captions_requested))
    surfaces = [{"surface": "a/instagram", "platform": "instagram"}]
    write_request(cfg, kind="captions", key="clip_1", payload={"surfaces": surfaces, "frames": []})


def test_an_answer_is_stored_under_its_question(tmp_path):
    """What claude says about the question itself does not count, and its text is cleaned before it is stored."""
    said = {"picks": [{**PICK, "reason": "punchline — then the beat drops"}], "request_id": "made up", "gave_up": "no"}
    cfg, _claude = _world(tmp_path, answer(said))
    _ask_picks(cfg)
    assert LlmResponder(cfg).answer_pending() == 1
    got = read_response(cfg, "moments", "src_1", MomentDecision)
    assert got is not None and got.gave_up is None
    assert got.request_id == latest_request_id(cfg, "moments", "src_1")
    assert "—" not in got.picks[0].reason and "punchline" in got.picks[0].reason
    assert pending(cfg, kind="moments") == []


@pytest.mark.parametrize(
    ("kind", "key", "said", "model"),
    [
        ("moments", "src_1", {"picks": []}, "opus"),
        ("moment_hooks", HOOK_KEY, {"hook": "the line you replay"}, "opus"),
        ("captions", "clip_1", {"items": []}, "sonnet"),
    ],
)
def test_claude_sees_the_pictures_and_is_asked_for_nothing_of_ours(tmp_path, kind, key, said, model):
    calls = []

    def claude(argv, input, **_):
        calls.append((argv, json.loads(input)["message"]["content"]))
        return answer(said)

    cfg, _claude = _world(tmp_path, claude)
    picture = tmp_path / "still.jpg"
    picture.write_bytes(b"JPG")
    write_request(cfg, kind=kind, key=key, payload={"start": 1.0, "end": 5.0, "frames": [str(picture)]})
    assert LlmResponder(cfg).answer_pending() == 1
    ((argv, content),) = calls
    assert [block["type"] for block in content] == ["image", "text"]
    assert argv[argv.index("--model") + 1] == model
    schema = json.loads(argv[argv.index("--json-schema") + 1])
    assert not {"request_id", "gave_up"} & set(schema["properties"])


def test_a_hook_question_names_the_hooks_that_the_video_has(tmp_path):
    cfg, claude = _world(tmp_path, [answer({"hook": "before he was anyone"}), answer({"hook": "nobody saw this"})])
    _video(cfg, state=SourceState.picks_decided)
    _ask_hook(cfg, "10.00-28.00")
    _ask_hook(cfg, "30.00-44.00")
    assert LlmResponder(cfg).answer_pending() == 2
    first, second = claude.asked
    assert "before he was anyone" not in first and "before he was anyone" in second


def test_a_question_asked_anew_drops_the_old_answer(tmp_path):
    def claude(argv, **_):
        write_request(
            cfg, kind="moments", key="src_1", payload={"duration": 99.0}
        )  # another pass, while this one waits
        return answer({"picks": [PICK]})

    cfg, _claude = _world(tmp_path, claude)
    _ask_picks(cfg)
    assert LlmResponder(cfg).answer_pending() == 0
    assert pending(cfg, kind="moments") == ["src_1"] and attempts(cfg, "moments", "src_1") == 0
    assert "stale" in outcomes(cfg, "responder")


def _fails(stderr):
    return lambda argv, **_: subprocess.CompletedProcess(argv, 1, stdout="", stderr=stderr)


def _too_slow(argv, timeout, **_):
    raise subprocess.TimeoutExpired(argv, timeout)


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ("not an answer", "LlmSchemaError"),
        (stream(result_line(text="prompt is too long", is_error=True)), "LlmContextLimitError"),
        (_fails("error: unknown option '--safe-mode'"), "LlmToolchainError"),
        (_fails("it broke"), "LlmError"),
        (_too_slow, "LlmTimeoutError"),
    ],
)
def test_a_run_without_an_answer_is_a_failed_try(tmp_path, said, why):
    cfg, claude = _world(tmp_path, said)
    _ask_picks(cfg)
    assert LlmResponder(cfg).answer_pending() == 0
    assert len(claude.asked) == 1 and attempts(cfg, "moments", "src_1") == 1
    assert pending(cfg, kind="moments") == ["src_1"]
    (line,) = [row for row in map(json.loads, cfg.log_path.read_text().splitlines()) if row["outcome"] == "try_failed"]
    assert (line["unit_id"], line["tries"]) == ("moments:src_1", "1") and line["err"].startswith(why)


def test_without_claude_the_try_fails(tmp_path):
    cfg = Config(tmp_path, host=FakeHost(run={"claude": None}))
    _ask_picks(cfg)
    assert LlmResponder(cfg).answer_pending() == 0 and attempts(cfg, "moments", "src_1") == 1


@pytest.mark.parametrize(
    ("ask", "kind", "said"),
    [
        (_ask_picks, "moments", answer({"picks": [{"start": 1.0, "end": 4.0}]})),  # no reason
        (_ask_picks, "moments", stream(result_line(text=f"Sure! {json.dumps({'picks': [PICK]})}"))),  # around prose
        (_ask_caption, "captions", answer({"items": []})),
        (_ask_caption, "captions", answer({"items": [{**CAPTION, "caption": "#only #tags"}]})),
        (_ask_caption, "captions", answer({"items": [{**CAPTION, "surface": "b/tiktok"}]})),
    ],
)
def test_an_answer_outside_the_schema_counts_as_a_try(tmp_path, ask, kind, said):
    cfg, _claude = _world(tmp_path, said)
    _video(cfg)
    ask(cfg)
    assert LlmResponder(cfg).answer_pending() == 0
    ((key,),) = [pending(cfg, kind=kind)]
    assert attempts(cfg, kind, key) == 1


@pytest.mark.parametrize(
    ("said", "login", "outcome"),
    [
        (QUOTA_REFUSAL, {}, "rate_limit"),
        (RPM_REFUSAL, {}, "rate_limit"),
        (LOGIN_REFUSAL, {}, "login_required"),
        (LOGIN_REFUSAL, {"loggedIn": False}, "login_required"),
    ],
)
def test_what_says_nothing_about_a_question_costs_it_no_try(tmp_path, said, login, outcome):
    """The first refusal holds every other question for the rest of the pass, and once it is over they are answered."""
    cfg, claude = _world(tmp_path, said, **login)
    _ask_picks(cfg, "src_1.a", "src_1.b")
    for _ in range(4):
        responder = LlmResponder(cfg)
        assert responder.answer_pending() == responder.answer_pending() == 0
        expire(cfg)
    assert outcomes(cfg, "responder") == [outcome] * 4
    assert [attempts(cfg, "moments", key) for key in ("src_1.a", "src_1.b")] == [0, 0]
    claude.answers, claude.login["loggedIn"] = {"a question to claude": answer({"picks": [PICK]})}, True
    assert LlmResponder(cfg).answer_pending() == 2


def test_a_question_that_failed_waits_for_the_next_pass(tmp_path):
    cfg, claude = _world(tmp_path, ["not an answer", answer({"picks": [PICK]})])
    _ask_picks(cfg)
    responder = LlmResponder(cfg)
    assert [responder.answer_pending() for _round in range(3)] == [0, 0, 0] and len(claude.asked) == 1
    assert LlmResponder(cfg).answer_pending() == 1
    assert attempts(cfg, "moments", "src_1") == 0


def test_one_failing_question_does_not_stop_the_others(tmp_path):
    cfg, _claude = _world(tmp_path, ["not an answer", answer({"picks": [PICK]})])
    _ask_picks(cfg, "src_1", "src_2")
    request_path(cfg, "moments", "src_0").write_text("{ torn")
    assert LlmResponder(cfg).answer_pending() == 1
    assert pending(cfg, kind="moments") == ["src_0", "src_1"]


def test_only_the_kinds_that_were_named_are_asked(tmp_path):
    cfg, claude = _world(tmp_path, answer({"items": [CAPTION]}))
    _video(cfg)
    _ask_picks(cfg)
    _ask_caption(cfg)
    assert LlmResponder(cfg).answer_pending(kinds=("captions",)) == 1
    assert len(claude.asked) == 1 and pending(cfg, kind="moments") == ["src_1"]


def test_a_question_is_given_up_once(tmp_path):
    """Three passes ask for the hook, and the clip goes on without one. No later pass opens the question again."""
    cfg, claude = _world(tmp_path, "not an answer")
    _video(cfg, state=SourceState.picks_decided)
    _ask_hook(cfg)
    for _tick in range(8):
        cmd_run_pass(cfg)
    assert len(claude.asked) == 3
    assert outcomes(cfg, "responder") == ["try_failed"] * 3 + ["gave_up"]
    led = Ledger.load(cfg)
    (moment,) = led.moments.values()
    assert moment.state is MomentState.decided and moment.hook is None
    assert led.sources["src_1"].state is SourceState.moments_decided
    given_up = read_response(cfg, "moment_hooks", HOOK_KEY, MomentHookDecision)
    assert given_up is not None and (given_up.gave_up or "").startswith("LlmSchemaError")


def test_a_pick_question_given_up_fails_its_video(tmp_path):
    """With it go the picks that the other accounts still wait for. What the video has already is still answered, and it
    stands until somebody takes it up again."""

    def claude(argv, input, **_):
        asked = json.loads(input)["message"]["content"][-1]["text"]
        if "ON-SCREEN TEXT HOOK" in asked:
            return answer({"hook": "wait for the drop"})
        return answer({"items": [CAPTION]}) if "You write captions" in asked else "not an answer"

    cfg, fake = _world(tmp_path, claude)
    _video(cfg)
    _ask_picks(cfg, "src_1.a", "src_1.b")
    _ask_hook(cfg)
    _ask_caption(cfg)
    for _ in range(3):
        LlmResponder(cfg).answer_pending()
    picks = [asked for asked in fake.asked if "choose the scenes" in asked]
    assert len(picks) == 5  # both, both, and the one that was given up
    assert not list(request_path(cfg, "moments", "src_1").parent.glob("moments__*"))
    hook = read_response(cfg, "moment_hooks", HOOK_KEY, MomentHookDecision)
    caption = read_response(cfg, "captions", "clip_1", CaptionSet)
    assert hook is not None and hook.hook == "wait for the drop"
    assert caption is not None and caption.items[0].caption == "the drop"
    with Ledger.transaction(cfg) as led:
        reconcile_source_progress(led, cfg)
    led = Ledger.load(cfg)
    video = led.sources["src_1"]
    assert (video.state, video.error_kind) == (SourceState.error, "refused")
    assert (video.error_reason or "").startswith("no usable answer to the pick question in 3 tries: LlmSchemaError")
    assert resume_source(led, "src_1") and led.sources["src_1"].error_reason is None


def test_a_question_is_given_up_when_the_ledger_is_free_again(tmp_path):
    cfg, _claude = _world(tmp_path, "not an answer")
    _video(cfg)
    _ask_picks(cfg)
    for _ in range(2):
        LlmResponder(cfg).answer_pending()
    second = Config(tmp_path, host=cfg.host)
    second.lock_wait_s = 0.1
    with Ledger.transaction(cfg):
        LlmResponder(second).answer_pending()
    assert outcomes(cfg, "responder")[-1] == "give_up_not_saved" and pending(cfg, kind="moments") == ["src_1"]
    LlmResponder(cfg).answer_pending()
    assert Ledger.load(cfg).sources["src_1"].state is SourceState.error and pending(cfg, kind="moments") == []


def test_an_answer_reaches_the_ledger(tmp_path):
    """One press on Make clips: the question lies in its file, `claude` is started with it, and what it says stands in the
    ledger. Only `claude` is not the real one."""
    cfg, claude = _world(tmp_path, answer({"hook": "the line you replay"}))
    on_zernio(cfg, "a/instagram", account_id="1")
    _video(cfg, state=SourceState.picks_decided)
    _ask_hook(cfg)
    actions_run.run_prepare(cfg)
    assert len(claude.asked) == 1 and "10.0" in claude.asked[0]
    assert pending(cfg, kind="moment_hooks") == []
    assert Ledger.load(cfg).moments["m10.00-28.00"].hook == "the line you replay"
