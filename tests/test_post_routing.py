"""Each (handle x platform) channel names the backend that publishes it, in accounts.json. All offline."""

import json
from datetime import UTC, datetime

import pytest

from fanops.accounts import Account, Accounts, set_backend
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState
from fanops.timeutil import iso_z

LIVE = {"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "k"}


def _lineage(led, *cids):
    """Materialize the moment -> clip ancestry these posts name. It was never built, so every post here was
    an ORPHAN — a shape production cannot produce (_delete_moment_cascade refuses to drop a clip while a
    protected post hangs off it). Harmless while the publish guard's predicate failed OPEN on a missing
    ancestor; publish_due now asks Ledger.can_promote, which fails CLOSED. These tests are about BACKEND
    ROUTING, so the lineage must be live and the backend the only variable."""
    led.add_moment(
        Moment(id="m", parent_id="src_1", start=0.0, end=5.0, reason="worth posting", state=MomentState.clipped)
    )
    for cid in cids:  # uploaded already
        video = led.cfg.clips / f"{cid}.mp4"
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"V")
        hosted = "https://media.zernio.com/m/v.mp4"
        led.add_clip(Clip(id=cid, parent_id="m", path=str(video), state=ClipState.queued, media_url=hosted))


def _accounts_json(tmp_path, rows):
    p = Config(root=tmp_path).accounts_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"accounts": rows}))


# ---- model: additive `backends` field, legacy files load ----
def test_account_backends_defaults_empty():
    assert Account(handle="a").backends == {}


def test_legacy_accounts_json_loads_without_backends(tmp_path):
    # a file written before this slice (no `backends` key) must load unchanged (additive field)
    _accounts_json(tmp_path, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    accts = Accounts.load(Config(root=tmp_path))
    assert accts.accounts[0].backends == {} and accts.effective_provider("a", Platform.instagram) is None


def test_a_channel_that_names_no_backend_has_no_provider(tmp_path):
    _accounts_json(tmp_path, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    accts = Accounts.load(Config(root=tmp_path))
    assert accts.effective_provider("a", Platform.instagram) is None
    assert accts.effective_provider("nope", Platform.instagram) is None


# ---- set_backend: atomic write, clears on blank/default, validates ----
def test_set_backend_writes_and_clears(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts_json(tmp_path, [{"handle": "@tk", "account_id": "acc", "platforms": ["tiktok"], "status": "active"}])
    set_backend(cfg, "@tk", "tiktok", "zernio")
    assert Accounts.load(cfg).effective_provider("tk", Platform.tiktok) == "zernio"
    set_backend(cfg, "@tk", "tiktok", "")  # blank clears: nothing publishes the channel
    assert Accounts.load(cfg).effective_provider("tk", Platform.tiktok) is None


def test_set_backend_validates(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts_json(tmp_path, [{"handle": "@tk", "account_id": "acc", "platforms": ["tiktok"], "status": "active"}])
    with pytest.raises(ValueError):
        set_backend(cfg, "@tk", "tiktok", "bogus")  # unknown backend
    with pytest.raises(ValueError):
        set_backend(cfg, "@tk", "nosuch", "zernio")  # unknown platform
    with pytest.raises(KeyError):
        set_backend(cfg, "@ghost", "tiktok", "zernio")  # unknown handle


def test_set_backend_preserves_siblings_and_integrations(tmp_path):
    cfg = Config(root=tmp_path)
    _accounts_json(
        tmp_path,
        [
            {
                "handle": "@a",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
            },
            {
                "handle": "@tk",
                "account_id": "acc",
                "platforms": ["tiktok"],
                "status": "active",
                "integrations": {"tiktok": "acc_abc"},
            },
        ],
    )
    set_backend(cfg, "@tk", "tiktok", "zernio")
    accts = Accounts.load(cfg)
    assert accts.resolve_account_id("@tk", Platform.tiktok) == "acc_abc"  # id untouched
    assert accts.resolve_account_id("@a", Platform.instagram) == "ig_1"  # sibling untouched
    assert accts.effective_provider("a", Platform.instagram) is None  # the sibling still names none


def test_publish_due_routes_per_account(tmp_path, zernio):
    # Each post goes where its own channel says. @ig/instagram names no backend, so its post waits; TikTok's goes to
    # Zernio. A file:// address is no permalink.
    cfg = Config(tmp_path, env=zernio.env)
    _accounts_json(
        tmp_path,
        [
            {
                "handle": "@ig",
                "account_id": "ig_1",
                "platforms": ["instagram"],
                "status": "active",
            },
            {
                "handle": "@tk",
                "account_id": "acc_abc",
                "platforms": ["tiktok"],
                "status": "active",
                "backends": {"tiktok": "zernio"},
            },
        ],
    )
    with Ledger.transaction(cfg) as led:
        _lineage(led, "c1", "c2")
        led.add_post(
            Post(
                id="pig",
                parent_id="c1",
                account="ig",
                account_id="ig_1",
                platform=Platform.instagram,
                caption="ig-cap",
                state=PostState.queued,
                post_type="post",
                scheduled_time=iso_z(datetime.now(UTC)),
                public_url="file://pig",
            )
        )
        led.add_post(
            Post(
                id="ptk",
                parent_id="c2",
                account="tk",
                account_id="acc_abc",
                platform=Platform.tiktok,
                caption="tk-cap",
                state=PostState.queued,
                created_at="2026-07-16T13:31:00Z",
                scheduled_time=iso_z(datetime.now(UTC)),
                public_url="file://ptk",
            )
        )
    from tag_line_fakes import qualify_all

    from fanops.post.run import publish_due

    qualify_all(cfg)  # U3: each post carries a complete tag line
    publish_due(cfg)
    assert [p["platforms"][0]["accountId"] for p in zernio.created] == ["acc_abc"]  # TikTok only
    led = Ledger.load(cfg)
    assert led.posts["pig"].state is PostState.queued
    assert led.posts["ptk"].state is not PostState.published
