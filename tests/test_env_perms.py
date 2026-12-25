# tests/test_env_perms.py — MOL-361: .env owner-only-at-rest floor on set_env_var write
from __future__ import annotations

import os
import sys

import pytest

from fanops import envfile
from fanops.config import Config


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file mode bits")
def test_set_env_var_floors_mode_to_owner_only(tmp_path):
    env = tmp_path / ".env"
    env.write_text("FANOPS_ARTIST_NAME=A\n")
    os.chmod(env, 0o644)  # simulate a loose pre-existing .env
    envfile.set_env_var(Config(tmp_path), "FANOPS_ARTIST_NAME", "B")
    assert os.stat(env).st_mode & 0o077 == 0  # no group/other access (0600)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file mode bits")
def test_set_env_var_creates_owner_only_env(tmp_path):
    env = tmp_path / ".env"
    envfile.set_env_var(Config(tmp_path), "ZERNIO_API_URL", "https://p.example.com")
    assert env.exists()
    assert os.stat(env).st_mode & 0o077 == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file mode bits")
def test_unset_env_var_floors_mode_to_owner_only(tmp_path):
    env = tmp_path / ".env"
    env.write_text("FANOPS_LIVE=1\nZERNIO_API_URL=https://p.example.com\n")
    os.chmod(env, 0o644)
    envfile.unset_env_var(Config(tmp_path), "FANOPS_LIVE")
    assert "FANOPS_LIVE" not in env.read_text()
    assert os.stat(env).st_mode & 0o077 == 0


def test_set_env_var_chmod_failure_still_persists(tmp_path, monkeypatch):
    """Best-effort chmod must not break persistence on a non-POSIX FS (ledger posture)."""
    env = tmp_path / ".env"
    real_chmod = os.chmod

    def flaky_chmod(path, mode):
        if str(path).endswith(".tmp"):
            raise OSError("chmod not supported")
        return real_chmod(path, mode)

    monkeypatch.setattr(os, "chmod", flaky_chmod)
    envfile.set_env_var(Config(tmp_path), "FANOPS_ARTIST_NAME", "B")
    assert "FANOPS_ARTIST_NAME=B" in env.read_text()
