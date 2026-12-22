# tests/test_repost_live.py — `fanops repost`: "Post again" in bulk for one account's live posts, best lift first.
# A live post can't be retagged where it stands, so re-posting is how a shipped clip gets the right tags (the send
# path strips stored hashtags and appends tag_line's 3). A thin composer over repost_post: each re-post is born
# awaiting_approval and unscheduled, one per clip and platform, and a clip already waiting on the account is
# skipped inside the mint's own transaction, so a re-run mints nothing twice.
import json

import pytest

pytest.importorskip("flask")
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import LIFT_SCORE, Clip, ClipState, Fmt, Moment, Platform, Post, PostState, Source
from fanops.studio import actions_crosspost

_LIVE = (PostState.published, PostState.analyzed)


def _seed(cfg, posts):
    """posts: [(post_id, clip_id, account, platform, state, lift)] on one source and moment, one render per clip."""
    cdir = cfg.clips
    cdir.mkdir(parents=True, exist_ok=True)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path="/show.mp4", language="en"))
        led.add_moment(Moment(id="m1", parent_id="s1", content_token="0-7", start=0, end=7, reason="r"))
        for pid, clip, account, platform, state, lift in posts:
            if clip not in led.clips:
                (cdir / f"{clip}.mp4").write_bytes(b"V")
                led.add_clip(
                    Clip(
                        id=clip,
                        parent_id="m1",
                        path=str(cdir / f"{clip}.mp4"),
                        aspect=Fmt.r9x16,
                        state=ClipState.published,
                    )
                )
            led.add_post(
                Post(
                    id=pid,
                    parent_id=clip,
                    account=account,
                    account_id="0",
                    platform=platform,
                    caption="fire #old #tags",
                    state=state,
                    scheduled_time="2026-06-01T00:00:00Z",
                    public_url=(f"https://x/{pid}" if state in _LIVE else None),
                    metrics=({LIFT_SCORE: lift} if lift is not None else {}),
                )
            )


def _waiting(cfg, account):
    return [
        p for p in Ledger.load(cfg).posts.values() if p.account == account and p.state is PostState.awaiting_approval
    ]


def test_reposts_each_live_clip_once_best_lift_first_born_waiting(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(
        cfg,
        [
            ("p_low", "c1", "a0", Platform.instagram, PostState.analyzed, 0.5),
            ("p_high", "c2", "a0", Platform.instagram, PostState.analyzed, 3.0),
            ("p_high_again", "c2", "a0", Platform.instagram, PostState.analyzed, 0.1),  # an earlier re-post of c2
            ("p_unscored", "c3", "a0", Platform.instagram, PostState.published, None),
        ],
    )
    r = actions_crosspost.repost_live_posts(cfg, "a0")
    assert r.ok and r.detail["live"] == 4 and not r.detail["failed"]
    led = Ledger.load(cfg)
    minted = [led.posts[i] for i in r.detail["minted"]]
    assert [p.parent_id for p in minted] == ["c2", "c1", "c3"]  # best lift first, one per clip, unscored last
    assert all(p.state is PostState.awaiting_approval and p.scheduled_time is None for p in minted)
    assert all(p.account == "a0" and p.platform is Platform.instagram for p in minted)
    assert led.posts["p_low"].state is PostState.analyzed and led.posts["p_unscored"].state is PostState.published


def test_limit_takes_the_best_and_a_rerun_mints_nothing_twice(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(
        cfg,
        [
            ("p1", "c1", "a0", Platform.tiktok, PostState.analyzed, 1.0),
            ("p2", "c2", "a0", Platform.tiktok, PostState.analyzed, 2.0),
        ],
    )
    r1 = actions_crosspost.repost_live_posts(cfg, "a0", limit=1)
    assert [Ledger.load(cfg).posts[i].parent_id for i in r1.detail["minted"]] == ["c2"]
    r2 = actions_crosspost.repost_live_posts(cfg, "a0", limit=1)
    assert [Ledger.load(cfg).posts[i].parent_id for i in r2.detail["minted"]] == ["c1"]  # c2 is already waiting
    assert r2.detail["already_waiting"] == 1
    r3 = actions_crosspost.repost_live_posts(cfg, "a0")
    assert r3.ok and r3.detail["minted"] == [] and r3.detail["already_waiting"] == 2
    assert len(_waiting(cfg, "a0")) == 2


def test_dry_run_lists_in_order_and_mints_nothing(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(
        cfg,
        [
            ("p1", "c1", "a0", Platform.instagram, PostState.analyzed, 1.0),
            ("p2", "c2", "a0", Platform.instagram, PostState.analyzed, 2.0),
        ],
    )
    before = len(Ledger.load(cfg).posts)
    r = actions_crosspost.repost_live_posts(cfg, "a0", dry_run=True)
    assert r.ok and r.detail["would_repost"] == ["p2", "p1"] and "minted" not in r.detail
    assert len(Ledger.load(cfg).posts) == before


def test_only_this_accounts_live_posts_on_the_named_platform(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(
        cfg,
        [
            ("ig", "c1", "a0", Platform.instagram, PostState.analyzed, 1.0),
            ("tt", "c2", "a0", Platform.tiktok, PostState.analyzed, 1.0),
            ("other", "c3", "a1", Platform.tiktok, PostState.analyzed, 9.0),
            ("rej", "c4", "a0", Platform.tiktok, PostState.rejected, None),
            ("q", "c5", "a0", Platform.tiktok, PostState.queued, None),
        ],
    )
    r = actions_crosspost.repost_live_posts(cfg, "a0", platform="tiktok", dry_run=True)
    assert r.ok and r.detail["would_repost"] == ["tt"]


def test_nothing_live_and_bad_arguments_are_refused(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(
        cfg,
        [
            ("q", "c1", "a0", Platform.tiktok, PostState.queued, None),
            ("p1", "c2", "a1", Platform.tiktok, PostState.analyzed, 1.0),
        ],
    )
    assert not actions_crosspost.repost_live_posts(cfg, "a0").ok  # a0 has nothing live
    assert not actions_crosspost.repost_live_posts(cfg, "a1", limit=0).ok
    assert not actions_crosspost.repost_live_posts(cfg, "a1", platform="myspace").ok
    assert _waiting(cfg, "a0") == [] and _waiting(cfg, "a1") == []


def test_skip_if_waiting_is_checked_inside_the_mint_and_the_button_still_reposts_freely(tmp_path):
    cfg = Config(root=tmp_path)
    _seed(cfg, [("p1", "c1", "a0", Platform.instagram, PostState.analyzed, 1.0)])
    first = actions_crosspost.repost_post(cfg, "p1")
    assert first.ok and first.detail["post_id"]
    again = actions_crosspost.repost_post(cfg, "p1", skip_if_waiting=True)
    assert again.ok and again.detail["already_waiting"] and again.detail["post_id"] is None
    assert len(_waiting(cfg, "a0")) == 1
    assert actions_crosspost.repost_post(cfg, "p1").ok  # Studio's "Post again" is unchanged
    assert len(_waiting(cfg, "a0")) == 2


def test_cli_repost_prints_the_result(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfg = Config(root=tmp_path)
    _seed(cfg, [("p1", "c1", "a0", Platform.tiktok, PostState.analyzed, 1.0)])
    from fanops.cli import main

    assert main(["repost", "a0", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["would_repost"] == ["p1"]
    assert main(["repost", "a0", "--limit", "1"]) == 0
    assert len(json.loads(capsys.readouterr().out)["minted"]) == 1
    assert main(["repost", "nobody"]) == 2
