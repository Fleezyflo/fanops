# tests/test_studio_review_legibility.py — S4: make Review legible. The card already shows WHAT each surface
# is (length, hook); S4 shows WHY by consuming S2's _prov cause_chip macro, NAMES the accounts a
# batch target excludes (not a bare count), and gives every empty matrix "—" cell a reason (off-target /
# budget / no-platform, deterministic precedence). Additive: under the OFF firewall (legacy accounts, no pins)
# the card surface-spec renders nothing new. Mix of pure unit (helper + builder) and route-render assertions.
import json
from datetime import UTC, datetime

import pytest

pytest.importorskip("flask")
from fanops.accounts import Account, Accounts
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import (
    Batch,
    Clip,
    ClipState,
    Moment,
    MomentState,
    Platform,
    Post,
    PostState,
    Source,
)
from fanops.studio import views_review

NOW = datetime(2026, 6, 24, 12, 0, tzinfo=UTC)


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


# ── the empty-cell reason helper: off-target > budget > no-platform, else None ─────────────────────
@pytest.mark.parametrize(
    ("platform", "cast", "reason"),
    [
        # off-target AND uncast AND on-platform -> off-target is the highest-precedence reason
        pytest.param("instagram", "b", "off-target", id="off_target_wins"),
        # in target + cast, but the account has no TikTok
        pytest.param("tiktok", "a", "no tiktok", id="no_platform_when_in_scope_and_cast"),
    ],
)
def test_empty_cell_reason(platform, cast, reason):
    acct = Account(handle="a", account_id="1", platforms=[Platform.instagram])

    r = views_review._empty_cell_reason("a", platform, targets=[cast], affinities=[cast], acct=acct)
    assert r == reason


def test_empty_cell_reason_budget_when_in_target_but_uncast():
    acct = Account(handle="a", account_id="1", platforms=[Platform.instagram])
    r = views_review._empty_cell_reason("a", "instagram", targets=["a", "b"], affinities=["b"], acct=acct)
    assert r == "budget"  # in the batch target, but the cast didn't pick it


def test_empty_cell_reason_none_when_in_scope_on_platform_cast():
    acct = Account(handle="a", account_id="1", platforms=[Platform.instagram])
    assert views_review._empty_cell_reason("a", "instagram", targets=[], affinities=[], acct=acct) is None
    assert views_review._empty_cell_reason("a", "instagram", targets=["a"], affinities=["a"], acct=acct) is None


def test_empty_cell_reason_never_raises_on_odd_acct():
    assert views_review._empty_cell_reason("a", "instagram", targets=[], affinities=[], acct=None) is None


# ── the card names the excluded accounts (not just a count) ─────────────────────────────────────────
def _seed_batch_excluded(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"},
                    {"handle": "@b", "account_id": "2", "platforms": ["instagram"], "status": "active"},
                    {"handle": "@c", "account_id": "3", "platforms": ["instagram"], "status": "active"},
                ]
            }
        )
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    base = cfg.clips / "b.mp4"
    base.write_bytes(b"\x00ftypmp42")
    with Ledger.transaction(cfg) as led:
        led.add_batch(Batch(id="bat_1", name="Launch", target_accounts=["a"]))  # only @a targeted -> @b,@c excluded
        led.add_source(Source(id="s", source_path="/v.mp4", batch_id="bat_1"))
        led.add_moment(
            Moment(id="m", parent_id="s", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped)
        )
        led.add_clip(Clip(id="c", parent_id="m", path=str(base), state=ClipState.queued))
        led.add_post(
            Post(
                id="p",
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.awaiting_approval,
                batch_id="bat_1",
                public_url="https://www.instagram.com/p/p/",
            )
        )


def test_card_carries_excluded_names(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_batch_excluded(cfg)
    led = Ledger.load(cfg)
    accounts = Accounts.load(cfg)
    cards = views_review.review_buckets(led, accounts, cfg, now=NOW)
    card = next(c for c in cards if c.bucket == "editable")
    assert card.batch_excluded_names == ["b", "c"]  # NAMED + sorted, not a bare count
    assert card.batch_excluded == 2  # the legacy count is preserved


def test_review_html_names_excluded_accounts(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_batch_excluded(cfg)
    html = _client(cfg).get("/review?view=list").data.decode()
    assert "b, c" in html and "excluded" in html  # named excluded handles, not a bare letter match


# ── the card surface-spec consumes the _prov cause_chip macro (not a parallel hand-rolled chip) ─────
def _seed_picked_for(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@long",
                        "account_id": "1",
                        "platforms": ["instagram"],
                        "status": "active",
                        "persona_id": "hype",
                    }
                ]
            }
        )
    )
    cfg.personas_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.personas_path.write_text(
        json.dumps({"personas": [{"id": "hype", "voice": "hype", "cut_policy": ["storytelling"]}]})
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    r = cfg.clips / "r.mp4"
    r.write_bytes(b"\x00ftypmp42")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/v.mp4"))
        led.add_moment(
            Moment(
                id="m",
                parent_id="s",
                content_token="0-7",
                start=0,
                end=7,
                reason="r",
                state=MomentState.clipped,
                affinities=["long"],
            )
        )
        led.add_clip(Clip(id="c", parent_id="m", path=str(r), state=ClipState.queued))
        led.add_post(
            Post(
                id="p",
                parent_id="c",
                account="long",
                account_id="1",
                platform=Platform.instagram,
                caption="c",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p/",
            )
        )


def test_the_card_says_who_a_clip_was_picked_for(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_picked_for(cfg)
    html = _client(cfg).get("/review?view=list").data.decode()
    spec = html[html.index("surface-spec") :]
    spec = "".join(spec[: spec.index("</div>")].split())
    assert ">7s<" in spec  # how long the clip is: a fact, so it needs no reason
    assert spec.count('class="cause"') == 1 and "pickedforlong" in spec  # why this account got it


def _seed_legacy(cfg):
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "account_id": "1", "platforms": ["instagram"], "status": "active"}]})
    )
    cfg.clips.mkdir(parents=True, exist_ok=True)
    base = cfg.clips / "b.mp4"
    base.write_bytes(b"\x00ftypmp42")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/v.mp4"))
        led.add_moment(
            Moment(id="m", parent_id="s", content_token="0-7", start=0, end=7, reason="r", state=MomentState.clipped)
        )
        led.add_clip(Clip(id="c", parent_id="m", path=str(base), state=ClipState.queued))
        led.add_post(
            Post(
                id="p",
                parent_id="c",
                account="a",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.awaiting_approval,
                public_url="https://www.instagram.com/p/p/",
            )
        )


def test_a_clip_that_was_picked_for_nobody_gives_no_reason(tmp_path):
    cfg = Config(root=tmp_path)
    _seed_legacy(cfg)
    html = _client(cfg).get("/review?view=list").data.decode()
    assert "surface-spec" in html and 'class="cause"' not in html
