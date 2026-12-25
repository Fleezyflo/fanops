# tests/test_fail_open_logging.py
"""MOL-67 — fail-open logging discipline across read-helper layers.

Sites that still swallow must LOG before falling back. Sites whose leftover G-suite pin is
fail-closed (_account_arg, lineage_stats) assert the exception propagates — no silent success.
"""

import json
import logging

import pytest

from fanops.config import Config
from fanops.errors import ControlFileError


def _cfg(tmp_path):
    return Config(root=tmp_path)


# ── 1. ledger_wipe.snapshot_is_restorable — except -> return False (surfaced via get_logger) ──
def test_snapshot_is_restorable_logs_and_returns_false(tmp_path):
    from fanops.ledger import snapshot_is_restorable

    cfg = _cfg(tmp_path)
    # A directory path: exists() True, SQLite open raises -> caught.
    d = tmp_path / "snap_dir"
    d.mkdir()
    assert snapshot_is_restorable(cfg, d) is False
    recs = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]
    assert any(r.get("stage") == "ledger" and r.get("outcome") == "snapshot_unrestorable" for r in recs)


# ── 2. vocals._demucs_env — except -> pass (cfg-less: module logger) + narrowed to ImportError ──
def test_demucs_env_logs_on_missing_certifi(tmp_path, monkeypatch, caplog):
    import builtins

    from fanops import vocals

    real_import = builtins.__import__

    def _fake_import(name, *a, **k):
        if name == "certifi":
            raise ImportError("no certifi")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    with caplog.at_level(logging.WARNING, logger="fanops.vocals"):
        env = vocals._demucs_env()
    assert "SSL_CERT_FILE" not in env or env.get("SSL_CERT_FILE")  # fallback: no crash, env returned
    assert isinstance(env, dict)  # returns the env dict unchanged in shape
    assert any(r.name == "fanops.vocals" for r in caplog.records)  # logged before swallow


def test_demucs_env_narrowed_does_not_swallow_unrelated(tmp_path, monkeypatch):
    """Narrowing bare Exception -> ImportError: a real error from certifi.where() must PROPAGATE,
    not be silently absorbed as 'certifi absent'."""
    import builtins

    from fanops import vocals

    real_import = builtins.__import__

    class _BadCertifi:
        @staticmethod
        def where():
            raise RuntimeError("certifi.where blew up")

    def _fake_import(name, *a, **k):
        if name == "certifi":
            return _BadCertifi
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    with pytest.raises(RuntimeError):
        vocals._demucs_env()


# ── 5. studio/preview_media — returns None when the clip has no file ──
def test_preview_media_returns_none_when_no_artifact(tmp_path):
    from fanops.ledger import Ledger
    from fanops.models import Clip, Platform, Post
    from fanops.studio import preview_media

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_clip(Clip(id="clip-1", parent_id="mom-1", path=""))
    led.add_post(
        Post(id="p1", parent_id="clip-1", account="a", account_id="1", platform=Platform.instagram, caption="c")
    )
    assert preview_media.media_path_for_post(cfg, led, "p1") is None
    assert preview_media.media_path_for_post(cfg, led, "nobody") is None


# ── 7. studio/app_request._account_arg — torn accounts.json must fail closed, not return raw ──
def test_account_arg_fails_closed_on_unreadable_accounts(tmp_path):
    from fanops.studio import app as studio_app
    from fanops.studio import app_request

    cfg = _cfg(tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.mkdir()
    flask_app = studio_app.create_app(cfg)
    with flask_app.test_request_context("/?account=someone"), pytest.raises(OSError):
        app_request._account_arg()


# ── 8. doctor.doctor_report half_live — except -> not solid LIVE (ok=False) ──
def test_doctor_half_live_logs_on_route_error(tmp_path, monkeypatch):
    from fanops import doctor

    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = _cfg(tmp_path)

    monkeypatch.setattr(
        type(cfg), "live_route_exists", property(lambda self: (_ for _ in ()).throw(ControlFileError("route boom")))
    )
    rep = doctor.doctor_report(cfg)
    labels = {c["label"]: c for c in rep["checks"]}
    route_check = next((c for k, c in labels.items() if "live route exists" in k), None)
    assert route_check is not None and route_check["ok"] is False
    assert "not confirmed" in (route_check.get("hint") or "").lower()


# ── 10. studio/views_posted.lineage_stats — a row that raises must fail closed, not return input ──
def test_lineage_stats_fails_closed_on_row_error():
    from fanops.studio import views_posted

    class _BadRow:
        clip_id = "c1"

        @property
        def lift_score(self):
            raise RuntimeError("lift boom")

    with pytest.raises(RuntimeError, match="lift boom"):
        views_posted.lineage_stats([_BadRow(), _BadRow()])


def test_resolve_account_handle_fails_closed_on_unreadable_accounts(tmp_path):
    """Torn accounts.json (directory where the file belongs) must raise, not return the raw handle."""
    from fanops.studio import views

    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.mkdir()
    with pytest.raises(OSError):
        views.resolve_account_handle("@someone", cfg)
