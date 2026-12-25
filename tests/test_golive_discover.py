"""Discover lists the channels that Zernio holds, each with the account it belongs to: by its id, else by exactly the same
handle, never on a guess. Adopt makes one of them a channel that FanOps publishes. How both look on the page is in
test_golive_page.py."""

import json

import pytest

from fanops.accounts import Accounts, ensure_channel
from fanops.config import Config
from fanops.models import Platform
from fanops.post.zernio import ZernioAccount
from fanops.studio import golive
from tests.fakes import FakeHost


def _clean(tmp_path):
    return Config(tmp_path, host=FakeHost())


def _seed(cfg, accounts):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": accounts}))


def _rows(cfg):
    return json.loads(cfg.accounts_path.read_text())["accounts"]


# ------------------------------------------------------------------ ensure_channel ----
def test_ensure_channel_creates_new_active_account(tmp_path):
    cfg = _clean(tmp_path)  # there is no accounts.json yet
    assert ensure_channel(cfg, "@new", "instagram") is True
    a = Accounts.load(cfg).accounts[0]
    assert a.handle == "new" and a.status.value == "active" and Platform.instagram in a.platforms


def test_ensure_channel_appends_platform_to_existing(tmp_path):
    cfg = _clean(tmp_path)
    _seed(
        cfg,
        [
            {
                "handle": "@a",
                "account_id": "1",
                "platforms": ["instagram"],
                "status": "active",
                "integrations": {"instagram": "ig_1"},
            }
        ],
    )
    assert ensure_channel(cfg, "@a", "tiktok") is True
    a = next(a for a in Accounts.load(cfg).accounts if a.handle == "a")
    assert {p.value for p in a.platforms} == {"instagram", "tiktok"}
    assert a.integrations.get("instagram") == "ig_1"  # existing field preserved


def test_ensure_channel_idempotent_when_platform_present(tmp_path):
    cfg = _clean(tmp_path)
    _seed(cfg, [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}])
    assert ensure_channel(cfg, "@a", "instagram") is False  # no-op -> no write/change


def test_ensure_channel_rejects_unknown_platform(tmp_path):
    cfg = _clean(tmp_path)
    _seed(cfg, [])
    with pytest.raises(ValueError):
        ensure_channel(cfg, "@a", "myspace")


def test_ensure_channel_appends_to_every_duplicate_handle_copy(tmp_path):
    # hand-edited duplicate handle: the platform must land on EVERY copy (consistent with write_integration
    # which adopt calls next), never just the first — else accounts.json diverges.
    cfg = _clean(tmp_path)
    _seed(
        cfg,
        [
            {"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
            {"handle": "@a", "account_id": "2", "platforms": ["instagram"], "status": "active"},
        ],
    )
    assert ensure_channel(cfg, "@a", "tiktok") is True
    rows = [r for r in _rows(cfg) if r["handle"] == "a"]
    assert all("tiktok" in r["platforms"] for r in rows)  # both copies gained the platform


# ------------------------------------------------------------------ discover_channels ----
def _connected(cfg, monkeypatch):
    cfg.env["ZERNIO_API_KEY"] = "zk"
    monkeypatch.setattr(
        golive.zernio,
        "zernio_list_accounts",
        lambda c: [
            ZernioAccount(id="ig_1", name="Mark Makmouly", platform="instagram"),
            ZernioAccount(id="tk_9", name="perca.late", platform="tiktok"),
        ],
    )


def test_discover_matches_existing_handle_deterministically(tmp_path, monkeypatch):
    cfg = _clean(tmp_path)
    _seed(cfg, [{"handle": "@markmakmouly", "account_id": "", "platforms": ["instagram"], "status": "active"}])
    _connected(cfg, monkeypatch)
    ig = next(c for c in golive.discover_channels(cfg).detail["channels"] if c.platform == "instagram")
    assert ig.match == "markmakmouly" and ig.already_mapped is False  # handle matches; this id not yet mapped


def test_discover_refused_when_no_provider_connected(tmp_path):
    cfg = _clean(tmp_path)
    _seed(cfg, [])
    res = golive.discover_channels(cfg)
    assert res.ok is False and "connect" in res.error.lower()


def test_discover_different_platform_same_id_surfaces_as_new(tmp_path, monkeypatch):
    # H6: a shared/legacy account_id must NOT match a discovered channel of a DIFFERENT platform that
    # happens to share the id — the channel would falsely read already-mapped and vanish from adopt.
    cfg = _clean(tmp_path)
    _seed(cfg, [{"handle": "@ig", "account_id": "tk_9", "platforms": ["instagram"], "status": "active"}])
    cfg.env["ZERNIO_API_KEY"] = "zk"
    monkeypatch.setattr(
        golive.zernio, "zernio_list_accounts", lambda c: [ZernioAccount(id="tk_9", name="someone", platform="tiktok")]
    )
    ch = next(c for c in golive.discover_channels(cfg).detail["channels"] if c.provider == "zernio")
    assert ch.match is None and ch.already_mapped is False  # surfaces as NEW, not falsely already-mapped


def test_discover_skips_unknown_platform_channel(tmp_path, monkeypatch):
    # M3: a provider channel on a platform FanOps doesn't model can't be routed -> NOT offered as adoptable;
    # it's classified into notes instead of silently presented as a live-capable row.
    cfg = _clean(tmp_path)
    _seed(cfg, [])
    cfg.env["ZERNIO_API_KEY"] = "zk"
    monkeypatch.setattr(
        golive.zernio, "zernio_list_accounts", lambda c: [ZernioAccount(id="x1", name="weird", platform="threads")]
    )
    res = golive.discover_channels(cfg)
    assert all(c.platform != "threads" for c in res.detail["channels"])  # not adoptable
    assert any("threads" in n for n in res.detail["notes"])  # classified into notes


def test_discover_marks_the_channel_an_account_publishes_through(tmp_path, monkeypatch):
    """An id without a provider publishes nothing, so that channel is offered again."""
    cfg = _clean(tmp_path)
    row = {"handle": "mark", "platforms": ["instagram"], "status": "active", "integrations": {"instagram": "ig_1"}}
    _connected(cfg, monkeypatch)
    for provider, adopted in ({}, False), ({"instagram": "zernio"}, True):
        _seed(cfg, [row | {"backends": provider}])
        ig = next(c for c in golive.discover_channels(cfg).detail["channels"] if c.platform == "instagram")
        assert (ig.match, ig.already_mapped) == ("mark", adopted)


def test_a_list_that_cannot_be_read_is_an_answer(tmp_path, zernio):
    zernio.answers["GET /accounts"] = 500, {}
    res = golive.discover_channels(Config(tmp_path, env=zernio.env, host=FakeHost()))
    assert not res.ok and "could not list channels" in res.error


CHANNEL = {"provider": "zernio", "id": "tk_9", "platform": "tiktok", "handle": "a"}


def test_adopt_gives_an_account_its_second_platform(tmp_path):
    cfg = _clean(tmp_path)
    cfg.env["ZERNIO_API_KEY"] = "zk"
    first = {"integrations": {"instagram": "ig_1"}, "backends": {"instagram": "zernio"}, "persona": "p"}
    _seed(cfg, [{"handle": "a", "platforms": ["instagram"], "status": "active", **first}])
    assert golive.adopt_channel(cfg, CHANNEL, confirmed=True).ids == ("a/tiktok",)
    [row] = _rows(cfg)
    assert row["platforms"] == ["instagram", "tiktok"] and row["persona"] == "p"
    assert row["integrations"] == {"instagram": "ig_1", "tiktok": "tk_9"}
    assert Accounts.load(cfg).live_ready_channels() == [("a", "instagram", "zernio"), ("a", "tiktok", "zernio")]


@pytest.mark.parametrize(
    ("change", "yes", "said"),
    [
        ({}, False, "confirm it first"),
        ({"platform": "myspace"}, True, "nothing to adopt"),
        ({"platform": "youtube"}, True, "nothing to adopt"),  # Zernio does not publish YouTube
        ({"id": ""}, True, "nothing to adopt"),
        ({"handle": "Foo Bar/Baz"}, True, "invalid handle"),
    ],
    ids=["no yes", "unknown platform", "not of this provider", "no id", "bad handle"],
)
def test_adopt_refuses_and_writes_nothing(tmp_path, change, yes, said):
    cfg = _clean(tmp_path)
    _seed(cfg, [])
    res = golive.adopt_channel(cfg, CHANNEL | change, confirmed=yes)
    assert not res.ok and said in res.error and _rows(cfg) == []


def test_go_live_refuses_a_channel_with_an_integration_but_no_backend(tmp_path):
    cfg = Config(tmp_path, env={"ZERNIO_API_KEY": "zk"})
    _seed(
        cfg, [{"handle": "@ig", "platforms": ["instagram"], "status": "active", "integrations": {"instagram": "ig_1"}}]
    )  # no explicit backends -> drift
    res = golive.go_live(cfg, confirmed=True)
    assert res.ok is False
    assert "ig" in res.error and "instagram" in res.error and "backend" in res.error.lower()
    assert cfg.is_live is False
