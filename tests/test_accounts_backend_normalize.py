"""RC-3 (S02): a per-channel backend VALUE in accounts.json is normalized at the ONE load boundary and
skip-and-flagged when unknown, so a hand-edit typo never reaches a resolver behind it. set_backend was the
sole normalizer and it guards only the Studio/CLI write path; the hand-edited file (the documented operator channel) bypassed
it entirely. Fix mirrors the sibling skipped_rows leniency (test_accounts_malformed_row)."""

import json

import pytest

from fanops.accounts import Accounts, set_backend
from fanops.config import Config
from fanops.models import Platform


def _seed(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def test_unknown_backend_value_dropped_and_flagged(tmp_path):
    # A typo'd per-channel backend ('zernoi') is DROPPED from the loaded account (so it never reaches the
    # divergent resolvers) and FLAGGED via skipped_rows; the account's other valid channel survives.
    cfg = Config(root=tmp_path)
    _seed(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "1",
                "platforms": ["instagram", "tiktok"],
                "status": "active",
                "integrations": {"instagram": "ig1", "tiktok": "tk1"},
                "backends": {"instagram": "zernio", "tiktok": "zernoi"},
            },  # tiktok backend is a typo
        ],
    )
    accts = Accounts.load(cfg)
    assert accts.accounts[0].backends == {"instagram": "zernio"}  # good channel kept, typo dropped
    assert any("zernoi" in s for s in accts.skipped_rows)  # dropped LOUDLY, not silently


def test_backend_value_case_and_whitespace_normalized(tmp_path):
    # A case/whitespace hand-edit is REPAIRED to canonical (the same strip+lower set_backend applies),
    # not dropped — both channels survive with normalized values, nothing flagged.
    cfg = Config(root=tmp_path)
    _seed(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "1",
                "platforms": ["instagram", "tiktok"],
                "status": "active",
                "integrations": {"instagram": "ig1", "tiktok": "tk1"},
                "backends": {"instagram": "Zernio", "tiktok": " zernio "},
            },
        ],
    )
    accts = Accounts.load(cfg)
    assert accts.accounts[0].backends == {"instagram": "zernio", "tiktok": "zernio"}
    assert accts.skipped_rows == []


def test_valid_backend_values_unchanged(tmp_path):
    # Byte-identical for canonical data: values pass through untouched, nothing flagged.
    cfg = Config(root=tmp_path)
    _seed(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig1"},
                "backends": {"instagram": "zernio"},
            },
        ],
    )
    accts = Accounts.load(cfg)
    assert accts.accounts[0].backends == {"instagram": "zernio"}
    assert accts.skipped_rows == []


# ---- a channel that is not connected ----
def _unconnected(cfg, **ig):
    _seed(
        cfg,
        [
            {"handle": "perca.late", "platforms": ["instagram"], "status": "active", **ig},
            {
                "handle": "tk",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "z1"},
                "backends": {"tiktok": "zernio"},
            },
        ],
    )


def test_a_channel_that_is_not_connected_stops_no_other(tmp_path):
    """`validate` blocks a run, so it must not count what the operator has not connected yet."""
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"})
    _unconnected(cfg)
    accts = Accounts.load(cfg)
    assert accts.validate() == []
    assert accts.effective_provider("perca.late", Platform.instagram) is None
    assert accts.live_ready_channels() == [("tk", "tiktok", "zernio")]


def test_a_provider_that_does_not_serve_the_platform_publishes_nothing(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "zk"})
    _unconnected(cfg, integrations={"instagram": "ig_1"}, backends={"instagram": "youtube"})
    assert Accounts.load(cfg).effective_provider("perca.late", Platform.instagram) is None


def test_a_name_that_no_provider_has_is_refused(tmp_path):
    cfg = Config(root=tmp_path)
    _unconnected(cfg)
    with pytest.raises(ValueError, match="unknown backend"):
        set_backend(cfg, "tk", "tiktok", "postiz")
    set_backend(cfg, "perca.late", "instagram", "zernio")
    assert Accounts.load(cfg).accounts[0].backends == {"instagram": "zernio"}
