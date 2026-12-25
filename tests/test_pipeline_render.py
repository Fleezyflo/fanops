"""What a pass renders: the real `advance` on a Mac that is a table."""

import json
import subprocess
from pathlib import Path

import pytest

from fanops.config import Config
from fanops.ids import child_id
from fanops.ledger import Ledger
from fanops.ledger_sqlite import SqliteLedgerStore
from fanops.models import ClipState, Moment, MomentState, Source, SourceState
from fanops.pipeline import advance
from fanops.stage_lock import stage_lock
from fanops.studio.app import create_app
from tests.conftest import on_zernio
from tests.fakes import FakeHost, video_tools
from tests.fixtures.ffmpeg_stderr import STDERR, assert_tail, logged

CID = child_id("clip", "mom_1", "9:16")


def _mac(tmp_path, *, env=None, **run) -> Config:
    """A Mac whose video tools work, but for those in `run`, and the account "a" on TikTok."""
    host = FakeHost(run={**video_tools(), **run})
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0", **(env or {})}, host=host)
    on_zernio(cfg, "a/tiktok")
    return cfg


def _one_decided_moment(cfg, **source):
    video = cfg.sources / "song.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"a video")
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_1",
                source_path=str(video),
                width=1920,
                height=1080,
                duration=60.0,
                state=SourceState.moments_decided,
                **source,
            )
        )
        led.add_moment(
            Moment(
                id="mom_1", parent_id="src_1", content_token="t", start=0, end=7, reason="r", state=MomentState.decided
            )
        )


def _moment(cfg) -> Moment:
    return Ledger.load(cfg).moments["mom_1"]


def test_a_busy_clip_waits_for_the_next_tick(tmp_path):
    cfg = _mac(tmp_path)
    _one_decided_moment(cfg)
    with stage_lock(cfg, stage="render", key=CID):  # another process is cutting it
        advance(cfg)
        advance(cfg)
    assert (_moment(cfg).state, _moment(cfg).render_attempts) == (MomentState.decided, 0)
    lines = logged(cfg, "render_deferred")
    assert [(r["unit_id"], r["kind"], r["level"]) for r in lines] == [(CID, "busy", "warning")] * 2
    assert cfg.host.ran == [] and sum(cfg.host.slept) < 1  # the pass holds the ledger here, so it does not wait
    advance(cfg)
    assert _moment(cfg).state is MomentState.clipped


@pytest.mark.parametrize("missing", ["ffmpeg", "ffprobe"])
def test_a_missing_program_costs_no_try(tmp_path, missing):
    cfg = _mac(tmp_path, **{missing: None})
    _one_decided_moment(cfg)
    for _ in range(4):
        advance(cfg)
    assert (_moment(cfg).state, _moment(cfg).render_attempts) == (MomentState.decided, 0)
    lines = logged(cfg, "render_deferred")
    assert [r["kind"] for r in lines] == ["toolchain"] * 4 and missing in lines[0]["reason"]
    cfg.host.programs |= video_tools()
    advance(cfg)
    assert _moment(cfg).state is MomentState.clipped


def test_three_failures_end_in_error(tmp_path):
    cfg = _mac(tmp_path, ffmpeg=subprocess.CompletedProcess([], 254, stdout="", stderr=STDERR))
    _one_decided_moment(cfg)
    tries = []
    for _ in range(5):  # the fourth pass and the fifth leave it alone
        advance(cfg)
        tries.append(_moment(cfg).render_attempts)
    assert tries == [1, 2, 3, 3, 3] and Ledger.load(cfg).clips == {}
    assert (_moment(cfg).state, _moment(cfg).error_reason) == (MomentState.error, "ffmpeg rc=254")
    failed = logged(cfg, "render_failed")
    assert [(r["unit_id"], r["attempt"]) for r in failed] == [(CID, "1"), (CID, "2"), (CID, "3")]
    assert_tail(failed[0], "ffmpeg rc=254")
    (given_up,) = logged(cfg, "render_given_up")
    assert (given_up["unit_id"], given_up["level"], given_up["reason"]) == (CID, "error", "ffmpeg rc=254")


def test_a_mistake_in_the_code_is_a_failed_try(tmp_path):
    """Otherwise it would be made in every pass, for ever."""
    cfg = _mac(tmp_path, ffmpeg=RuntimeError("nobody expects this"))
    _one_decided_moment(cfg)
    advance(cfg)
    assert _moment(cfg).render_attempts == 1
    assert [r["reason"] for r in logged(cfg, "render_failed")] == ["RuntimeError: nobody expects this"]


def test_a_clip_that_is_cut_forgets_its_failed_tries(tmp_path):
    works = video_tools()["ffmpeg"]
    cfg = _mac(tmp_path, ffmpeg=[1, 1, works])
    _one_decided_moment(cfg)
    for _ in range(3):
        advance(cfg)
    assert (_moment(cfg).state, _moment(cfg).render_attempts) == (MomentState.clipped, 0)


def test_try_again_cuts_what_was_given_up(tmp_path):
    cfg = _mac(tmp_path, ffmpeg=1)
    _one_decided_moment(cfg)
    studio = create_app(cfg).test_client()
    assert b"Try again" not in studio.get("/library").data
    for _ in range(3):
        advance(cfg)
    page = studio.post("/library/cut-again", data={"source_id": "another video"}).data.decode()
    assert "no clip of this video was given up" in page
    assert "1 clip could not be cut: ffmpeg rc=1" in page and "Try again" in page
    page = studio.post("/library/cut-again", data={"source_id": "src_1"}).data.decode()
    assert "✓ saved" in page and "Try again" not in page
    advance(cfg)
    moment = _moment(cfg)
    assert (moment.state, moment.render_attempts, moment.error_reason) == (MomentState.decided, 1, None)
    cfg.host.programs |= video_tools()
    advance(cfg)
    assert _moment(cfg).state is MomentState.clipped


def test_a_stray_lock_file_does_not_stop_a_render(tmp_path):
    cfg = _mac(tmp_path)
    _one_decided_moment(cfg)
    (cfg.control / "reframe.lock").write_text('{"pid": 1, "run_id": "rf_1"}')

    advance(cfg)

    led = Ledger.load(cfg)
    (clip,) = led.clips.values()
    assert Path(clip.path).read_text() == "7.000"  # what this ffmpeg writes for seven seconds
    assert clip.state is ClipState.captions_requested  # rendered, and one step further in the same pass
    assert led.moments["mom_1"].state is MomentState.clipped


def test_a_pass_has_no_structural_stage(tmp_path):
    """Three switches of formats that never made a clip may still stand in an `.env`. With them a pass goes through
    the same steps, suggests nothing, asks only for the caption, and cuts one clip."""
    cfg = _mac(tmp_path, env={"FANOPS_HOOK_ROUTER": "1", "FANOPS_IMPACT_CUT": "1", "FANOPS_INTRO_TEASE": "1"})
    _one_decided_moment(cfg, signal_peaks=[{"t": 5.0, "score": 0.9}])

    advance(cfg)

    said = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    assert [(e["stage"], e["outcome"]) for e in said if e["stage"] != "step"] == [
        ("publish", "not_live"),
        ("source", "hook_window_frames_empty"),
        ("captions", "request_refreshed"),
    ]
    assert [argv[0] for argv in cfg.host.ran] == ["ffmpeg", "ffprobe"] and len(Ledger.load(cfg).clips) == 1
    assert SqliteLedgerStore(cfg).read_raw()["stitch_plans"] == {}
    assert [p.name.split("__")[0] for p in (cfg.agent_io / "requests").iterdir()] == ["captions"]
