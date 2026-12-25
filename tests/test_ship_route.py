"""The ship route of docs/design/v0.1-ship-route.md, steps 2 to 6, in one workspace with publishing off."""

import json
from datetime import UTC, datetime

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState, SourceState
from fanops.post.run import publish_due
from fanops.studio import views_golive
from fanops.studio.actions_approve import approve_posts
from fanops.studio.actions_run import catalogue_inbox
from tests.conftest import doctor_report


def _lineage(led):
    """The moment and the clip the post names."""
    led.add_moment(
        Moment(id="m1", parent_id="src_1", start=0.0, end=7.0, reason="worth posting", state=MomentState.clipped)
    )
    led.add_clip(Clip(id="c1", parent_id="m1", path="/c1.mp4", state=ClipState.queued))


def _ship_route_workspace(cfg):
    cfg.context_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.context_path.write_text("BRAND: smoke.")
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "ig",
                        "account_id": "",
                        "platforms": ["instagram"],
                        "status": "active",
                        "integrations": {"instagram": "ig_1"},
                        "backends": {"instagram": "zernio"},
                        "persona": "v",
                    },
                ]
            }
        )
    )


def _awaiting_post(pid="p_smoke"):
    return Post(
        id=pid,
        parent_id="c1",
        account="ig",
        account_id="ig_1",
        platform=Platform.instagram,
        caption="hello",
        media_urls=["file:///tmp/v.mp4"],
        scheduled_time="2099-01-01T00:00:00Z",
        state=PostState.awaiting_approval,
    )


def test_ship_route_steps_2_6_smoke(tmp_path, mocker, zernio):
    cfg = Config(tmp_path, env={**zernio.env, "FANOPS_LIVE": "0", "FANOPS_ACCOUNT_CASTING": "0"})
    _ship_route_workspace(cfg)

    # §0 step 2 · Doctor — workspace structurally ready (brand brief + accounts valid).
    rep = doctor_report(cfg)
    brief = next(c for c in rep["checks"] if "brand brief" in c["label"].lower())
    accounts = next(c for c in rep["checks"] if "accounts.json" in c["label"])
    assert brief["ok"] and accounts["ok"]

    # §0 step 3 · Go Live intake — channel readiness matrix green (publishing stays off).
    st = views_golive.golive_status(cfg)
    assert st.next_blocker == "" and all(c.ready for c in st.channels)

    # §0 step 4 · Upload + ingest inbox.
    cfg.inbox.mkdir(parents=True, exist_ok=True)
    (cfg.inbox / "clip.mp4").write_bytes(b"Vclip")
    from types import SimpleNamespace

    def ffprobe(cmd, **_k):
        joined = " ".join(cmd)
        if "codec_type" in joined:
            return SimpleNamespace(returncode=0, stdout="video\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="1920\n1080\n12.0\n", stderr="")

    mocker.patch("fanops.media_probe.subprocess.run", side_effect=ffprobe)
    cat = catalogue_inbox(cfg)
    assert cat.ok and cat.detail.get("added", 0) >= 1
    led = Ledger.load(cfg)
    assert any(s.state is SourceState.pending for s in led.sources.values())

    # §0 step 5 · Review approve → Schedule (seed post; prepare/crosspost tested elsewhere).
    _lineage(led)
    led.add_post(_awaiting_post())
    led.save()
    fixed = datetime(2026, 6, 21, tzinfo=UTC)
    assert approve_posts(cfg, ["p_smoke"], now=fixed).ok is True
    assert Ledger.load(cfg).posts["p_smoke"].state is PostState.queued

    # §0 step 6 · Schedule → publish: publishing is off, so the post stays queued.
    with Ledger.transaction(cfg) as txn:
        txn.posts["p_smoke"].scheduled_time = "2020-01-01T00:00:00Z"
    assert publish_due(cfg) == {"not_live": True}
    post = Ledger.load(cfg).posts["p_smoke"]
    assert post.state is PostState.queued
    assert post.submission_id is None and post.public_url is None
