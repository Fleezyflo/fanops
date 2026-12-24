"""Home when one of the things it shows cannot be read."""

import json

import pytest

pytest.importorskip("flask")

from fanops.config import Config
from fanops.studio.app import create_app


def test_home_opens_when_one_number_cannot_be_read(tmp_path):
    """The run lock says whether a pass is going on. Unreadable, it cost Home its daemon line and Make its whole page."""
    cfg = Config(tmp_path, env={})
    row = {"handle": "a", "account_id": "1", "platforms": ["instagram"], "status": "active"}
    cfg.control.mkdir(parents=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": [row]}))
    (cfg.control / ".run.lock").mkdir()  # a folder where the file belongs
    client = create_app(cfg).test_client()
    assert client.get("/").status_code == 200
    daemon = client.get("/home/daemon-health")
    assert daemon.status_code == 200
    assert "Daemon health unknown — the run lock cannot be read" in daemon.text
    make = client.get("/run")
    assert make.status_code == 200 and "run=unknown" in make.text
    assert "the run lock cannot be read" in cfg.log_path.read_text()
