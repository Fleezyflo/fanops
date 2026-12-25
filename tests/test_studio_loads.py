"""A page reads what it shows: a poll has the ledger's file count, and a whole page loads the rows once."""

import json
import sys
from contextlib import contextmanager

import pytest

pytest.importorskip("flask")

from flask import url_for

from fanops.clip import clip_id
from fanops.config import Config
from fanops.ledger_sqlite import SqliteLedgerStore
from fanops.studio.app import create_app
from tests.conftest import on_zernio, post_waits
from tests.fakes import FakeHost

IDS = {
    "source_id": "src_1",
    "post_id": "p",
    "clip_id": clip_id("m_p"),
    "name": "kf_001.jpg",
    "whash": "0a1b2c",
    "filename": "studio.css",
}


@pytest.fixture
def app(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost(run={"ffmpeg": 1}))
    on_zernio(cfg, "a/instagram")
    post_waits(cfg, "p")
    return create_app(cfg)


@contextmanager
def _loads():
    """Every time that this thread reads the rows of the ledger."""
    seen, reads = [], SqliteLedgerStore.read_raw.__code__

    def watch(frame, event, _arg):
        if event == "call" and frame.f_code is reads:
            seen.append(event)

    sys.setprofile(watch)
    try:
        yield seen
    finally:
        sys.setprofile(None)


@pytest.mark.parametrize("poll", ["/run/status", "/review/live?account=a", "/home/daemon-health"])
def test_the_status_poll_loads_no_ledger(app, poll):
    with _loads() as loads:
        assert app.test_client().get(poll).status_code == 200
    assert loads == []


def test_a_page_loads_the_ledger_once(app):
    loads = {}
    with app.test_request_context():
        routes = [r for r in app.url_map.iter_rules() if "GET" in (r.methods or ())]
        pages = {r.rule: url_for(r.endpoint, **{name: IDS[name] for name in r.arguments}) for r in routes}
    for route, page in pages.items():
        with _loads() as seen:
            app.test_client().get(page)
        loads[route] = len(seen)
    assert {route: n for route, n in loads.items() if n > 1} == {}
    assert {"/", "/run", "/review", "/schedule", "/posted", "/library"} <= {route for route, n in loads.items() if n}


def test_a_request_that_takes_longer_than_a_second_is_named(tmp_path):
    def slow(_words, **_):
        cfg.host.sleep(1.5)
        return 113

    cfg = Config(tmp_path, env={}, host=FakeHost(run={"launchctl": slow}))
    studio = create_app(cfg).test_client()
    studio.get("/run/status")
    studio.get("/home/daemon-health")
    lines = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    (line,) = [x for x in lines if x["outcome"] == "slow"]
    assert (line["level"], line["stage"], line["unit_id"], line["method"]) == (
        "warning",
        "studio",
        "/home/daemon-health",
        "GET",
    )
    assert float(line["seconds"]) >= 1.5
