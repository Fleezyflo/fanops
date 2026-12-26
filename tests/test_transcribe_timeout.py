"""The time limit of speech recognition grows with the video: a long one that was stopped at a fixed limit would never get
its transcript."""

from fanops.config import ASR_TIMEOUT_FACTOR, ASR_TIMEOUT_MIN, asr_timeout


def test_long_source_scales_with_length():
    assert asr_timeout(3480.0) == 3480.0 * ASR_TIMEOUT_FACTOR
    assert asr_timeout(3480.0) > ASR_TIMEOUT_MIN


def test_short_or_unknown_duration_uses_the_floor():
    assert asr_timeout(60.0) == ASR_TIMEOUT_MIN
    assert asr_timeout(None) == ASR_TIMEOUT_MIN
    assert asr_timeout(0.0) == ASR_TIMEOUT_MIN
