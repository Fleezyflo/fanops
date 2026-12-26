# tests/test_fwrun.py — JSON-shaping primitives of fanops._fwrun (real helpers, no _load_model patch).
# transcribe_to_json loads faster-whisper; unit CI does not install [asr]. The write-path of
# <stem>.json + ledger adopt is pinned through transcribe_source + subprocess argv in test_transcribe.py.
from types import SimpleNamespace

import pytest

import fanops._fwrun as fwrun


class _FakeWord:
    def __init__(self, word, start, end):
        self.word = word
        self.start = start
        self.end = end


@pytest.mark.parametrize(
    ("word", "start", "end"),
    [
        # faster-whisper can emit a word with null start/end (mirrors the openai-whisper null-ts case the
        # overlay already None-guards). Never float(None).
        pytest.param("x", None, None, id="null_timestamps_are_preserved"),
        pytest.param(" الستارة", 0.5, 1.4, id="serializes_numeric_timings"),
    ],
)
def test_word_keeps_its_timings(word, start, end):
    w = fwrun._word(_FakeWord(word, start, end))
    assert w == {"word": word, "start": start, "end": end}


def test_a_line_says_how_sure_whisper_was_of_it():
    sure = {"avg_logprob": -0.42, "no_speech_prob": 0.08, "compression_ratio": 1.6}
    line = SimpleNamespace(start=0, end=2, text="hi", words=[_FakeWord("hi", 0.5, 1.4)], **sure)
    words = [{"word": "hi", "start": 0.5, "end": 1.4}]
    assert fwrun._segment(line) == {"start": 0.0, "end": 2.0, "text": "hi", "words": words, **sure}
    line.words = None
    assert "words" not in fwrun._segment(line)
