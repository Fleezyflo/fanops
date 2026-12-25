# tests/test_pipeline_prewarm.py
"""Phase D: the slow subprocess stages (whisper / ffmpeg signals / ffmpeg render) must run OUTSIDE
the ledger lock. advance() ingests in a short transaction, warms the slow artifacts lock-free, then
commits state under the main transaction. A crash mid-render commits no partial clipped state."""

import json

from fanops.config import Config
from fanops.errors import LockBusyError
from fanops.ledger import Ledger
from fanops.models import Moment, MomentState, Source, SourceState
from fanops.pipeline import advance
from tests.fakes import FakeHost, video_tools

SETTINGS = {"FANOPS_HOOK_EDITOR": "off", "FANOPS_ISOLATE_VOCALS": "0"}


def _accts(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}]})
    )


def _seed_renderable(cfg):
    src = cfg.sources / "src_1.mp4"  # the render stage renders only a source file that is on disk
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"V")
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="src_1",
            source_path=str(src),
            width=1920,
            height=1080,
            duration=120.0,
            state=SourceState.moments_requested,
            meta={"transcribed": True},
            transcript=[],
        )
    )
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="t",
            start=10,
            end=28,
            reason="r",
            state=MomentState.decided,
            hook=None,
        )
    )
    led.save()


def test_render_subprocess_runs_with_no_ledger_lock_held(tmp_path):
    tools = video_tools()
    acquired = {"ok": False}

    other = Config(tmp_path)  # another process, which waits two seconds
    other.lock_wait_s = 2.0

    def ffmpeg(argv, **kw):
        if argv[-1].endswith(".part.mp4"):  # the render; frame grabs write .jpg
            try:
                with Ledger.transaction(other):
                    acquired["ok"] = True
            except LockBusyError:
                acquired["ok"] = False
        return tools["ffmpeg"](argv, **kw)

    host = FakeHost(run={**tools, "ffmpeg": ffmpeg})
    cfg = Config(tmp_path, host=host, env=SETTINGS)
    _accts(cfg)
    _seed_renderable(cfg)
    advance(cfg)
    assert acquired["ok"], "render ran while the ledger lock was held — Phase D starvation regression"


def test_crash_mid_render_commits_no_clipped_state(tmp_path):
    host = FakeHost(run={**video_tools(), "ffmpeg": 1})
    cfg = Config(tmp_path, env=SETTINGS, host=host)
    _accts(cfg)
    _seed_renderable(cfg)
    advance(cfg)
    assert "ffmpeg" in [argv[0] for argv in host.ran]
    saved = Ledger.load(cfg)
    assert saved.moments["mom_1"].state is MomentState.decided
    assert not any(c.state.value == "rendered" for c in saved.clips.values())
