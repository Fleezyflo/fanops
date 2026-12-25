# tests/test_framing_stage_lock.py
"""M2 — framing.detect_window is bracketed by a per-(stage='framing', source_id) stage_lock so two
concurrent calls for the same source run the detection ONCE. Before M2 both callers raced past the
cache check (no sidecar on disk yet), both ran the OpenCV detection, the last writer won the
sidecar write, and the first run's compute was silently lost.

The fix mirrors M1's transcribe lock: enter the stage_lock, re-check the in-memory cache + on-disk
sidecar inside the lock, return early on hit. The slow OpenCV pass only ever runs once per
(source, window).

Mutation-proof: removing the stage_lock acquire from detect_window makes
test_concurrent_detect_window_runs_once fail (two detection passes observed)."""

import threading
import time

from fanops import framing
from fanops.config import Config
from tests.test_framing_grid_fusion import _FaceCV2, _TwoFaceDet
from tests.test_keyframes_cache import _fake_ffmpeg


class _Src:
    """Minimal stand-in for fanops.models.Source — detect_window only reads .id + .source_path."""

    def __init__(self, id_, source_path):
        self.id = id_
        self.source_path = source_path


def _host(cfg, seconds: float = 0.0):
    """ffmpeg leaves four frames after `seconds`, and each shows two faces."""
    captured: list = []
    run = _fake_ffmpeg(captured)

    def slow(cmd, **kw):
        done = run(cmd, **kw)
        time.sleep(seconds)
        return done

    cfg.host.run = slow
    cfg.host.faces = framing._FramingRuntime(_FaceCV2(), _TwoFaceDet())
    return captured


def test_concurrent_detect_window_runs_once(tmp_path):
    cfg = Config(root=tmp_path)
    src = _Src("src_lock_race", str(tmp_path / "src.mp4"))
    (tmp_path / "src.mp4").write_bytes(b"")

    captured = _host(cfg, 0.3)
    results: dict[int, dict | None] = {}

    def race(tid):
        results[tid] = framing.detect_window(cfg, src, start=1.0, end=2.0)

    t1 = threading.Thread(target=race, args=(1,))
    t2 = threading.Thread(target=race, args=(2,))
    t1.start()
    time.sleep(0.05)
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert len(captured) == 1, "both callers read the video"
    assert results[1] is not None and results[1] == results[2]


def test_sidecar_short_circuits_in_lock_path(tmp_path):
    # A pre-existing sidecar (one window cached) makes the second-window detect_window run still
    # only spawn extraction ONCE (for the new window). Pins the in-lock re-check.
    cfg = Config(root=tmp_path)
    src = _Src("src_warm_window", str(tmp_path / "src.mp4"))
    (tmp_path / "src.mp4").write_bytes(b"")
    calls = _host(cfg)

    # First window populates the sidecar.
    stats_a = framing.detect_window(cfg, src, start=1.0, end=2.0)
    assert stats_a is not None
    # Second identical call — must NOT re-extract (sidecar hit).
    stats_b = framing.detect_window(cfg, src, start=1.0, end=2.0)
    assert stats_b == stats_a
    assert len(calls) == 1, f"sidecar re-check inside lock failed: {len(calls)} extractions"

    # Different window -> one more extraction.
    framing.detect_window(cfg, src, start=3.0, end=4.0)
    assert len(calls) == 2
