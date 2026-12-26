# tests/test_truth_surfaces.py — S10: Studio truth-surface reconciliation (Run idle label, Review picker progress).
import fcntl
import os

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Source, SourceState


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
    import re

    from fanops.pipeline_run import _lock_path, note_stage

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
