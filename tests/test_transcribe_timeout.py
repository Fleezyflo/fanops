"""The time limit of speech recognition grows with the video: a long one that was stopped at a fixed limit would never get
its transcript."""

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
