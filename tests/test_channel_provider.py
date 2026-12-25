"""Who publishes a channel: `accounts.effective_provider` answers with the backend accounts.json names for it, or with
nobody. The publish path leaves a post of a channel without a provider where it is and says so; metrics and reconcile ask
nobody about it."""

import json

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState
from fanops.post.run import publish_due, publish_post

LIVE = {"FANOPS_LIVE": "1"}


def _accounts(tmp_path, rows):
    p = Config(root=tmp_path).accounts_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"accounts": rows}))


def _queued(led, pid, handle, platform, acct_id="x"):
    # Materialize the moment -> clip "c" ancestry the post names. It was never built, so this fixture made an
    # ORPHAN post — a shape production cannot produce. Harmless while the publish guard failed OPEN on a
    # missing ancestor; publish_due now asks Ledger.can_promote, which fails CLOSED. These tests are about
    # PROVIDER RESOLUTION, so the lineage must be live and the channel's provider the only variable.
    led.add_moment(
        Moment(id="m", parent_id="src_1", start=0.0, end=5.0, reason="worth posting", state=MomentState.clipped)
    )
    led.add_clip(Clip(id="c", parent_id="m", path="/c.mp4", state=ClipState.queued))
    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account=handle,
            account_id=acct_id,
            platform=platform,
            caption="c",
            state=PostState.queued,
            media_urls=["https://x/v.mp4"],
            scheduled_time="2000-01-01T00:00:00Z",
            public_url="file://c",
        )
    )  # CULM-4: a due time (no-schedule now parks)


def test_effective_provider_explicit_wins(tmp_path):
    _accounts(
        tmp_path,
        [
            {
                "handle": "@tk",
                "account_id": "a",
                "platforms": ["tiktok"],
                "status": "active",
                "backends": {"tiktok": "zernio"},
            }
        ],
    )
    assert Accounts.load(Config(tmp_path, env=LIVE)).effective_provider("tk", Platform.tiktok) == "zernio"


def test_publish_due_skips_live_channel_with_no_provider(tmp_path):
    # Publishing is on but the channel has no provider -> SKIP (breadcrumb), the post stays queued, NOT failed.
    cfg = Config(tmp_path, env=LIVE)
    _accounts(tmp_path, [{"handle": "@ig", "account_id": "ig_1", "platforms": ["instagram"], "status": "active"}])
    with Ledger.transaction(cfg) as led:
        _queued(led, "p1", "ig", Platform.instagram)
    res = publish_due(cfg)
    assert res == {
        "due": 1,
        "published": 0,
        "no_provider": 1,
        "no_integration_id": 0,
        "skipped_existing_id": 0,
        "not_live_ready": 0,
        "skipped_retired_lineage": 0,
        "skipped_not_active": 0,
        "respread": 0,
        "auth_refused": {},
        "hook_unburned": 0,
        "tags_incomplete": 0,
    }
    assert Ledger.load(cfg).posts["p1"].state is PostState.queued


def test_a_channel_with_no_provider_logs_one_line_per_pass_not_one_per_post(tmp_path):
    """NEGATIVE CONTROL. `no_provider` was logged once per due post per pass: perca.late's 77 queued Instagram
    posts wrote 11,200 lines a day to run.log (Dec 21). One line per channel per pass, with the count, as
    `skip_account_not_active` does; every post still carries its own queued-skip reason."""
    cfg = Config(tmp_path, env=LIVE)
    _accounts(tmp_path, [{"handle": "@ig", "account_id": "ig_1", "platforms": ["instagram"], "status": "active"}])
    with Ledger.transaction(cfg) as led:
        _queued(led, "p1", "ig", Platform.instagram)
        for pid in ("p2", "p3"):
            led.add_post(
                Post(
                    id=pid,
                    parent_id="c",
                    account="ig",
                    account_id="x",
                    platform=Platform.instagram,
                    caption="c",
                    state=PostState.queued,
                    media_urls=["https://x/v.mp4"],
                    scheduled_time="2000-01-01T00:00:00Z",
                    public_url="file://c",
                )
            )
    assert publish_due(cfg)["no_provider"] == 3
    recs = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if '"no_provider"' in line]
    assert [(r["unit_id"], r["account"], r["platform"], r["n"]) for r in recs] == [("ig", "ig", "instagram", "3")]
    for pid in ("p1", "p2", "p3"):
        post = Ledger.load(cfg).posts[pid]
        assert post.state is PostState.queued
        assert post.error_reason == "publish skipped: live, but this channel has no provider"


def test_publish_post_no_provider_returns_none(tmp_path):
    cfg = Config(tmp_path, env=LIVE)
    _accounts(tmp_path, [{"handle": "@ig", "account_id": "ig_1", "platforms": ["instagram"], "status": "active"}])
    with Ledger.transaction(cfg) as led:
        _queued(led, "p1", "ig", Platform.instagram)
    assert publish_post(cfg, "p1") is None
    assert Ledger.load(cfg).posts["p1"].state is PostState.queued


def _submitted(led, pid, handle, platform, sub, acct_id="x"):
    led.add_post(
        Post(
            id=pid,
            parent_id="c",
            account=handle,
            account_id=acct_id,
            platform=platform,
            caption="c",
            state=PostState.submitted,
            submission_id=sub,
            public_url="file://c",
        )
    )


def test_metrics_routing_uses_effective_provider_skips_none(tmp_path, monkeypatch):
    # A zernio-routed channel pulls metrics from the ZERNIO client; a channel with no provider is SKIPPED.
    _accounts(
        tmp_path,
        [
            {
                "handle": "@tk",
                "platforms": ["tiktok"],
                "status": "active",
                "backends": {"tiktok": "zernio"},
                "integrations": {"tiktok": "z1"},
            },
            {"handle": "@ig", "platforms": ["instagram"], "status": "active", "integrations": {"instagram": "i1"}},
        ],
    )
    cfg = Config(tmp_path, env={**LIVE, "ZERNIO_API_KEY": "zk"})
    from fanops import track

    seen = []

    class _Resp:
        status_code = 200
        text = "{}"

        def json(self):
            return {}

    def fake_get(url, **kw):
        seen.append(str(url))
        return _Resp()

    monkeypatch.setattr("requests.get", fake_get)
    posts = [
        Post(
            id="p1",
            parent_id="c",
            account="tk",
            account_id="z1",
            platform=Platform.tiktok,
            caption="c",
            state=PostState.published,
            submission_id="s1",
            public_url="https://tiktok.com/@tt/1",
        ),
        Post(
            id="p2",
            parent_id="c",
            account="ig",
            account_id="i1",
            platform=Platform.instagram,
            caption="c",
            state=PostState.published,
            submission_id="s2",
            public_url="https://instagram.com/p/2",
        ),
    ]
    track._default_list_posts(cfg, posts=posts)()
    assert seen and all(u.endswith("/metrics/posts") for u in seen)


def test_reconcile_routing_uses_effective_provider_skips_none(tmp_path):
    _accounts(
        tmp_path,
        [
            {
                "handle": "@tk",
                "platforms": ["tiktok"],
                "status": "active",
                "backends": {"tiktok": "zernio"},
                "integrations": {"tiktok": "z1"},
            },
            {"handle": "@ig", "platforms": ["instagram"], "status": "active", "integrations": {"instagram": "i1"}},
        ],
    )  # no provider -> skipped
    cfg = Config(tmp_path, env=LIVE)
    from fanops.reconcile_mirror import _reconcilable_routing

    with Ledger.transaction(cfg) as led:
        _submitted(led, "p1", "tk", Platform.tiktok, "s1", acct_id="z1")
        _submitted(led, "p2", "ig", Platform.instagram, "s2", acct_id="i1")
    assert _reconcilable_routing(cfg, Ledger.load(cfg)) == {"s1": "zernio"}  # p2 skipped


# ---- H5: zernio has NO server idempotency key -> the queued-only publish filter is the SOLE double-POST guard ----
def test_needs_reconcile_post_is_never_republished(tmp_path, monkeypatch):
    # an ambiguous-live (needs_reconcile) post must NEVER be re-submitted by publish_due — a re-POST would
    # double-publish (zernio publishNow:true carries no idempotency key). publish_due iterates `queued` ONLY.
    cfg = Config(tmp_path, env={**LIVE, "ZERNIO_API_KEY": "zk"})
    _accounts(
        tmp_path,
        [
            {
                "handle": "@tk",
                "platforms": ["tiktok"],
                "status": "active",
                "backends": {"tiktok": "zernio"},
                "integrations": {"tiktok": "z1"},
            }
        ],
    )
    with Ledger.transaction(cfg) as led:
        led.add_post(
            Post(
                id="p1",
                parent_id="c",
                account="tk",
                account_id="z1",
                platform=Platform.tiktok,
                caption="c",
                state=PostState.needs_reconcile,
                submission_id="s1",
                media_urls=["https://x/v.mp4"],
                scheduled_time="2020-01-01T00:00:00+00:00",
                public_url="https://www.tiktok.com/@tk/video/1",
            )
        )

    def boom(*a, **k):
        raise AssertionError("publish_due must not HTTP a needs_reconcile post")

    monkeypatch.setattr("requests.get", boom)
    monkeypatch.setattr("requests.post", boom)
    publish_due(cfg)
    assert Ledger.load(cfg).posts["p1"].state is PostState.needs_reconcile
