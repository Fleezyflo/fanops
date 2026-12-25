"""When the work on a video goes on by itself, and when it waits for the operator (`Source.resumes`). Every test drives whole
passes on a Mac that is a table, with a `claude` that says what the test needs."""

import subprocess

import pytest

from fanops.agentstep import request_path, write_request
from fanops.cli_run import cmd_run_pass
from fanops.config import Config
from fanops.errors import StageBusyError, ToolchainMissingError
from fanops.ledger import Ledger
from fanops.models import MomentState, Source, SourceErrorKind, SourceState
from fanops.stage_lock import stage_lock
from fanops.studio import actions_run
from fanops.studio.app import create_app
from tests.claude_fakes import HOOK, PICKS, Claude, editor
from tests.conftest import on_zernio
from tests.fakes import FakeHost, video_tools
from tests.fixtures.ffmpeg_stderr import logged
from tests.fixtures.speech_segments import LOW_LOGPROB, talk_seg

LINES = [talk_seg("nobody saw this coming", start=0, end=6), talk_seg("they slept on me", start=14, end=22)]


def _world(tmp_path, *picks, **run) -> Config:
    """A Mac with its video tools and a claude that answers with these picks and without a hook."""
    env = {"FANOPS_SMART_FRAMING": "0", "FANOPS_ISOLATE_VOCALS": "0"}
    programs = {"claude": Claude(editor(*picks)), **video_tools(), **run}
    cfg = Config(tmp_path, env=env, host=FakeHost(run=programs))
    on_zernio(cfg, "a/tiktok")
    return cfg


def _asked(cfg, words) -> int:
    return sum(words in question for question in cfg.host.programs["claude"].asked)


def _video(cfg, uid="src_1", lines=LINES, **source) -> None:
    """A video that has its transcript."""
    path = cfg.sources / f"{uid}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("60")
    has = {"state": SourceState.transcribed, "transcript": lines, "meta": {"transcribed": True}, **source}
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(id=uid, source_path=str(path), duration=60, width=1920, height=1080, language="en", **has)
        )


def _source(cfg, uid="src_1") -> Source:
    return Ledger.load(cfg).sources[uid]


def _why(cfg, uid="src_1"):
    return _source(cfg, uid).state, _source(cfg, uid).error_kind


def test_refused_picks_are_not_asked_again(tmp_path):
    """Neither pick begins and ends where a line does. The log names both, the Library says why the video stopped, and only
    Try again asks once more."""
    cfg = _world(tmp_path, (14.4, 22), (14, 21.5))
    _video(cfg)
    for _ in range(10):
        cmd_run_pass(cfg)
    assert _asked(cfg, PICKS) == 1 and _why(cfg) == (SourceState.error, SourceErrorKind.refused)
    assert [(r["account"], r["window"], r["reason"]) for r in logged(cfg, "pick_refused")] == [
        ("a", "14.40-22.00", "start not a cue start"),
        ("a", "14.00-21.50", "end not a cue end"),
    ]
    reason = "no pick could be used: end not a cue end; start not a cue start"
    assert [(r["stage"], r["kind"], r["reason"]) for r in logged(cfg, "given_up")] == [("source", "refused", reason)]
    assert reason in create_app(cfg).test_client().get("/library").get_data(as_text=True)
    assert actions_run.resume_source_studio(cfg, "src_1").ok
    cmd_run_pass(cfg)
    assert _asked(cfg, PICKS) == 2


def test_a_video_without_speech_is_never_asked(tmp_path):
    cfg = _world(tmp_path, (14, 22))
    _video(cfg, lines=[LOW_LOGPROB])
    for _ in range(3):
        cmd_run_pass(cfg)
    assert _asked(cfg, PICKS) == 0 and _why(cfg) == (SourceState.error, SourceErrorKind.no_speech)
    assert len(logged(cfg, "given_up")) == 1


def test_an_empty_hook_is_final(tmp_path):
    """The clip goes out without a line on screen, and its card in Review says so."""
    cfg = _world(tmp_path, (14, 22))
    _video(cfg)
    for _ in range(3):
        cmd_run_pass(cfg)
    (moment,) = Ledger.load(cfg).moments.values()
    assert (moment.state, moment.hook) == (MomentState.clipped, None)
    assert _asked(cfg, HOOK) == 1
    assert "This clip has no line on screen" in create_app(cfg).test_client().get("/review").get_data(as_text=True)


def test_a_video_that_runs_out_of_time_is_tried_three_times(tmp_path):
    cfg = _world(tmp_path, (14, 22), ffmpeg=subprocess.TimeoutExpired("ffmpeg", 600))
    _video(cfg)
    for _ in range(5):
        cmd_run_pass(cfg)
    assert [(r["kind"], r["attempt"]) for r in logged(cfg, "stopped")] == [("timeout", "1"), ("timeout", "2")]
    assert [(r["kind"], r["attempt"]) for r in logged(cfg, "given_up")] == [("timeout", "3")]
    assert [r["resume_at"] for r in logged(cfg, "auto_resume")] == ["transcribed"] * 2
    cfg.host.programs |= video_tools()
    assert actions_run.resume_source_studio(cfg, "src_1").ok
    cmd_run_pass(cfg)
    assert _why(cfg) == (SourceState.moments_decided, None) and _source(cfg).attempts == 0


def test_a_video_that_another_process_transcribes_waits_for_the_next_pass(tmp_path):
    cfg = _world(tmp_path)
    _video(cfg, lines=None, state=SourceState.catalogued, meta={})
    with stage_lock(cfg, stage="transcribe", key="src_1"):
        cmd_run_pass(cfg)
    assert _why(cfg) == (SourceState.error, SourceErrorKind.busy) and _source(cfg).resumes
    assert logged(cfg, "stopped")[0]["reason"].startswith("StageBusyError: ")


def test_only_busy_and_timeout_go_on_by_themselves():
    stopped = {"id": "s", "source_path": "/s.mp4", "state": SourceState.error}
    assert {kind for kind in SourceErrorKind if Source(**stopped, error_kind=kind).resumes} == {"busy", "timeout"}
    assert not Source(**stopped, error_kind="timeout", attempts=3).resumes


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (StageBusyError("another process"), "busy"),
        (subprocess.TimeoutExpired("ffmpeg", 600), "timeout"),
        (ToolchainMissingError("no ffmpeg"), "toolchain"),
        (OSError(28, "No space left on device"), "toolchain"),
        (KeyError("peaks"), "bad_file"),
    ],
)
def test_an_error_says_what_kind_it_is(tmp_path, error, kind):
    led = Ledger(Config(tmp_path))
    led.add_source(Source(id="s", source_path="/s.mp4", state=SourceState.transcribed))
    led.source_failed(Config(tmp_path), "s", error)
    assert led.sources["s"].error_kind == kind
    assert led.sources["s"].error_reason == f"{type(error).__name__}: {error}"


def test_a_torn_question_stops_its_video_and_not_the_pass(tmp_path):
    """The process died while it wrote the file. The other video goes on, and Try again asks this one anew."""
    cfg = _world(tmp_path, (14, 22))
    _video(cfg, state=SourceState.moments_requested, signal_peaks=[])
    _video(cfg, "src_2")
    write_request(cfg, kind="moments", key="src_1.a", payload={"source_id": "src_1"})
    request_path(cfg, "moments", "src_1.a").write_text('{"request_id": "r1", "sou')
    cmd_run_pass(cfg)
    assert _why(cfg) == (SourceState.error, SourceErrorKind.bad_file)
    assert _source(cfg).error_reason == "corrupt gate request: moments/src_1.a"
    assert _source(cfg, "src_2").state is SourceState.moments_decided and _asked(cfg, PICKS) == 1
    cmd_run_pass(cfg)
    assert len(logged(cfg, "given_up")) == 1
    assert actions_run.resume_source_studio(cfg, "src_1").ok
    cmd_run_pass(cfg)
    assert _source(cfg).state is SourceState.moments_decided and _asked(cfg, PICKS) == 2
