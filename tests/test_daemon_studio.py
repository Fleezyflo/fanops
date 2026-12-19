"""com.fanops.studio — KeepAlive launchd resident for the localhost Studio cockpit."""
from __future__ import annotations
import os, plistlib, subprocess

import pytest

from fanops.config import Config
from fanops import daemon
from fanops import daemon_studio as daemon_studio_mod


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
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    fake = _fake_launchctl(bootout=(1, ""), bootstrap=(0, ""))
    monkeypatch.setattr(daemon.subprocess, "run", fake)
    cfg = Config(root=tmp_path)
    uid = os.getuid()

    res = daemon_studio_mod.install_studio(cfg)

    pp = daemon.studio_plist_path()
    assert pp.exists()
    assert ["launchctl", "bootstrap", f"gui/{uid}", str(pp)] in fake.calls
    assert res["studio_loaded"] is True
    assert res["studio_plist"] == str(pp)
    assert res["host"] == "127.0.0.1"
    assert res["port"] == 8787


def test_install_studio_writes_the_rendered_plist_verbatim(tmp_path, monkeypatch):
    # MOL-728: the atomic writer must land the SAME bytes the direct write_text landed — plist contents unchanged.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    monkeypatch.setattr(daemon.subprocess, "run", _fake_launchctl(bootout=(1, ""), bootstrap=(0, "")))
    cfg = Config(root=tmp_path)

    res = daemon_studio_mod.install_studio(cfg)

    # MOL-728: the plist now carries a per-install `generation` nonce, so re-rendering with no argument
    # can never reproduce it. Compare against the generation install_studio actually minted — that still
    # proves what this test is for: the atomic writer landed EXACTLY what render produced.
    pp = daemon.studio_plist_path()
    assert pp.read_text() == daemon_studio_mod.render_studio_plist(cfg, generation=res["generation"])
    assert plistlib.loads(pp.read_bytes())["Label"] == daemon.STUDIO_LABEL   # a real, parseable plist
    assert list(pp.parent.glob("*.tmp")) == []                               # no temp residue on the happy path


def test_install_studio_replace_failure_keeps_prior_plist_and_skips_load(tmp_path, monkeypatch):
    # MOL-728: install_studio is fail-CLOSED. A replace failure must propagate, leave the PRIOR plist intact
    # (the direct write_text truncated it in place), drop the temp, and never reach the launchctl load step —
    # loading a half-written plist is exactly what the atomic swap exists to prevent.
    from fanops import controlio
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    fake = _fake_launchctl(bootout=(1, ""), bootstrap=(0, ""))
    monkeypatch.setattr(daemon.subprocess, "run", fake)
    cfg = Config(root=tmp_path)
    pp = daemon.studio_plist_path()
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_text(daemon_studio_mod.render_studio_plist(cfg, port=9999))     # a prior, DIFFERENT install
    prior = pp.read_bytes()
    real_replace = controlio.os.replace
    def boom(src, dst, *a, **k):
        if daemon.STUDIO_LABEL in str(dst): raise OSError("simulated interruption")
        return real_replace(src, dst, *a, **k)
    monkeypatch.setattr(controlio.os, "replace", boom)

    with pytest.raises(OSError, match="simulated interruption"):
        daemon_studio_mod.install_studio(cfg)
    monkeypatch.undo()

    assert pp.read_bytes() == prior                                           # prior plist survives byte-for-byte
    assert list(pp.parent.glob("*.tmp")) == []                                # temp cleaned up
    assert fake.calls == []                                                   # _load_plist (bootout/bootstrap) never ran


def test_stop_studio_remove_unlinks_plist(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    fake = _fake_launchctl(bootout=(0, ""), list=(1, ""))
    monkeypatch.setattr(daemon.subprocess, "run", fake)
    cfg = Config(root=tmp_path)
    pp = daemon.studio_plist_path()
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_text(daemon_studio_mod.render_studio_plist(cfg))

    res = daemon_studio_mod.stop_studio(cfg, remove=True)

    assert res["stopped"] is True
    assert res.get("removed") is True
    assert not pp.exists()


def _stub_poll(monkeypatch, fingerprints):
    """Port accepts; /_fingerprint yields `fingerprints` in order; sleep is a no-op that counts."""
    reads, sleeps = [], []
    seq = iter(fingerprints)
    monkeypatch.setattr(daemon_studio_mod, "_studio_port_answers", lambda *a, **k: True)
    monkeypatch.setattr(daemon_studio_mod, "_studio_get_fingerprint", lambda *a, **k: reads.append(1) or next(seq))
    monkeypatch.setattr(daemon.time, "sleep", lambda s: sleeps.append(s))
    return reads, sleeps


def test_studio_poll_expected_generation_never_answers_is_false(monkeypatch):
    reads, sleeps = _stub_poll(monkeypatch, [None] * 5)
    assert daemon_studio_mod._studio_port_answers_within(expect_gen="gen-B", tries=5, step=2.0) is False
    assert len(reads) == 5
    assert sleeps == [2.0] * 4


def test_studio_poll_expected_generation_answers_on_third_try(monkeypatch):
    fp = {"pid": 9, "generation": "gen-B", "sha": "sha-X"}
    reads, sleeps = _stub_poll(monkeypatch, [None, None, fp, fp, fp])
    assert daemon_studio_mod._studio_port_answers_within(expect_gen="gen-B", tries=5, step=2.0) is True
    assert len(reads) == 3
    assert sleeps == [2.0] * 2


def test_studio_fingerprint_changed_only_when_the_resident_sha_differs(tmp_path, monkeypatch):
    from fanops import daemon_studio
    monkeypatch.setenv("HOME", str(tmp_path))
    assert daemon_studio.studio_fingerprint_changed("abc") is False          # no plist: not a change

    plist = tmp_path / "Library" / "LaunchAgents" / f"{daemon.STUDIO_LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("studio")
    monkeypatch.setattr(daemon_studio, "_studio_get_fingerprint", lambda *a, **k: {"sha": "abc", "pid": 9})
    assert daemon_studio.studio_fingerprint_changed("abc") is False
    monkeypatch.setattr(daemon_studio, "_studio_get_fingerprint", lambda *a, **k: {"sha": "def", "pid": 9})
    assert daemon_studio.studio_fingerprint_changed("abc") is True
    monkeypatch.setattr(daemon_studio, "_studio_get_fingerprint", lambda *a, **k: None)
    assert daemon_studio.studio_fingerprint_changed("abc") is False          # unread is not a change
    assert daemon_studio.studio_fingerprint_changed(None) is False


def test_install_studio_raises_on_non_darwin(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "linux")
    cfg = Config(root=tmp_path)
    with pytest.raises(RuntimeError, match="macOS"):
        daemon_studio_mod.install_studio(cfg)
