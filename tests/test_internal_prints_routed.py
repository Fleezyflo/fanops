# tests/test_internal_prints_routed.py — two internal reports reach the structured log. Ruff's T20 refuses a print.
from __future__ import annotations

import json

from fanops.config import Config


def _log_records(cfg: Config) -> list[dict]:
    if not cfg.log_path.exists():
        return []
    return [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]


def test_hashtags_refresh_aborted_logs_structured(tmp_path, monkeypatch):
    from fanops.hashtag_refresh import cmd_hashtags_refresh

    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    cfg = Config(root=tmp_path)
    assert cmd_hashtags_refresh(cfg) == 2
    recs = _log_records(cfg)
    assert any(r["stage"] == "hashtags" and r["outcome"] == "refresh_aborted" and r["level"] == "error" for r in recs)


def test_ledger_cascade_unlink_failure_logs(tmp_path, monkeypatch):
    from fanops.ledger import Ledger
    from fanops.models import Clip, ClipState, Moment, Platform, Post, PostState, Source

    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s", source_path="/x"))
    led.add_moment(Moment(id="m", parent_id="s", content_token="A", start=0, end=2, reason="a"))
    f = tmp_path / "bad.mp4"
    f.write_bytes(b"x")
    led.add_clip(Clip(id="c", parent_id="m", path=str(f), state=ClipState.rendered))
    led.add_post(
        Post(
            id="p",
            parent_id="c",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.rejected,
            public_url="https://www.instagram.com/p/p/",
        )
    )
    monkeypatch.setattr("os.remove", lambda p: (_ for _ in ()).throw(OSError("perm denied")))
    led.reconcile_moments("s", {})
    led.save()  # M22: unlink + logging happen at post-commit drain
    recs = _log_records(cfg)
    assert any(r["stage"] == "ledger" and r["outcome"] == "cascade_unlink_failed" for r in recs)
