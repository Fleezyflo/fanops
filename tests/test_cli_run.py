"""One pass of the pump, `cli_run.cmd_run_pass`: every step has its turn, whatever became of the others."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from claude_fakes import Claude
from instagram_fakes import Meta
from tag_line_fakes import measure, name_tags, qualify

from fanops import cli_run
from fanops.agentstep import _attempts_path, pending, write_request
from fanops.commands.run import _tick
from fanops.config import Config
from fanops.hashtags import LIKES, load_measurements
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from fanops.pipeline_run import run_held, run_lease
from fanops.studio.actions_run import run_prepare
from fanops.timeutil import iso_z
from tests.conftest import on_zernio, run_cli
from tests.fakes import FakeHost

NAMES = "#a", "#b", "#c"
NONSENSE = 200, {"data": 5}  # no answer Zernio documents, so the code that reads it breaks
MAKES = {"make", "renew_clips"}


def _live(tmp_path, zernio, *, env=None, **host) -> Config:
    """Publishing is on, and the accounts "a" on TikTok and "i" on Instagram are connected at Zernio."""
    cfg = Config(tmp_path, env=zernio.env | (env or {}), host=FakeHost(**host))
    on_zernio(cfg, "a/tiktok", "i/instagram", account_id="z")
    return cfg


def _post(
    cfg, pid, channel="a/tiktok", *, state=PostState.queued, due=timedelta(minutes=-1), tags=None, **more
) -> None:
    """One post with its clip file, `due` from now. Nothing is left to make for it: a pass asks no question and runs no
    program."""
    account, platform = channel.split("/")
    file = cfg.clips / f"{pid}.mp4"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"clip of " + pid.encode())
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id=f"src_{pid}", source_path="/s.mp4", language="en", state=SourceState.moments_decided))
        led.add_moment(
            Moment(
                id=f"mom_{pid}",
                parent_id=f"src_{pid}",
                start=0,
                end=7,
                reason="r",
                state=MomentState.clipped,
                affinities=[account],
            )
        )
        captions = {channel: {"caption": "He said it first."}}
        led.add_clip(
            Clip(
                id=f"clip_{pid}", parent_id=f"mom_{pid}", path=str(file), state=ClipState.queued, meta_captions=captions
            )
        )
        led.add_post(
            Post(
                id=pid,
                parent_id=f"clip_{pid}",
                account=account,
                account_id="z",
                platform=Platform(platform),
                caption="He said it first.",
                state=state,
                created_at=iso_z(cfg.host.now()),
                scheduled_time=iso_z(cfg.host.now() + due),
                **more,
            )
        )
        if tags:
            name_tags(cfg, led, led.posts[pid], tags)
        else:
            qualify(cfg, led, led.posts[pid])


def _measured(cfg, pid) -> None:
    """A post that is out and whose numbers are due."""
    url = "https://www.tiktok.com/@a/video/1"
    _post(cfg, pid, state=PostState.published, submission_id="z7", public_url=url, metrics={"views": 300})


def _lines(cfg, **like) -> list[dict]:
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    return [r for r in rows if like.items() <= r.items()]


def _steps(cfg) -> dict[str, str]:
    """What became of every step of the pass, in their order."""
    rows = _lines(cfg, stage="step")
    assert len({r["unit_id"] for r in rows}) == len(rows)
    return {r["unit_id"]: r["outcome"] for r in rows}


@pytest.mark.parametrize("answer", [(500, {}), NONSENSE], ids=["refused", "nonsense"])
def test_a_failed_metric_pull_does_not_stop_the_tag_count(tmp_path, zernio, answer):
    now = datetime(2026, 1, 5, 12, tzinfo=UTC)
    meta = Meta(dict.fromkeys(NAMES, 50), now=now)
    cfg = _live(tmp_path, zernio, env=meta.env, http=meta.http, now=now)
    _measured(cfg, "out")
    _post(cfg, "waits", "i/instagram", state=PostState.awaiting_approval, due=timedelta(days=1), tags=NAMES)
    for name in NAMES:
        measure(cfg, "tiktok", name, 1.0)
    zernio.answers["GET /metrics/posts"] = answer
    cli_run.cmd_run_pass(cfg)
    assert "GET /metrics/posts" in zernio.asked
    counted = load_measurements(cfg)
    assert {name: counted[name][LIKES] for name in NAMES} == dict.fromkeys(NAMES, 50.0)


def test_an_expired_claude_login_does_not_stop_a_send(tmp_path, zernio):
    claude = Claude("no question is due", loggedIn=False, authMethod="none")
    cfg = _live(tmp_path, zernio, run={"claude": claude})
    _post(cfg, "p")
    assert run_cli(cfg, "run") == 0
    assert len(zernio.created) == 1 and claude.asked == []


def _question(cfg, sid) -> None:
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id=sid, source_path="/s.mp4", duration=30.0, state=SourceState.moments_requested))
    payload = {"source_id": sid, "duration": 30.0, "transcript": [], "signal_peaks": []}
    write_request(cfg, kind="moments", key=sid, payload=payload)


def test_a_login_that_bills_the_api_is_asked_nothing(tmp_path, capsys):
    claude = Claude("an answer", authMethod="api_key")
    cfg = Config(tmp_path, env={}, host=FakeHost(run={"claude": claude}))
    _question(cfg, "s")
    assert run_cli(cfg, "run") == 1  # the question waits
    assert claude.asked == [] and pending(cfg, kind="moments") == ["s"]
    assert "bills the Anthropic API" in capsys.readouterr().err


def test_an_unreadable_attempts_file_gives_up_one_question(tmp_path):
    claude = Claude("not an answer")
    cfg = Config(tmp_path, env={}, host=FakeHost(run={"claude": claude}))
    _question(cfg, "broken")
    _question(cfg, "whole")
    _attempts_path(cfg, "moments", "broken").write_text("{")
    assert run_cli(cfg, "run") == 1  # the other question still waits
    sources = Ledger.load(cfg).sources
    assert sources["broken"].state is SourceState.error
    assert sources["whole"].state is SourceState.moments_requested and pending(cfg, kind="moments") == ["whole"]
    (line,) = _lines(cfg, outcome="attempts_unreadable")
    assert line["unit_id"] == "moments:broken"
    assert len(claude.asked) == 2 and len(_lines(cfg, stage="heartbeat")) == 1


@pytest.mark.parametrize("door", ["the pump", "Make clips"])
def test_a_clip_that_fails_is_tried_once_in_a_pass(tmp_path, door):
    """A question that stays open keeps the pass answering and making, ten rounds long."""
    claude = Claude("not an answer")
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0"}, host=FakeHost(run={"claude": claude, "ffmpeg": 1}))
    on_zernio(cfg, "a/tiktok", account_id="z")
    _question(cfg, "asks")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"a video")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="cuts", source_path=str(video), duration=30.0, state=SourceState.moments_decided))
        led.add_moment(Moment(id="m", parent_id="cuts", start=0, end=7, reason="r", state=MomentState.decided))
    if door == "the pump":
        cli_run.cmd_run_pass(cfg)
    else:
        assert "still pending after 10 passes" in run_prepare(cfg).error
    assert Ledger.load(cfg).moments["m"].render_attempts == 1
    assert len(_lines(cfg, outcome="render_failed")) == 1


def test_a_pass_sends_first_and_logs_every_step(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    cli_run.cmd_run_pass(cfg)
    assert list(_steps(cfg)) == [
        "accounts",
        "ledger",
        "settle_accounts",
        "publish",
        "reconcile",
        "make",
        "renew_clips",
        "numbers",
        "name_video",
        "judge_names",
        "measure_instagram",
        "measure_others",
        "count_waiting",
        "account_numbers",
        "clean_up",
    ]
    assert set(_steps(cfg).values()) == {"ok"}


def test_run_starts_from_now(tmp_path, zernio):
    """What a pass writes is dated by the clock. `run` used to count from a day written into the code."""
    cfg = _live(tmp_path, zernio, now=datetime(2030, 1, 2, 12, tzinfo=UTC))
    captions = {surface: {"caption": "He said it first."} for surface in ("a/tiktok", "i/instagram")}
    file = cfg.clips / "c.mp4"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"a clip")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/s.mp4", language="en", state=SourceState.moments_decided))
        led.add_moment(
            Moment(id="m", parent_id="s", start=0, end=7, reason="r", state=MomentState.clipped, affinities=["a", "i"])
        )
        led.add_clip(Clip(id="c", parent_id="m", path=str(file), state=ClipState.captioned, meta_captions=captions))
    assert run_cli(cfg, "run") == 0
    led = Ledger.load(cfg)
    assert {p.created_at[:10] for p in led.posts.values()} == {"2030-01-02"} and len(led.posts) == 2
    assert '"2026-' not in json.dumps(led._to_doc(), default=str)


def test_a_failed_step_is_named_and_the_pass_is_not_complete(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    _measured(cfg, "out")
    zernio.answers["GET /metrics/posts"] = NONSENSE
    assert run_cli(cfg, "run") == 1
    (line,) = _lines(cfg, stage="step", outcome="failed")
    assert (line["unit_id"], line["level"]) == ("numbers", "error") and line["err"].startswith("TypeError: ")
    assert "learn_pass > " in line["at"] and line["at"].endswith("list_posts")
    assert _lines(cfg, stage="heartbeat") == []  # it says that a whole pass went through
    zernio.answers.clear()
    assert run_cli(cfg, "run") == 0
    assert len(_lines(cfg, stage="heartbeat")) == 1


def test_a_torn_accounts_file_stops_only_the_steps_that_need_it(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    cfg.accounts_path.write_text("{")
    status = cli_run.cmd_run_pass(cfg)
    steps = _steps(cfg)
    assert steps.pop("accounts") == "failed"
    waited = {name for name, outcome in steps.items() if outcome == "skipped"}
    assert waited == {"settle_accounts", "publish", "reconcile", "make", "numbers", "account_numbers"}
    assert {name for name, outcome in steps.items() if outcome == "ok"} == steps.keys() - waited
    assert {r["needs"] for r in _lines(cfg, outcome="skipped")} == {"accounts"}
    assert status["undone"].keys() == {"accounts", *waited}


def test_a_ledger_that_cannot_be_opened_is_one_error(tmp_path, zernio, capsys):
    cfg = _live(tmp_path, zernio)
    cfg.ledger_path.write_bytes(b"not a database" * 100)
    assert run_cli(cfg, "run") == 1
    said = capsys.readouterr().err
    assert "ledger.sqlite invalid" in said and "Traceback" not in said
    steps = _steps(cfg)
    assert [name for name, outcome in steps.items() if outcome == "failed"] == ["ledger"]
    assert [name for name, outcome in steps.items() if outcome == "ok"] == ["accounts"]
    assert _lines(cfg, stage="heartbeat") == []


def test_what_fails_around_a_pass_does_not_stop_its_sends(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    _post(cfg, "p")
    cfg.deps_health_path.mkdir(parents=True)  # the snapshot for the Studio cannot be written
    _tick(cfg)
    assert len(zernio.created) == 1
    failed = [r["unit_id"] for r in _lines(cfg, stage="step", outcome="failed")]
    assert failed == ["snapshots_before", "snapshots_after"]
    (beat,) = _lines(cfg, stage="heartbeat")
    assert beat["origin"] == "loop"


def test_an_answer_that_breaks_the_reader_does_not_stop_the_next_read(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    for n in "1", "2":
        _post(cfg, f"p{n}", state=PostState.needs_reconcile, submission_id=f"z{n}")
    zernio.answers["GET /posts/z1"] = 200, b"[" * 100_000
    cli_run.cmd_run_pass(cfg)
    assert {"GET /posts/z1", "GET /posts/z2"} <= set(zernio.asked)
    (line,) = _lines(cfg, outcome="poll_crashed")
    assert line["unit_id"] == "p1" and line["err"].startswith("RecursionError: ")
    assert _steps(cfg)["reconcile"] == "ok"


def test_a_pass_names_an_account_that_no_persona_tells_apart(tmp_path, zernio):
    cfg = _live(tmp_path, zernio)
    rows = json.loads(cfg.accounts_path.read_text())
    rows["accounts"][0]["persona"] = "Calm."
    cfg.accounts_path.write_text(json.dumps(rows))
    cli_run.cmd_run_pass(cfg)
    (line,) = _lines(cfg, outcome="differentiation_warn")
    assert line["err"].startswith("i: no persona linked")


def test_a_pass_sends_while_make_clips_is_working(tmp_path, zernio, capsys):
    cfg = _live(tmp_path, zernio)
    _post(cfg, "p")
    with run_lease(cfg):  # as the Studio holds it
        assert run_cli(cfg, "run") == 1
    assert len(zernio.created) == 1
    assert {name for name, outcome in _steps(cfg).items() if outcome == "skipped"} == MAKES
    assert "run busy" in capsys.readouterr().err


def test_the_keeper_waits_while_a_post_is_uploaded(tmp_path, zernio):
    """It restarts the pump for new code only while nobody holds the run (`daemon.ensure`)."""
    cfg = _live(tmp_path, zernio)
    _post(cfg, "p")
    held = []
    zernio.answers["POST /media/uploads"] = lambda: held.append(run_held(cfg)) or (500, {})
    cli_run.cmd_run_pass(cfg)
    assert held and all(held) and not run_held(cfg)


def test_a_pass_that_is_not_live_pulls_no_numbers(tmp_path, zernio):
    cfg = _live(tmp_path, zernio, env={"FANOPS_LIVE": "0"})
    _measured(cfg, "out")
    cli_run.cmd_run_pass(cfg)
    assert zernio.asked == [] or "GET /metrics/posts" not in zernio.asked
    assert _lines(cfg, stage="learn") == []
