"""RC-3 (S02): a per-channel backend VALUE in accounts.json is normalized at the ONE load boundary and
skip-and-flagged when unknown, so a hand-edit typo can never reach the six downstream resolvers that
each mishandle an unknown differently (get_poster silently DryRuns on a LIVE system, get_media_uploader
silently file://s it, others pass the raw string through). set_backend was the sole normalizer and it
guards only the Studio/CLI write path; the hand-edited file (the documented operator channel) bypassed
it entirely. Fix mirrors the sibling skipped_rows leniency (test_accounts_malformed_row).

A RETIRED backend ("postiz", docs/design/zernio-switchover.md) is neither valid nor malformed: the live
accounts.json still names it on channels the operator has not adopted to Zernio. It loads verbatim, routes
nowhere, is never a validate() problem (that would block every run), and is surfaced as a WARN instead."""

import json

import pytest

from fanops.accounts import Accounts, retired_route_note, set_backend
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


# ---- the retired backend: kept, routed nowhere, never blocking ----------------------------------------------
def _retired(cfg, status="active"):
    _seed(
        cfg,
        [
            {
                "handle": "perca.late",
                "account_id": "",
                "platforms": ["instagram"],
                "status": status,
                "integrations": {"instagram": "cmqno5ops0abcdefghijklmn"},
                "backends": {"instagram": "Postiz"},
            },
            {
                "handle": "tk",
                "account_id": "",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "z1"},
                "backends": {"tiktok": "zernio"},
            },
        ],
    )


def test_retired_backend_loads_verbatim_and_is_never_a_skipped_row(tmp_path):
    cfg = Config(root=tmp_path)
    _retired(cfg)
    accts = Accounts.load(cfg)
    assert accts.accounts[0].backends == {"instagram": "postiz"}  # kept (case-normalized), not dropped
    assert accts.accounts[0].integrations == {"instagram": "cmqno5ops0abcdefghijklmn"}
    assert accts.skipped_rows == []


def test_retired_backend_is_not_a_validate_problem(tmp_path):
    # validate() blocks runs (cli._check_accounts, Studio run/prepare, go_live): a retired route there would stop
    # the TikTok channel too. The R2/D5 pair check reads the RAW value, so integration id + retired backend passes.
    cfg = Config(root=tmp_path)
    _retired(cfg)
    assert Accounts.load(cfg).validate() == []


def test_retired_backend_resolves_to_no_provider(tmp_path, monkeypatch):
    # No provider -> the publish layer skips the post (it stays queued) and metrics skip it. FANOPS_POSTER=zernio
    # must NOT bridge it either: its integration id belongs to the retired backend, so Zernio would mis-target it.
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "zk")
    cfg = Config(root=tmp_path)
    _retired(cfg)
    accts = Accounts.load(cfg)
    assert accts.resolve_backend("perca.late", Platform.instagram) is None
    assert accts.effective_provider("perca.late", Platform.instagram) is None
    assert accts.channel_provider_if_ready("perca.late", Platform.instagram) is None
    assert accts.effective_provider("tk", Platform.tiktok) == "zernio"  # the other channel is untouched
    assert accts.live_ready_channels() == [("tk", "tiktok", "zernio")]


def test_retired_routes_lists_every_non_retired_account(tmp_path):
    cfg = Config(root=tmp_path)
    _retired(cfg, status="planned")
    assert Accounts.load(cfg).retired_routes() == [("perca.late", "instagram")]  # planned still owes an adopt
    _retired(cfg, status="retired")
    assert Accounts.load(cfg).retired_routes() == []  # a retired account sends nothing


def test_retired_route_note_names_the_operator_steps():
    assert retired_route_note("perca.late", "instagram") == (
        "perca.late/instagram routes to Postiz, which is retired: connect the account in Zernio, "
        "then Go-Live → Discover → Adopt"
    )


def test_set_backend_refuses_the_retired_backend(tmp_path):
    cfg = Config(root=tmp_path)
    _retired(cfg)
    with pytest.raises(ValueError, match="unknown backend"):
        set_backend(cfg, "tk", "tiktok", "postiz")
    set_backend(cfg, "perca.late", "instagram", "zernio")  # the operator's re-route still works
    assert Accounts.load(cfg).accounts[0].backends == {"instagram": "zernio"}
