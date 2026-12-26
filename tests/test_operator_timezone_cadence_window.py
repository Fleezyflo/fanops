"""The 2-3 hours between two posts of one account (`fanops.schedule`), and the hours in which an account posts
(`account_window`)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from itertools import pairwise

from fanops.accounts import account_window
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, Source
from fanops.timeutil import iso_z, parse_iso

FIXED_DT = datetime(2026, 6, 29, 12, 0, 0, tzinfo=UTC)
FIXED_ISO = iso_z(FIXED_DT)


# ────────────────────────────────────────────────────────────────────────────
# M2 — realistic per-account cadence (2-3h jittered)
# ────────────────────────────────────────────────────────────────────────────


def _seed_accounts(cfg: Config) -> None:
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "account_id": "ia", "platforms": ["instagram"], "status": "active"}]})
    )


def _seed_clip(led: Ledger) -> Clip:
    led.add_source(Source(id="src_1", source_path="/s.mp4", duration=10.0))
    led.add_moment(
        Moment(
            id="mom_1", parent_id="src_1", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped
        )
    )
    clip = Clip(id="clip_1", parent_id="mom_1", path="/clip_1_9x16.mp4", state=ClipState.captioned)
    clip.meta_captions = {"a/instagram": {"caption": "a"}}
    led.add_clip(clip)
    return clip


def _seed_queued_posts(led: Ledger, clip: Clip, *, n: int, base_iso: str) -> list[str]:
    ids: list[str] = []
    for k in range(n):
        pid = f"p_{k}"
        led.add_post(
            Post(
                id=pid,
                parent_id=clip.id,
                account="a",
                account_id="ia",
                platform=Platform.instagram,
                caption="c",
                state=PostState.queued,
                scheduled_time=base_iso,
                media_urls=["file:///clip_1_9x16.mp4"],
                public_url="https://www.instagram.com/p/ia/",
            )
        )
        ids.append(pid)
    return ids


def test_reschedule_cadence_2_to_3_hours_jittered(tmp_path):
    """A new spread spaces posts 2-3h apart: every consecutive gap >= 2h, <= 3h + jitter ceiling."""
    cfg = Config(tmp_path, env={})
    _seed_accounts(cfg)
    led = Ledger.load(cfg)
    clip = _seed_clip(led)
    yesterday_iso = iso_z(FIXED_DT - timedelta(days=1))
    n = 2
    _seed_queued_posts(led, clip, n=n, base_iso=yesterday_iso)
    led.save()

    from fanops.studio.actions_schedule import reschedule_bucket

    res = reschedule_bucket(cfg, now=FIXED_DT)
    assert res.ok is True and res.detail["rescheduled"] == n, f"expected {n} respread, got {res.detail}"
    reloaded = Ledger.load(cfg)
    dts = sorted(parse_iso(reloaded.posts[f"p_{k}"].scheduled_time) for k in range(n))
    gaps_min = [(b - a).total_seconds() / 60.0 for a, b in pairwise(dts)]
    assert all(g >= 120.0 for g in gaps_min), f"realistic cadence gap floor 2h violated: gaps_min={gaps_min}"
    # Same-day pairs only: overnight after the daily cap rolls is larger by design.
    same_day = [g for (a, b), g in zip(pairwise(dts), gaps_min, strict=True) if a.date() == b.date()]
    assert all(g <= 180.0 + 15.0 for g in same_day), (
        f"realistic cadence ceiling 3h+jitter violated: gaps_min={gaps_min}"
    )


# ────────────────────────────────────────────────────────────────────────────
# M7 — per-account daily window seam
# ────────────────────────────────────────────────────────────────────────────


def test_an_account_without_a_window_is_open_all_day(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg)
    assert account_window(cfg, "a") is None


def test_the_window_of_an_account_is_read_from_its_row(tmp_path):
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@a",
                        "account_id": "ia",
                        "platforms": ["instagram"],
                        "status": "active",
                        "daily_window": [9, 23],
                    }
                ]
            }
        )
    )
    win = account_window(cfg, "a")
    assert win == (9, 23), f"daily_window=[9,23] should read as (9, 23), got {win!r}"


def test_the_window_of_an_unknown_handle_is_open_all_day(tmp_path):
    """An unknown handle (typo / removed account) -> None, never raises: an analytics surface that names a handle the cadence engine doesn't recognise gets a
    24h-open answer, not a 500."""
    cfg = Config(root=tmp_path)
    _seed_accounts(cfg)
    assert account_window(cfg, "nope") is None
