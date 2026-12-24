"""publish-out-of-lock: the live publish network must run OUTSIDE the ledger write lock.

Pre-fix, advance() wrapped the WHOLE pass (incl. publish_due) in one Ledger.transaction, so a live
publish held the lock across every post's network round-trip — a concurrent Studio/daemon writer
blocked up to the 30s lock timeout (LockBusyError). The local Zernio below proves the property: it takes the
ledger lock itself while the send waits for its answer, which is only possible if the publish loop is NOT
holding it at network time. Post-fix, advance() commits its main txn FIRST, then publishes via the
per-post claim->network->finalize discipline (network lock-free)."""

from datetime import UTC, datetime

from tag_line_fakes import qualify_all

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, MomentState, Platform, Post, PostState
from fanops.pipeline import advance
from fanops.timeutil import iso_z
from tests.conftest import ledger_lock_is_free, on_zernio


def _persist_queued(cfg, pid="p1", cid="c1", when="2020-01-01T00:00:00Z"):
    f = cfg.clips / f"{cid}.mp4"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        # Materialize `mom_1`: the clip named it but the row was never added — a dangling ancestor production
        # cannot build. Harmless while the publish guard failed OPEN; publish_due now asks Ledger.can_promote,
        # which fails CLOSED. This test pins the LOCK property, so the lineage must not be what refuses it.
        led.add_moment(
            Moment(id="mom_1", parent_id="src_1", start=0.0, end=7.0, reason="worth posting", state=MomentState.clipped)
        )
        # Uploaded already: this test proves the LOCK property, not the uploader.
        led.add_clip(
            Clip(
                id=cid,
                parent_id="mom_1",
                path=str(f),
                state=ClipState.queued,
                media_url="https://media.zernio.com/m/v.mp4",
            )
        )
        led.add_post(
            Post(
                id=pid,
                parent_id=cid,
                account="a",
                account_id="98432",
                platform=Platform.instagram,
                caption="ship it",
                scheduled_time=when,
                state=PostState.queued,
                created_at="2026-06-01T00:00:00Z",
            )
        )


def test_advance_publishes_with_network_outside_the_lock(tmp_path, zernio):
    cfg = Config(tmp_path, env=zernio.env)
    on_zernio(cfg, "a/instagram", account_id="98432")
    _persist_queued(cfg, pid="p1", cid="c1", when=iso_z(datetime.now(UTC)))
    free = []

    def published():
        free.append(ledger_lock_is_free(cfg))
        leg = {"platform": "instagram", "status": "published", "platformPostUrl": "https://www.instagram.com/reel/AAA/"}
        return 201, {"id": "z1", "status": "published", "platforms": [leg]}

    zernio.answers["POST /posts"] = published
    qualify_all(cfg)  # U3: the post carries a complete tag line, so it ships
    advance(cfg, base_time="2026-06-02T18:00:00Z")
    assert free == [True]
    assert Ledger.load(cfg).posts["p1"].state is PostState.published
