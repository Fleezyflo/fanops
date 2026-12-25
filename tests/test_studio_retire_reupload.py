"""A video that comes in again after it was retired: the Make page says so and names the way back."""

import hashlib
import io

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.media_probe import sha256_of
from fanops.models import Clip, ClipState, Moment, Source, SourceState
from tests.conftest import ingest_drops
from tests.fakes import FakeHost, probes


def _client(cfg):
    from fanops.studio.app import create_app

    return create_app(cfg).test_client()


def test_preview_retire_cascade_counts_deletions(tmp_path):
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="src_x", source_path="/x.mp4", sha256="d"))
    for i in range(3):
        led.add_moment(Moment(id=f"m{i}", parent_id="src_x", content_token=f"t{i}", start=0, end=2, reason="a"))
        led.add_clip(Clip(id=f"c{i}", parent_id=f"m{i}", path=f"/c{i}.mp4", state=ClipState.rendered))
    prev = led.preview_retire_cascade("src_x")
    assert prev["delete_moments"] == 3 and prev["delete_clips"] == 3 and prev["retire_moments"] == 0


def test_ingest_retired_sha_dedup_surfaces_match(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path)
    cfg.inbox.mkdir(parents=True, exist_ok=True)
    vid = cfg.inbox / "again.mp4"
    vid.write_bytes(b"SAME_BYTES")
    digest = sha256_of(vid)
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(id="src_old", source_path=str(cfg.sources / "src_old.mp4"), state=SourceState.retired, sha256=digest)
        )
    cfg.host = FakeHost(run={"lsof": 1, "ffprobe": probes(1920, 1080, 10.0)})
    led, counts = ingest_drops(Ledger.load(cfg), cfg)
    assert counts.retired_dedup == ["src_old"]
    assert counts.added == 0 and counts.deduped == 1


def test_a_retired_video_that_is_uploaded_again_names_the_way_back(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path)
    digest = hashlib.sha256(b"REUPLOAD").hexdigest()
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_ret", source_path="/r.mp4", state=SourceState.retired, sha256=digest))
    cfg.host = FakeHost(run={"lsof": 1, "ffprobe": probes()})
    r = _client(cfg).post("/run/upload", data={"files": (io.BytesIO(b"REUPLOAD"), "dup.mp4")})
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "src_ret" in body and "retired" in body.lower() and "Reset" in body
    assert Ledger.load(cfg).sources["src_ret"].state is SourceState.retired
    assert len(Ledger.load(cfg).sources) == 1
