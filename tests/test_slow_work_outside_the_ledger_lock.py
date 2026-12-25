"""What takes long is done while the ledger is free: taking in a video, asking a provider (`test_produce.py` has the rest)."""

from functools import partial

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Platform, Post, PostState
from fanops.reconcile import reconcile_due
from tests.conftest import ledger_lock_is_free, on_zernio
from tests.fakes import FakeHost, probes


def test_ingest_stage_hash_copy_lock_free_and_dedup(tmp_path):
    """M05: sha256/copy2 lock-free; double-stage → one ledger row."""
    cfg = Config(root=tmp_path)
    cfg.inbox.mkdir(parents=True, exist_ok=True)
    drop = cfg.inbox / "clip.mp4"
    drop.write_bytes(b"same-bytes")

    cfg.host = FakeHost(run={"lsof": 1, "ffprobe": probes()})
    from fanops.ingest import _archive_staged, ingest_staged, stage_inbox_candidates

    assert ledger_lock_is_free(cfg)
    s1 = stage_inbox_candidates(cfg)
    assert ledger_lock_is_free(cfg)
    with Ledger.transaction(cfg) as led:
        led, c1 = ingest_staged(led, cfg, s1)
    _archive_staged(cfg, s1)
    assert c1.added == 1
    drop.write_bytes(b"same-bytes")
    s2 = stage_inbox_candidates(cfg)
    with Ledger.transaction(cfg) as led:
        led, c2 = ingest_staged(led, cfg, s2)
    _archive_staged(cfg, s2)
    assert c2.deduped == 1 and c2.added == 0
    assert len(Ledger.load(cfg).sources) == 1


def test_reconcile_liveness_branches_lock_free_and_applied(tmp_path, zernio):
    """M04: liveness enrichment runs lock-free; IG rests on Zernio's confirmation only."""
    cfg = Config(tmp_path, env=zernio.env)
    on_zernio(cfg, "cred/instagram")
    led = Ledger.load(cfg)
    for pid in ("ig_rest", "ig_park", "ig_failopen"):
        led.add_post(
            Post(
                id=pid,
                parent_id="c",
                account="@cred",
                account_id="1",
                platform=Platform.instagram,
                caption="x",
                state=PostState.needs_reconcile,
                submission_id=f"sub_{pid}",
                public_url="https://instagram.com/p/x",
            )
        )
    led.save()
    free = []

    def published(pid):
        free.append(ledger_lock_is_free(cfg))
        leg = {"platform": "instagram", "status": "published", "platformPostUrl": f"https://instagram.com/p/{pid}"}
        return 200, {"id": f"sub_{pid}", "status": "published", "platforms": [leg]}

    for pid in ("ig_rest", "ig_park", "ig_failopen"):
        zernio.answers[f"GET /posts/sub_{pid}"] = partial(published, pid)
    reconcile_due(cfg)
    assert free == [True] * 3
    again = Ledger.load(cfg)
    for pid in ("ig_rest", "ig_park", "ig_failopen"):
        assert again.posts[pid].state is PostState.published
