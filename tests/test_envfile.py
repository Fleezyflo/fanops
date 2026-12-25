"""The writer of `.env`: it sets or removes one name and leaves every other line, which may hold a secret, as it is."""

from __future__ import annotations

import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fanops import controlio, envfile
from fanops.errors import LockBusyError
from fanops.ledger import _file_lock


def _fake_launchctl(**spec):
    calls: list[list[str]] = []

    def run(cmd, *a, **k):
        calls.append(list(cmd))
        verb = cmd[1] if len(cmd) > 1 else ""
        rc, out = spec.get(verb, (0, ""))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")

    run.calls = calls
    return run


# ── set_env_var (idempotent .env updater — still used by the Go-Live tab) ─────────────────────


def test_set_env_var_creates_file_when_absent(tmp_path):
    env = tmp_path / ".env"
    envfile.set_env_var(env, "FANOPS_ARTIST_NAME", "song")
    assert "FANOPS_ARTIST_NAME=song" in env.read_text()


def test_set_env_var_preserves_other_lines(tmp_path):
    # The .env holds secrets (ZERNIO_API_KEY etc.) — setting one key must NEVER drop the others.
    env = tmp_path / ".env"
    env.write_text("ZERNIO_API_KEY=s3cret\nFANOPS_SUBTITLE_FONT=Arial\n")
    envfile.set_env_var(env, "FANOPS_ARTIST_NAME", "song")
    body = env.read_text()
    assert "ZERNIO_API_KEY=s3cret" in body
    assert "FANOPS_SUBTITLE_FONT=Arial" in body
    assert "FANOPS_ARTIST_NAME=song" in body


def test_set_unset_env_var_sequential_preserves_other_lines(tmp_path):
    # flock around read-modify-replace must not change the atomic line-preserving contract.
    env = tmp_path / ".env"
    env.write_text("ZERNIO_API_KEY=s3cret\nFANOPS_SUBTITLE_FONT=Arial\n# keep me\n")
    envfile.set_env_var(env, "FANOPS_LLM_MODEL", "opus")
    envfile.set_env_var(env, "FANOPS_ARTIST_NAME", "tight")
    envfile.unset_env_var(env, "FANOPS_LLM_MODEL")
    body = env.read_text()
    assert "ZERNIO_API_KEY=s3cret" in body
    assert "FANOPS_SUBTITLE_FONT=Arial" in body
    assert "# keep me" in body
    assert "FANOPS_ARTIST_NAME=tight" in body
    assert "FANOPS_LLM_MODEL" not in body
    assert not (tmp_path / ".env.tmp").exists()


def test_set_unset_env_var_lock_busy_raises_oserror(tmp_path, monkeypatch):
    # golive._dual_write catches OSError, not LockBusyError. A timeout must stay on that channel.
    import pytest

    from fanops.errors import LockBusyError

    class _Busy:
        def __enter__(self):
            raise LockBusyError("ledger lock busy > 30.0s")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(envfile, "_file_lock", lambda *a, **k: _Busy())
    env = tmp_path / ".env"
    env.write_text("ZERNIO_API_KEY=s3cret\n")
    with pytest.raises(OSError, match="lock busy"):
        envfile.set_env_var(env, "FANOPS_ARTIST_NAME", "song")
    assert env.read_text() == "ZERNIO_API_KEY=s3cret\n"
    with pytest.raises(OSError, match="lock busy"):
        envfile.unset_env_var(env, "ZERNIO_API_KEY")
    assert env.read_text() == "ZERNIO_API_KEY=s3cret\n"


def test_set_env_var_updates_in_place_no_duplicate(tmp_path):
    env = tmp_path / ".env"
    env.write_text("FANOPS_ARTIST_NAME=talk\n")
    envfile.set_env_var(env, "FANOPS_ARTIST_NAME", "song")
    body = env.read_text()
    assert "FANOPS_ARTIST_NAME=song" in body
    assert "cursor" not in body
    assert body.count("FANOPS_ARTIST_NAME") == 1  # updated in place, not appended


def test_set_env_var_updates_export_prefixed_line(tmp_path):
    # python-dotenv accepts `export KEY=value`; updating must match it in place (keeping the export
    # prefix) instead of appending a confusing duplicate that shadows it.
    env = tmp_path / ".env"
    env.write_text("export FANOPS_ARTIST_NAME=talk\n")
    envfile.set_env_var(env, "FANOPS_ARTIST_NAME", "song")
    body = env.read_text()
    assert "export FANOPS_ARTIST_NAME=song" in body
    assert body.count("FANOPS_ARTIST_NAME") == 1  # one line, updated — not a duplicate
    assert "cursor" not in body


def test_set_env_var_rejects_newline_in_value(tmp_path):
    # A value with an embedded newline would inject an arbitrary KEY=VALUE line into .env (could
    # silently overwrite ZERNIO_API_KEY/BLOTATO_API_KEY). Reject it; leave the file untouched.
    import pytest

    env = tmp_path / ".env"
    env.write_text("BLOTATO_API_KEY=keep\n")
    with pytest.raises(ValueError):
        envfile.set_env_var(env, "ZERNIO_API_KEY", "good\nBLOTATO_API_KEY=hijacked")
    body = env.read_text()
    assert "hijacked" not in body and "BLOTATO_API_KEY=keep" in body  # no partial write


def test_set_env_var_is_atomic_no_tmp_leftover(tmp_path):
    # Written via temp + os.replace so a crash mid-write never truncates the secrets-bearing .env.
    env = tmp_path / ".env"
    envfile.set_env_var(env, "ZERNIO_API_URL", "https://p.example.com")
    assert env.read_text().strip().endswith("https://p.example.com")
    assert list(tmp_path.glob("*.tmp")) == []  # temp file cleaned up


def test_set_env_var_handles_spaces_and_skips_comment(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# FANOPS_ARTIST_NAME=commented\nFANOPS_ARTIST_NAME = talk\n")
    envfile.set_env_var(env, "FANOPS_ARTIST_NAME", "song")
    body = env.read_text()
    assert "# FANOPS_ARTIST_NAME=commented" in body  # comment preserved, not treated as the key
    assert "FANOPS_ARTIST_NAME=song" in body
    assert "= talk" not in body  # the real (spaced) assignment was updated


def test_env_rewrite_keeps_keys_written_while_lock_held(tmp_path):
    # A lock only around os.replace, or a read taken before the lock, drops THIRD.
    env = tmp_path / ".env"
    env.write_text("KEEP=1\n")
    lock_path = env.with_name(env.name + ".lock")

    def blocked(fn, mutate=None):
        entered = threading.Event()

        def run():
            entered.set()
            fn()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with _file_lock(lock_path):
                call = pool.submit(run)
                assert entered.wait(2.0)  # the call has started
                with pytest.raises(TimeoutError):
                    call.result(timeout=1.0)  # and has not returned while the lock is held
                if mutate is not None:
                    mutate()
            call.result(timeout=5)

    blocked(
        lambda: envfile.set_env_var(env, "OTHER", "2"),
        mutate=lambda: env.write_text("KEEP=1\nTHIRD=3\n"),
    )
    body = env.read_text()
    assert "KEEP=1" in body and "THIRD=3" in body and "OTHER=2" in body

    blocked(lambda: envfile.unset_env_var(env, "OTHER"))
    body = env.read_text()
    assert "OTHER" not in body
    assert "KEEP=1" in body and "THIRD=3" in body


def test_env_rewrite_writes_via_write_text_atomic_inside_lock(tmp_path, monkeypatch):
    # A fixed `.env.tmp` shared by every writer is replaced by controlio's unique temp, and the
    # write happens while `<name>.lock` is still held (a probe on a second fd must find it busy).
    env = tmp_path / ".env"
    env.write_text("KEEP=1\n")
    lock_path = env.with_name(env.name + ".lock")
    calls: list[Path] = []

    def spy(p, text, **kw):
        with pytest.raises(LockBusyError), _file_lock(lock_path, timeout=0):
            pass
        calls.append(p)
        controlio.write_text_atomic(p, text, **kw)

    monkeypatch.setattr(envfile, "write_text_atomic", spy)
    envfile.set_env_var(env, "OTHER", "2")
    envfile.unset_env_var(env, "OTHER")
    assert calls == [env, env]
    assert env.read_text() == "KEEP=1\n"
    assert (env.stat().st_mode & 0o777) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []
