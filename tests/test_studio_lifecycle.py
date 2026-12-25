import json
import os
import plistlib

import pytest

from fanops import daemon_studio
from fanops.config import Config
from tests.fakes import FakeHttp, FakeMac


@pytest.fixture
def cfg(tmp_path):
    c = Config(root=tmp_path)
    c.reports.mkdir(parents=True, exist_ok=True)
    return c


def test_render_studio_plist_carries_generation(cfg):
    # MOL-728: Verify generation is injected into plist environment
    plist_str = daemon_studio.render_studio_plist(cfg, generation="test-gen-123")
    pl = plistlib.loads(plist_str.encode())
    assert pl["EnvironmentVariables"]["FANOPS_STUDIO_GENERATION"] == "test-gen-123"
    # Verify the launch command is --managed
    assert "studio" in pl["ProgramArguments"]
    assert "--managed" in pl["ProgramArguments"]
    assert "--install" not in pl["ProgramArguments"]


def test_an_installed_studio_is_the_one_that_was_just_started(tmp_path):
    """launchd accepts a job at once. With `wait` the command asks the port until the new process answers there."""
    mac = FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}))
    first = daemon_studio.install_studio(mac.cfg)
    assert first["studio_loaded"] is True and first["old_pid"] is None
    assert len(first["generation"]) == 32 and int(first["generation"], 16) >= 0
    assert first["generation"] in daemon_studio.studio_plist_path(mac.cfg).read_text()

    old = dict(mac.studio or {})
    second = daemon_studio.install_studio(mac.cfg, wait=True)
    assert second["studio_loaded"] is True and second["old_pid"] == old["pid"]
    assert second["generation"] != first["generation"]

    mac.http = FakeHttp({("GET", "http://127.0.0.1:8787/_fingerprint"): (200, old)})  # the old one kept the port
    assert daemon_studio.install_studio(mac.cfg, wait=True)["studio_loaded"] is False


def test_studio_app_fingerprint_payload(cfg):
    # MOL-728: GET /_fingerprint returns the resident's real pid/generation/sha
    from fanops.studio.app import create_app

    app = create_app(cfg)
    client = app.test_client()
    resp = client.get("/_fingerprint")
    assert resp.status_code == 200
    data = json.loads(resp.data)
    assert data["pid"] == os.getpid()
    assert "start_time" in data
    assert "sha" in data
    assert "generation" in data
