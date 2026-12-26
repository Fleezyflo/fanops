"""An installed job that launchd dropped is an alarm: for the pump, its keeper and the Studio alike."""

import pytest

from fanops import daemon, daemon_siblings, launchd
from fanops.config import Config
from fanops.studio.app import create_app
from tests.fakes import FakeMac


@pytest.fixture
def mac(tmp_path) -> FakeMac:
    return FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}))


def test_the_keeper_is_installed_loaded_or_an_alarm(mac):
    def keeper():
        (row,) = daemon_siblings.sibling_agents_status(mac.cfg)
        assert (row["label"], row["short"]) == (daemon.KEEPER_LABEL, "daemon keeper")
        assert row["poll_interval_s"] == daemon.KEEPER_POLL_INTERVAL_S
        return row["installed"], row["loaded"], row["alarm"], row["verdict"]

    assert keeper() == (False, False, False, "not installed")
    daemon.install(mac.cfg, interval=600)
    assert keeper() == (True, True, False, "loaded")
    del mac.jobs[daemon.KEEPER_LABEL]
    assert keeper() == (True, False, True, "installed but NOT loaded — should be running")


@pytest.mark.parametrize(
    ("label", "said"),
    [
        (daemon.KEEPER_LABEL, ("daemon keeper", "poll-timer", "NOT loaded")),
        (launchd.PUMP_LABEL, ("The pump is unloaded",)),
    ],
)
def test_the_studio_shows_the_dropped_job(mac, label, said):
    daemon.install(mac.cfg, interval=600)
    del mac.jobs[label]
    page = create_app(mac.cfg).test_client().get("/home/daemon-health").data.decode()
    assert all(word in page for word in said)
