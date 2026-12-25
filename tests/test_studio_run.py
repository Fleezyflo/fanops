"""The Make page: bring a video in by link, tick it, Make clips, and read what to do next."""

from pathlib import Path

import pytest

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source, SourceState
from fanops.studio import actions_run, views_run
from fanops.studio.app import create_app
from tests.fakes import FakeHost


def _page(cfg):
    return create_app(cfg).test_client().get("/run").get_data(as_text=True)


def _press(cfg, route, **form):
    answer = create_app(cfg).test_client().post(route, data=form)
    assert answer.status_code == 200
    return answer.get_data(as_text=True)


def _video(cfg, sid="s1", state=SourceState.pending, **fields):
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id=sid, source_path=f"/v/{sid}.mp4", state=state, **fields))


@pytest.fixture
def pulled(tmp_path, mocker):
    """A root where yt-dlp leaves one video. Another video lies in the inbox already."""

    def run(argv, **_):
        assert argv[0] == "yt-dlp"
        Path(argv[argv.index("-o") + 1]).with_name("pulled.mp4").write_bytes(b"PULLED")
        return mocker.Mock(returncode=0)

    mocker.patch("fanops.ingest.subprocess.run", side_effect=run)
    ffprobe = lambda argv, **_: "video\n" if "stream=codec_type" in argv else "1080\n1920\n5.0\n"  # noqa: E731
    cfg = Config(tmp_path, env={}, host=FakeHost(run={"ffprobe": ffprobe, "lsof": 1}))
    cfg.inbox.mkdir(parents=True)
    (cfg.inbox / "manual.mp4").write_bytes(b"MANUAL")
    return cfg


def test_a_link_brings_in_its_own_video_and_nothing_else(pulled):
    shown = _press(pulled, "/run/pull", url="https://example.com/v")
    (source,) = Ledger.load(pulled).sources.values()
    assert (source.state, source.source_origin, source.batch_id) == (SourceState.pending, "url", None)
    assert (pulled.inbox / "manual.mp4").exists()
    assert "Make clips — 1 file<" in shown and f'name="source_ids" value="{source.id}" checked' in shown


def test_a_link_must_be_one(tmp_path):
    assert "url must be http(s)://" in _press(Config(tmp_path, env={}), "/run/pull", url="not-a-url")


def test_make_clips_puts_the_ticked_videos_in_one_named_batch(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    _video(cfg, "s1")
    _video(cfg, "s2")
    form = _page(cfg)
    assert 'name="batch_name"' in form and 'name="source_ids" value="s1" checked' in form
    _press(cfg, "/run/prepare", source_ids=["s1"], batch_name="June launch", target_accounts=["a", "b"])
    led = Ledger.load(cfg)
    (batch,) = led.batches.values()
    assert (batch.name, batch.target_accounts) == ("June launch", ["a", "b"])
    assert led.sources["s1"].batch_id == batch.id and led.sources["s1"].state is not SourceState.pending
    assert led.sources["s2"].batch_id is None and led.sources["s2"].state is SourceState.pending


def test_make_clips_asks_first_while_publishing_is_on(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"})
    _video(cfg)
    assert "tick the confirm box" in _press(cfg, "/run/prepare", source_ids=["s1"])
    assert Ledger.load(cfg).sources["s1"].state is SourceState.pending


def test_the_counts_speak_of_moments_like_review_does(tmp_path):
    """One clip has a post on each account, so counting posts would say three where Review shows one."""
    cfg = Config(tmp_path, env={})
    _video(cfg, state=SourceState.catalogued)
    with Ledger.transaction(cfg) as led:
        window = {"content_token": "0-7", "start": 0, "end": 7, "reason": "r"}
        led.add_moment(Moment(id="m1", parent_id="s1", state=MomentState.clipped, **window))
        led.add_clip(Clip(id="c1", parent_id="m1", path="/c1.mp4", state=ClipState.queued))
        for i in range(3):
            on = {"account": f"a{i}", "account_id": str(i), "platform": Platform.instagram}
            waits = {
                "caption": "x",
                "state": PostState.awaiting_approval,
                "public_url": "https://www.instagram.com/p/c1/",
            }
            led.add_post(Post(id=f"p{i}", parent_id="c1", **on, **waits))
    status = views_run.pipeline_status(cfg)
    assert (status["sources"], status["awaiting"], status["backend"]) == (1, 1, "off")


@pytest.mark.parametrize(
    ("counts", "key", "label"),
    [
        ({}, "add", "Add a video to begin"),
        (
            {"sources_total": 3, "sources_recoverable": 1, "pending_unbound_count": 2},
            "recover",
            "1 source need attention",
        ),
        (
            {"sources_total": 3, "pending_unbound_count": 2, "held_pending": 1},
            "queue",
            "Make clips for 2 pending file(s)",
        ),
        ({"sources_total": 3, "held_pending": 1, "sources": 2}, "make", "Make clips for 1 queued file(s)"),
        ({"sources_total": 3, "sources": 2}, "prepare", "Run a pass"),
        ({"sources_total": 3}, "add", "Add more footage"),
    ],
)
def test_the_page_names_one_next_step(counts, key, label):
    none = dict.fromkeys(
        ("sources", "sources_total", "sources_recoverable", "pending_unbound_count", "held_pending"), 0
    )
    step = views_run.run_next_step({**none, **counts})
    assert (step["key"], step["label"]) == (key, label)


def test_a_failed_video_is_named_with_its_reason(tmp_path):
    cfg = Config(tmp_path, env={})
    _video(cfg, state=SourceState.error, error_reason="ffmpeg silencedetect timed out after 600.0 seconds")
    _video(cfg, "s2", state=SourceState.moments_empty)
    shown = _page(cfg)
    assert "2 sources need attention" in shown and 'href="/library/s1"' in shown and 'href="/library/s2"' in shown
    assert "ffmpeg silencedetect timed out after 600.0 seconds" in shown


def test_what_the_machine_asked_for_waits_for_a_press(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    parked = {"origin": "amplify", "guidance": "more like that", "requested_at": "2026-12-01T00:00:00Z"}
    said = {"start": 1, "end": 4, "text": "they slept on me", "avg_logprob": -0.2, "compression_ratio": 1.0}
    _video(cfg, state=SourceState.moments_decided, duration=30.0, transcript=[said], meta={"pending_reopen": parked})
    assert "Parked re-opens — 1" in _page(cfg)
    released = actions_run.release_reopens(cfg, source_ids=["s1", "gone"])
    assert released.detail["released"] == 1
    assert "pending_reopen" not in Ledger.load(cfg).sources["s1"].meta
    assert actions_run.release_reopens(cfg, source_ids=["s1"]).detail == {"released": 0}
