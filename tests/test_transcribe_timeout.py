# tests/test_transcribe_timeout.py — the whisper subprocess bound is duration-aware AND single-mode.
# Root bug it guards: a long source (e.g. 58min) blew the fixed 45min cap every pass -> never transcribed
# -> frozen at `catalogued` forever. The fix is to scale the budget to the source length so a long source
# actually finishes.
#
# M1 collapse + H10: transcribe_source may run INSIDE the ledger flock (pipeline reducer) with
# in_lock=True — adopt-or-defer on cold cache; whisper never shells under the flock. Out-of-lock
# callers (produce.run_all) use the default in_lock=False and run the full whisper subprocess under
# the per-(stage,source) stage_lock instead.
from pathlib import Path

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Source, SourceState
from fanops.transcribe_engine import _PREWARM_TIMEOUT_FACTOR, _WHISPER_TIMEOUT, _whisper_timeout


def test_long_source_scales_with_length():
    # a 58min (3480s) source gets a budget that covers it (the wedge fix): 3480*1.5 = 5220 > 2700.
    assert _whisper_timeout(3480.0) == 3480.0 * _PREWARM_TIMEOUT_FACTOR
    assert _whisper_timeout(3480.0) > _WHISPER_TIMEOUT


def test_short_or_unknown_duration_uses_the_floor():
    # a short / unknown / zero-duration source still gets at least the fixed floor — no tiny budget.
    assert _whisper_timeout(60.0) == _WHISPER_TIMEOUT
    assert _whisper_timeout(None) == _WHISPER_TIMEOUT
    assert _whisper_timeout(0.0) == _WHISPER_TIMEOUT


def test_repeated_whisper_timeouts_stop_auto_resume(tmp_path, monkeypatch):
    # MOL-481: after 3 timeout kills auto-resume stops (doom loop mitigation).
    monkeypatch.setenv("FANOPS_ISOLATE_VOCALS", "0")
    cfg = Config(root=tmp_path)
    path = str(tmp_path / "vid.mp4")
    Path(path).write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        # error_reason is display prose for the stage ladder (MOL-813 leave-it); stem policy is the meta flag.
        led.add_source(
            Source(
                id="s1",
                source_path=path,
                state=SourceState.error,
                error_reason="whisper timed out after 5400s (attempt 3/3)",
                meta={"transcribed": False, "whisper_timeout_attempts": 3, "preserve_vocals_on_retry": True},
            )
        )
    from fanops.artifacts import is_transient_error
    from fanops.log import get_logger
    from fanops.pipeline import reconcile_source_progress

    assert is_transient_error("whisper timed out after 5400s (attempt 3/3)") is False
    with Ledger.transaction(cfg) as led:
        reconcile_source_progress(led, cfg, get_logger(cfg))
    assert Ledger.load(cfg).sources["s1"].state is SourceState.error
