# tests/test_validation_gate.py — Phase 2: the OFF-until-proven gate. learning_validated(cfg) is
# True once cutover.json metrics_confirmed is set — auto-stamped on the first live
# shape-proven analyzed metric (track._auto_validate_metrics_shape).
import json

import pytest

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Platform, Post, PostState
from fanops.post.metrics.youtube_read import _STATS
from fanops.post.metrics.zernio_read import _ZERNIO_LABEL_MAP
from fanops.track import _PLATFORM_METRICS, _missing_high_weight, _shape_proves_learning, pull_metrics, record_metrics
from fanops.track import _shape_proves_learning as _P
from fanops.validation_gate import learning_validated


def _write_state(cfg, state: dict) -> None:
    cfg.cutover_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.cutover_path.write_text(json.dumps(state))


def test_unvalidated_without_cutover_file(tmp_path):
    assert learning_validated(Config(root=tmp_path)) is False


@pytest.mark.parametrize(
    ("state", "validated"),
    [
        pytest.param({"metrics_confirmed": True}, True, id="validated_after_metrics_confirmed"),
        # a legacy stamp without metrics confirmed
        pytest.param({"submission_id": "s1"}, False, id="unvalidated_when_only_posted_not_metrics"),
    ],
)
def test_only_confirmed_metrics_validate_learning(tmp_path, state, validated):
    cfg = Config(root=tmp_path)
    _write_state(cfg, state)
    assert learning_validated(cfg) is validated


def test_unvalidated_on_corrupt_cutover(tmp_path):
    cfg = Config(root=tmp_path)
    cfg.cutover_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.cutover_path.write_text("{not json")
    assert learning_validated(cfg) is False


def test_degraded_live_metrics_do_not_auto_validate_learning(tmp_path, monkeypatch):
    # Missing saves + lift_degraded is an unproven shape. Live pull_metrics of that row must NOT
    # stamp metrics_confirmed (learning stays frozen until a full primary set lands).
    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            submission_id="sub1",
            public_url="https://x",
        )
    )
    assert learning_validated(cfg) is False
    row = {"shares": 30, "reach": 50000, "likes": 200}  # no saves — a degraded row
    pull_metrics(led, cfg, list_posts=lambda w: [{"postSubmissionId": "sub1", "metrics": row}])
    m = led.posts["p1"].metrics
    assert m.get("lift_degraded") is True
    assert _shape_proves_learning(m, platform=Platform.instagram) is False
    assert learning_validated(cfg) is False


def test_shape_proves_learning_degraded_row_does_not_prove():
    # A degraded row (missing saves, lift_degraded) does not prove — not with the default
    # gate, not with require_ig_retention, not as a platform-less row.
    m = {
        "lift_score": 1.0,
        "lift_degraded": True,
        "lift_missing_keys": ["retention", "saves"],
        "shares": 30,
        "reach": 50000,
        "likes": 200,
    }
    assert _shape_proves_learning(m) is False
    assert _shape_proves_learning(m, require_ig_retention=True) is False
    assert _shape_proves_learning(m, platform=Platform.instagram) is False
    assert _shape_proves_learning(m, platform=Platform.instagram, require_ig_retention=True) is False


def test_shape_proves_learning_rejects_reach_only_noise():
    assert _shape_proves_learning({"lift_score": 1.0, "likes": 3, "reach": 1000}) is False


def test_shape_proves_learning_rejects_present_but_null_primary():
    assert (
        _shape_proves_learning({"lift_score": 1.0, "saves": None, "shares": 12, "retention": 0.7, "reach": 1000})
        is False
    )


def test_likes_only_live_metrics_do_not_unfreeze(tmp_path, monkeypatch):
    # Likes-only is noise, not a proven shape. A live pull of that row must not stamp
    # metrics_confirmed (one freeze flag, still frozen).
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    monkeypatch.delenv("BLOTATO_API_KEY", raising=False)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="p1",
            parent_id="c1",
            account="a",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            submission_id="zp1",
            public_url="https://x",
        )
    )
    likes_only = {"likes": 5}
    assert _shape_proves_learning({**likes_only, "lift_score": 1.0}) is False
    rows = [{"postSubmissionId": "zp1", "metrics": likes_only, "_raw_labels": ["likes"]}]
    pull_metrics(led, cfg, list_posts=lambda w: rows)
    assert learning_validated(cfg) is False


# ---- Platform-aware learning proof (MOL-16/17/18, capability model) ----


def test_capability_map_lockstep_with_read_maps():
    # MOL-16: capability follows the label map — Zernio's _ZERNIO_LABEL_MAP, and for YouTube the Data API's _STATS.
    # No hand-added keys (Graph-era retention on IG is gone).
    zernio_keys = frozenset(_ZERNIO_LABEL_MAP.values())
    assert _PLATFORM_METRICS[Platform.instagram] == zernio_keys
    assert _PLATFORM_METRICS[Platform.youtube] == frozenset(_STATS.values())
    assert _PLATFORM_METRICS[Platform.facebook] == zernio_keys
    assert _PLATFORM_METRICS[Platform.twitter] == zernio_keys
    assert _PLATFORM_METRICS[Platform.tiktok] == zernio_keys
    assert "retention" not in zernio_keys


def test_ig_row_not_marked_retention_degraded(tmp_path):
    # IG published metrics come from Zernio (no retention label) — reach+saves present -> no
    # lift_degraded for retention (same pattern as TikTok).
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="ig1",
            parent_id="c",
            account="i",
            account_id="1",
            platform=Platform.instagram,
            caption="x",
            state=PostState.published,
            public_url="https://x",
        )
    )
    record_metrics(led, "ig1", {"reach": 50000, "saves": 40, "shares": 12})
    m = led.posts["ig1"].metrics
    assert "lift_degraded" not in m and "lift_missing_keys" not in m


def test_tiktok_reach_plus_saves_still_proves_untouched():
    # The 6a7323f shape-heuristic (reach + saves|shares, no retention) still PROVES for TikTok — pinned
    # here so the capability model never regresses the already-shipped unfreeze path.
    assert _P({"lift_score": 1.0, "reach": 5000, "saves": 40}, platform=Platform.tiktok) is True
    assert _P({"lift_score": 1.0, "reach": 5000, "shares": 12}, platform=Platform.tiktok) is True


def test_tiktok_residual_shape_without_saves_or_reach_still_fails():
    # MOL-18a: shares/views/likes with NO saves AND NO reach is genuinely under-proven — TikTok CAN
    # deliver saves+reach (both in its capability set), so a row lacking both clears no primary+reach
    # floor. The capability model's verdict is FAIL; assert it stays False (a characterization pin).
    assert _P({"lift_score": 1.0, "shares": 12, "views": 9000, "likes": 30}, platform=Platform.tiktok) is False


def test_tiktok_row_not_marked_retention_degraded(tmp_path):
    # MOL-18b: a TikTok row is NOT permanently lift_degraded for `retention` — a metric TikTok can never
    # emit. saves/reach present -> the row is a full primary set FOR TIKTOK -> no degraded marker at all.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tk1",
            parent_id="c",
            account="t",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.published,
            public_url="https://www.instagram.com/p/tk1/",
        )
    )
    record_metrics(led, "tk1", {"reach": 5000, "saves": 40, "shares": 12})
    m = led.posts["tk1"].metrics
    assert "lift_degraded" not in m and "lift_missing_keys" not in m  # retention is not a TikTok gap


def test_tiktok_missing_key_list_excludes_retention_but_keeps_saves(tmp_path):
    # MOL-18b (finer): a TikTok row missing saves IS degraded on saves (TikTok delivers saves), but
    # retention NEVER appears in lift_missing_keys for TikTok even though _W weights it primary.
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tk2",
            parent_id="c",
            account="t",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.published,
            public_url="https://www.instagram.com/p/tk2/",
        )
    )
    record_metrics(led, "tk2", {"reach": 5000, "shares": 12, "likes": 3})  # no saves
    m = led.posts["tk2"].metrics
    assert m["lift_missing_keys"] == ["saves"]  # saves listed, retention NOT (platform can't emit it)


def test_a_youtube_row_has_no_gap_and_no_proof():
    # The Data API counts views, likes and comments: no primary is ever missing, and none ever proves the shape.
    row = {"lift_score": 1.0, "views": 5000, "likes": 40, "comments": 3}
    assert _missing_high_weight(row, None, Platform.youtube) == []
    assert _P(row, platform=Platform.youtube) is False
    assert _P(row, weights={"views": 1.0}, platform=Platform.youtube) is True  # tuned to a count it does send


def test_ig_retention_flag_off_ig_proves_without_retention():
    # MOL-18c default-OFF: with the flag off (default), an IG row (reach + a primary engagement key, no
    # retention) proves exactly as the shipped behavior — the tightening is opt-in, never the default.
    m = {"lift_score": 1.0, "reach": 50000, "saves": 40, "shares": 12}
    assert _P(m, platform=Platform.instagram) is True  # default: flag off -> proves
    assert _P(m, platform=Platform.instagram, require_ig_retention=False) is True


def test_ig_retention_flag_on_ig_without_retention_does_not_prove():
    # require_ig_retention=True without retention must not prove, even when reach+saves are present.
    m = {"lift_score": 1.0, "reach": 50000, "saves": 40, "shares": 12}  # no retention
    assert _P(m, platform=Platform.instagram, require_ig_retention=True) is False


def test_ig_retention_flag_on_ig_with_retention_proves():
    # MOL-18c ON, satisfied: an IG row WITH retention proves even under the flag.
    m = {"lift_score": 1.0, "reach": 50000, "saves": 40, "shares": 12, "retention": 0.62}
    assert _P(m, platform=Platform.instagram, require_ig_retention=True) is True


def test_ig_retention_flag_on_does_not_tighten_tiktok():
    # MOL-18c fail-open: the flag ON must NOT freeze TikTok — TikTok can't deliver retention, so the
    # gate is skipped for it and reach+saves still proves.
    assert (
        _P({"lift_score": 1.0, "reach": 5000, "saves": 40}, platform=Platform.tiktok, require_ig_retention=True) is True
    )


def test_reach_only_noise_fails_on_every_platform_even_with_flags():
    # MOL-18d: reach+likes noise (no saves/shares) proves NOWHERE — capability-independent floor.
    for pf in (Platform.instagram, Platform.tiktok, Platform.youtube, None):
        assert _P({"lift_score": 1.0, "reach": 1000, "likes": 3}, platform=pf) is False
        assert _P({"lift_score": 1.0, "reach": 1000, "likes": 3}, platform=pf, require_ig_retention=True) is False


def test_present_but_null_primary_fails_closed_with_platform(tmp_path, monkeypatch):
    # MOL-18d / D1: a present-but-null primary still fails closed WITH a platform threaded — the null
    # guard runs before any capability widening, so a null saves never auto-unfreezes (even on TikTok).
    from fanops.validation_gate import learning_validated

    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tk3",
            parent_id="c",
            account="t",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.published,
            public_url="https://x",
            submission_id="s3",
        )
    )
    record_metrics(led, "tk3", {"saves": None, "shares": 12, "reach": 1000})
    from fanops.track import _auto_validate_metrics_shape

    _auto_validate_metrics_shape(led, cfg)
    assert learning_validated(cfg) is False  # null saves is unproven regardless of platform


def test_tiktok_only_account_auto_unfreezes_on_delivered_signals(tmp_path, monkeypatch):
    # The hypothesis end-to-end: a TikTok-only account unfreezes learning on reach + saves (no retention)
    # via the LIVE pull path — the platform-aware proof lets the shape prove on what TikTok delivers.
    from fanops.track import pull_metrics

    monkeypatch.setenv("FANOPS_LIVE", "1")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(
        Post(
            id="tk4",
            parent_id="c1",
            account="t",
            account_id="1",
            platform=Platform.tiktok,
            caption="x",
            state=PostState.published,
            submission_id="sub4",
            public_url="https://x",
        )
    )
    assert learning_validated(cfg) is False
    zernio = {"reach": 5000, "saves": 40, "shares": 12}  # Zernio-shaped, no retention
    pull_metrics(led, cfg, list_posts=lambda w: [{"postSubmissionId": "sub4", "metrics": zernio}])
    assert learning_validated(cfg) is True  # proved on TikTok-delivered signals
