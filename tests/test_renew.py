"""The pump's step that cuts a waiting clip again when today's rules make another clip of its moment (`pipeline.renew_clips`).
What makes them another clip is the ffmpeg command: `test_clip.py::test_the_fingerprint_changes_with_any_argument`."""

import json
from datetime import timedelta
from pathlib import Path

import pytest
from tag_line_fakes import qualify

from fanops.clip import clip_id
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.ledger_sqlite import SqliteLedgerStore
from fanops.models import ClipState, MomentState, PostState, SourceState
from fanops.pipeline import make_clips, renew_clips
from fanops.post.run import publish_due
from fanops.stage_lock import stage_lock
from fanops.timeutil import iso_z
from tests.conftest import migrated, on_zernio, post_waits
from tests.fakes import FakeHost, video_tools
from tests.fixtures.ffmpeg_stderr import logged

SAID = {"a/instagram": {"caption": "He said it first."}}


def _mac(tmp_path, *pids, env=None, **post) -> Config:
    """Clips that wait in Review, whose file an earlier fanops cut."""
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0", **(env or {})}, host=FakeHost(run=video_tools()))
    on_zernio(cfg, "a/instagram", account_id="ig_1")
    for n, pid in enumerate(pids or ("p1",)):
        clip = {"meta_captions": SAID, "media_url": "https://h/old.mp4", "framing": "subject"}
        post_waits(cfg, pid, start=10.0 * n, clip=clip, **post)
    with Ledger.transaction(cfg) as led:
        led.set_source_state("src_1", SourceState.moments_decided)
    return cfg


def _cuts(cfg) -> list[str]:
    """The clips that ffmpeg cut, in this order."""
    ran = [argv for argv in cfg.host.ran if argv[0] == "ffmpeg" and argv[-1].endswith(".mp4")]
    return [Path(argv[-1]).name.split(".")[0] for argv in ran]


def _file(cfg, pid="p1") -> str:
    """The seconds of the clip's file: 7 for the earlier one, 7.000 for one of these tests."""
    return (cfg.clips / f"{clip_id(f'm_{pid}')}.mp4").read_text()


def test_a_waiting_clip_with_an_old_stamp_is_cut_again(tmp_path):
    cfg = _mac(tmp_path)
    before = Ledger.load(cfg)
    renew_clips(cfg)
    assert _cuts(cfg) == [clip_id("m_p1")] and _file(cfg) == "7.000"
    led, cid = Ledger.load(cfg), clip_id("m_p1")
    assert led.clips[cid] == before.clips[cid].model_copy(update={"framing": "whole", "media_url": None})
    assert (led.posts, led.moments) == (before.posts, before.moments)  # it still waits, with its captions
    [renewed], [pending] = logged(cfg, "renewed"), logged(cfg, "renew_pending")
    assert (renewed["unit_id"], renewed["before"], renewed["framing"]) == (cid, "subject", "whole")
    assert pending["clips"] == "1"
    renew_clips(cfg)
    assert len(_cuts(cfg)) == 1  # it is what the rules make of it


def test_one_clip_per_tick(tmp_path):
    """The one that Review shows first: the newest day, and in it the order of the video."""
    cfg = _mac(tmp_path, "p1", "p2", "p3")
    with Ledger.transaction(cfg) as led:
        led.posts["p3"].created_at = "2026-01-06T10:00:00Z"
    order = []
    for _ in range(4):
        cfg.host.ran.clear()
        renew_clips(cfg)
        order.append(_cuts(cfg))
    assert order == [[clip_id("m_p3")], [clip_id("m_p1")], [clip_id("m_p2")], []]


@pytest.mark.parametrize("state", [s for s in PostState if s is not PostState.awaiting_approval])
def test_an_approved_clip_is_never_touched(tmp_path, state):
    """Nor one whose post was sent, rejected or retired: whoever decided saw this file."""
    cfg = _mac(tmp_path, state=state, public_url="https://www.instagram.com/p/x/")
    renew_clips(cfg)
    assert cfg.host.ran == [] and _file(cfg) == "7" and logged(cfg, "renew_pending") == []


def test_a_clip_that_is_approved_while_it_is_cut_keeps_its_file(tmp_path):
    """Nobody waits for ffmpeg: the ledger is free while it cuts."""
    cfg = _mac(tmp_path, scheduled_time="2026-01-06T10:00:00Z")
    cut = cfg.host.programs["ffmpeg"]

    def ffmpeg(argv, **kw):
        with Ledger.transaction(cfg) as led:
            led.approve_post("p1")
        return cut(argv, **kw)

    cfg.host.programs["ffmpeg"] = ffmpeg
    renew_clips(cfg)
    assert len(_cuts(cfg)) == 1 and _file(cfg) == "7"
    clip = Ledger.load(cfg).clips[clip_id("m_p1")]
    assert (clip.framing, clip.media_url) == ("subject", "https://h/old.mp4")
    assert [p.name for p in cfg.clips.iterdir() if p.suffix == ".mp4"] == [f"{clip.id}.mp4"]


def test_a_clip_whose_video_is_gone_waits_for_it(tmp_path):
    cfg = _mac(tmp_path)
    (cfg.sources / "src_1.mp4").unlink()
    renew_clips(cfg)
    assert cfg.host.ran == [] and _file(cfg) == "7" and logged(cfg, "renew_pending") == []


def test_a_clip_that_another_process_is_cutting_is_tried_in_the_next_pass(tmp_path):
    cfg = _mac(tmp_path)
    with stage_lock(cfg, stage="render", key=clip_id("m_p1")):
        renew_clips(cfg)
    assert _cuts(cfg) == [] and [line["kind"] for line in logged(cfg, "render_deferred")] == ["busy"]
    renew_clips(cfg)
    assert _file(cfg) == "7.000"


def test_without_ffmpeg_nothing_is_given_up(tmp_path):
    cfg = _mac(tmp_path)
    tools = dict(cfg.host.programs)
    cfg.host.programs["ffmpeg"] = None
    for _ in range(4):
        renew_clips(cfg)
    assert [line["kind"] for line in logged(cfg, "render_deferred")] == ["toolchain"] * 4
    cfg.host.programs = tools
    renew_clips(cfg)
    assert _file(cfg) == "7.000"


def test_a_clip_that_cannot_be_cut_keeps_its_file_and_lets_the_next_have_its_turn(tmp_path):
    cfg = _mac(tmp_path, "p1", "p2")
    cut = cfg.host.programs["ffmpeg"]
    first = clip_id("m_p1")
    cfg.host.programs["ffmpeg"] = lambda argv, **kw: 1 if first in argv[-1] else cut(argv, **kw)
    for _ in range(5):
        renew_clips(cfg)
    assert _cuts(cfg) == [first] * 3 + [clip_id("m_p2")]
    assert (_file(cfg, "p1"), _file(cfg, "p2")) == ("7", "7.000")
    led = Ledger.load(cfg)
    assert (led.moments["m_p1"].state, led.moments["m_p1"].render_attempts) == (MomentState.clipped, 3)
    assert led.clips[first].state is ClipState.queued and led.posts["p1"].state is PostState.awaiting_approval
    assert [line["attempt"] for line in logged(cfg, "render_failed")] == ["1", "2", "3"]


def test_a_clip_without_its_hook_holds_its_approved_post(tmp_path, zernio):
    """Until December 2026 a clip could be cut without its hook, and a step of its own repaired it later. The migration makes
    it an error, and its moment is cut like any other."""
    now = FakeHost().now()
    due = iso_z(now - timedelta(minutes=1))
    said = "He said it first."
    cfg = _mac(tmp_path, env=zernio.env, state=PostState.queued, scheduled_time=due, post_type="post", caption=said)
    with Ledger.transaction(cfg) as led:
        led.moments["m_p1"] = led.moments["m_p1"].model_copy(update={"transcript_excerpt": said})
    raw = json.loads(json.dumps(SqliteLedgerStore(cfg).read_raw()))
    cid = clip_id("m_p1")
    raw["clips"][cid]["hook_burn_failed"] = True
    led = migrated(cfg, raw | {"schema_version": 20})
    qualify(cfg, led, led.posts["p1"], now=now)
    assert (led.clips[cid].state, led.clips[cid].error_reason) == (ClipState.error, "hook_not_burned")
    assert publish_due(cfg, now=iso_z(now))["hook_unburned"] == 1 and zernio.created == []
    assert Ledger.load(cfg).posts["p1"].error_reason == f"hook_unburned: {cid} (not cut yet)"
    make_clips(cfg, set())
    clip = Ledger.load(cfg).clips[cid]
    assert (clip.state, clip.error_reason, clip.meta_captions) == (ClipState.queued, None, SAID)
    assert "HOOK p1" in (cfg.clips / f"{cid}.ass").read_text()
    publish_due(cfg, now=iso_z(now + timedelta(seconds=30)))
    assert len(zernio.created) == 1
