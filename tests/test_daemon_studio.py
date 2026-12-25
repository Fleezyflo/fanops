"""com.fanops.studio — KeepAlive launchd resident for the localhost Studio cockpit."""

from __future__ import annotations

import os
import plistlib
import subprocess

import pytest
import requests

from fanops import daemon
from fanops import daemon_studio as daemon_studio_mod
from fanops.config import Config
from tests.fakes import FakeHost, FakeMac


def _fake_launchctl(**spec):
    calls: list[list[str]] = []

    def run(cmd, *a, **k):
        calls.append(list(cmd))
        verb = cmd[1] if len(cmd) > 1 else ""
        if verb == "print" and len(cmd) > 2:
            key = cmd[2]
            rc, out = spec.get(key, spec.get("print", (0, "")))
        else:
            rc, out = spec.get(verb, (0, ""))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")

    run.calls = calls
    return run


def test_render_studio_plist_keepalive_resident(tmp_path):
    cfg = Config(root=tmp_path)
    pl = plistlib.loads(daemon_studio_mod.render_studio_plist(cfg).encode())
    assert pl["Label"] == daemon.STUDIO_LABEL
    assert pl["KeepAlive"] == {"SuccessfulExit": False}
    assert pl["RunAtLoad"] is True
    assert "StartInterval" not in pl
    assert pl["WorkingDirectory"] == str(tmp_path)
    assert pl["LSMultipleInstancesProhibited"] is True
    assert pl["ThrottleInterval"] == daemon._MIN_INTERVAL
    # MOL-728: `--managed` is part of the launch contract — an UNMANAGED foreground Studio is REFUSED
    # (cli.py) because it can serve stale code indefinitely, so the resident must carry the flag.
    assert pl["ProgramArguments"][-6:] == ["studio", "--managed", "--host", "127.0.0.1", "--port", "8787"]


def test_install_studio_bootstraps(tmp_path, monkeypatch):
    fake = _fake_launchctl(bootout=(1, ""), bootstrap=(0, ""))
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = fake
    uid = os.getuid()

    res = daemon_studio_mod.install_studio(cfg)

    pp = daemon.studio_plist_path(cfg)
    assert pp.exists()
    assert ["launchctl", "bootstrap", f"gui/{uid}", str(pp)] in fake.calls
    assert res["studio_loaded"] is True
    assert res["studio_plist"] == str(pp)
    assert res["host"] == "127.0.0.1"
    assert res["port"] == 8787


def test_install_studio_writes_the_rendered_plist_verbatim(tmp_path, monkeypatch):
    # MOL-728: the atomic writer must land the SAME bytes the direct write_text landed — plist contents unchanged.
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = _fake_launchctl(bootout=(1, ""), bootstrap=(0, ""))

    res = daemon_studio_mod.install_studio(cfg)

    # MOL-728: the plist now carries a per-install `generation` nonce, so re-rendering with no argument
    # can never reproduce it. Compare against the generation install_studio actually minted — that still
    # proves what this test is for: the atomic writer landed EXACTLY what render produced.
    pp = daemon.studio_plist_path(cfg)
    assert pp.read_text() == daemon_studio_mod.render_studio_plist(cfg, generation=res["generation"])
    assert plistlib.loads(pp.read_bytes())["Label"] == daemon.STUDIO_LABEL  # a real, parseable plist
    assert list(pp.parent.glob("*.tmp")) == []  # no temp residue on the happy path


def test_a_job_description_that_cannot_be_written_leaves_the_earlier_one_loaded(tmp_path):
    mac = FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}))
    daemon_studio_mod.install_studio(mac.cfg, port=9999)
    path = daemon.studio_plist_path(mac.cfg)
    prior, asked = path.read_bytes(), len(mac.ran)
    path.parent.chmod(0o555)
    try:
        with pytest.raises(PermissionError):
            daemon_studio_mod.install_studio(mac.cfg)
    finally:
        path.parent.chmod(0o755)
    assert path.read_bytes() == prior and list(path.parent.glob("*.tmp")) == []
    assert len(mac.ran) == asked  # launchctl was not called


def test_stop_studio_remove_unlinks_plist(tmp_path, monkeypatch):
    fake = _fake_launchctl(bootout=(0, ""), list=(1, ""))
    cfg = Config(root=tmp_path, env={"HOME": str(tmp_path)})
    cfg.host.platform = "darwin"
    cfg.host.run = fake
    pp = daemon.studio_plist_path(cfg)
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_text(daemon_studio_mod.render_studio_plist(cfg))

    res = daemon_studio_mod.stop_studio(cfg, remove=True)

    assert res["stopped"] is True
    assert res.get("removed") is True
    assert not pp.exists()


_ASKED = ("GET", "http://127.0.0.1:8787/_fingerprint")


def _answers(tmp_path, *said) -> Config:
    """A Studio that says this, one answer after the other. None is no answer."""
    replies = [requests.ConnectionError("refused") if s is None else (200, s) for s in said]
    return Config(tmp_path, env={"HOME": str(tmp_path)}, host=FakeHost(http={_ASKED: replies}))


@pytest.mark.parametrize(("at", "up"), [(3, True), (None, False)])
def test_the_new_studio_is_asked_until_it_answers(tmp_path, at, up):
    new = {"pid": 9, "generation": "gen-B", "sha": "sha-X"}
    cfg = _answers(tmp_path, *[new if n == at else None for n in range(1, 6)])
    ask = daemon_studio_mod._studio_port_answers_within
    assert ask(cfg, "127.0.0.1", 8787, expect_gen="gen-B", old_pid=4, tries=5) is up
    assert cfg.host.slept == [2.0] * ((at or 5) - 1)


@pytest.mark.parametrize(
    "said",
    [{"pid": 9, "sha": "sha-X"}, {"pid": 9, "generation": "gen-A"}, {"pid": 4, "generation": "gen-B"}],
    ids=["it names no start", "it is from an earlier start", "it is the old process"],
)
def test_another_studio_is_not_the_new_one(tmp_path, said):
    ask = daemon_studio_mod._studio_port_answers_within
    assert ask(_answers(tmp_path, said), "127.0.0.1", 8787, expect_gen="gen-B", old_pid=4, tries=1) is False


def test_studio_fingerprint_changed_only_when_the_resident_sha_differs(tmp_path):
    changed = daemon_studio_mod.studio_fingerprint_changed
    cfg = _answers(tmp_path, {"sha": "abc", "pid": 9}, {"sha": "def", "pid": 9}, None)
    assert changed(cfg, "abc") is False  # it is not installed, so it is not asked
    plist = daemon.studio_plist_path(cfg)
    plist.parent.mkdir(parents=True)
    plist.write_text("studio")
    assert [changed(cfg, "abc") for _ in range(3)] == [False, True, False]  # no answer is no change
    assert changed(cfg, None) is False


def test_install_studio_raises_on_non_darwin(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path)
    cfg.host.platform = "linux"
    with pytest.raises(RuntimeError, match="macOS"):
        daemon_studio_mod.install_studio(cfg)
