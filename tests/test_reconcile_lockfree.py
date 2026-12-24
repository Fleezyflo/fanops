"""reconcile-out-of-lock (M1): a live reconcile pass must run its per-post status POLLS (network)
OUTSIDE the ledger write lock — only the apply belongs inside a tight transaction. Pre-fix, advance() ran
reconcile_posts INSIDE its main Ledger.transaction, so each GET held the lock across the network (the
same contention class #89 removed from publish). The lock-probe poller below proves the property: its
GET can acquire the ledger store lock, which is only possible if the poll loop is NOT holding it."""

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Platform, Post, PostState
from fanops.pipeline import advance
from tests.conftest import ledger_lock_is_free, on_zernio


def _persist_parked(cfg, pid="p1", cid="c1"):
    f = cfg.clips / f"{cid}.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_clip(Clip(id=cid, parent_id="mom_1", path=str(f), state=ClipState.queued))
        led.add_post(
            Post(
                id=pid,
                parent_id=cid,
                account="a",
                account_id="98432",
                platform=Platform.instagram,
                caption="x",
                submission_id="zernio_sid_1",
                scheduled_time="2020-01-01T00:00:00Z",
                state=PostState.submitting,
                public_url="file://98432",
            )
        )


def test_advance_reconciles_with_polls_outside_the_lock(tmp_path, zernio):
    # Zernio takes the ledger lock itself while the poll waits for its answer. Held by the pass, it would not be free.
    cfg = Config(tmp_path, env=zernio.env)
    on_zernio(cfg, "a/instagram", account_id="98432")
    _persist_parked(cfg, pid="p1", cid="c1")
    link = "https://www.instagram.com/reel/abc/"
    free = []

    def published():
        free.append(ledger_lock_is_free(cfg))
        leg = {"platform": "instagram", "status": "published", "platformPostUrl": link}
        return 200, {"id": "zernio_sid_1", "status": "published", "platforms": [leg]}

    zernio.answers["GET /posts/zernio_sid_1"] = published
    advance(cfg, base_time="2026-06-02T18:00:00Z")
    after = Ledger.load(cfg).posts["p1"]
    assert free == [True]
    assert (after.state, after.public_url) == (PostState.published, link)
