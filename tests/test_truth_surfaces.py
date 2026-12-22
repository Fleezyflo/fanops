# tests/test_truth_surfaces.py — S10: Studio truth-surface reconciliation (Run idle label, Review picker progress).
import fcntl
import json
import os
import pytest
from datetime import datetime, timedelta, timezone
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Source, SourceState, Moment, MomentState, Clip, ClipState, Post, PostState, Platform, Fmt

_ENV_KEYS = ("FANOPS_LIVE", "FANOPS_POSTER", "ZERNIO_API_KEY")
_ENV_BASELINE = {k: os.environ.get(k) for k in _ENV_KEYS}
NOW = datetime(2026, 6, 6, 12, 0, tzinfo=timezone.utc)


def _z(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@pytest.fixture(autouse=True)
def _restore_env():
    yield
    for k, v in _ENV_BASELINE.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def test_run_idle_shows_queued_not_in_progress(tmp_path):
    import re

    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/show.mp4", state=SourceState.catalogued))
    html = _client(cfg).get("/run").data.decode()
    assert re.search(r"<strong>1</strong> queued", html, re.I)
    assert not re.search(r"<strong>\d+</strong> in progress", html, re.I)


def test_run_active_shows_in_progress(tmp_path):
    import os
    import re
    from fanops.pipeline_run import note_stage, _lock_path

    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src-1", source_path="/v/show.mp4", state=SourceState.catalogued))
    lp = _lock_path(cfg)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        note_stage(cfg, "produce", "src-1")
        html = _client(cfg).get("/run").data.decode()
        assert "produce:src-1" in html
        assert re.search(r"<strong>\d+</strong> waiting", html, re.I)
        assert not re.search(r"<strong>\d+</strong> in progress", html, re.I)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _seed_two_account_picker(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
                    {"handle": "b", "account_id": "2", "platforms": ["instagram"], "status": "active"},
                ]
            }
        )
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    base = cfg.clips / "c.mp4"
    base.write_bytes(b"\x00\x00\x00\x18ftypmp42CLIP")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_1", source_path="/v/show.mp4", language="en"))
        for acct in ("a", "b"):
            tag = acct
            led.add_moment(
                Moment(
                    id=f"mom_{tag}",
                    parent_id="src_1",
                    content_token="0-7",
                    start=0,
                    end=7,
                    reason="r",
                    state=MomentState.clipped,
                )
            )
            led.add_clip(
                Clip(id=f"clip_{tag}", parent_id=f"mom_{tag}", path=str(base), aspect=Fmt.r9x16, state=ClipState.queued)
            )
            led.add_post(
                Post(
                    id=f"aw_{tag}",
                    parent_id=f"clip_{tag}",
                    account=acct,
                    account_id="1",
                    platform=Platform.instagram,
                    caption=f"await {acct}",
                    state=PostState.awaiting_approval,
                    scheduled_time=_z(NOW + timedelta(hours=3)),
                )
            )


def test_review_picker_progress_shows_real_totals(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_two_account_picker(cfg)
    html = _client(cfg).get("/review").data.decode()
    assert "review-switcher" in html
    assert "0 awaiting" not in html
    assert "2 awaiting" in html or "awaiting ·" in html
