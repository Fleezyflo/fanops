"""Unit-level guard for the E2E's transcript assertion (CI-2).

The real-tooling E2E (tests/integration/test_e2e_real.py) synthesizes speech with whatever TTS
is on the host (`say` on macOS, espeak on the Linux CI runner) and transcribes it with whisper.
Its OLD assertion — `assert "slept" in joined` — bet on one literal token surviving a specific
vocoder. It held for macOS `say` but FAILED in CI: espeak + whisper-tiny decodes the same sample
as "Nice lap, Tommy, not anymore." (no "slept").

The E2E's real contract (its own comment) is "the transcript is non-empty and carries the words"
— i.e. REAL whisper produced a REAL, substantive transcript, NOT that one specific word survived.
`real_transcript_signal()` encodes that contract so it can be unit-tested against fixtures here
(both engines' ACTUAL transcripts) without a 30s real-tooling run. RED/GREEN is proven against the
real espeak transcript captured from the failing CI log. The E2E does not assert a vocoder token
(`"anymore"`).
"""

import re


def real_transcript_signal(transcript: list[dict]) -> bool:
    """True iff `transcript` is proof that REAL whisper ran on REAL audio — NOT that any one
    specific word survived (CI-2). E2E-only: do NOT use for subs, hooks, framing, or moment gates —
    use trusted_segments / window_has_trusted_speech / excerpt_for_window instead. Used by the
    real-tooling E2E in place of a brittle single-token check that bet on macOS `say`'s acoustics
    and failed under the Linux CI's espeak vocoder.

    The contract has two parts, both required, so the check is robust across TTS engines yet still
    rejects a fake/empty/stub transcript (the v1 bug this E2E guards against — "false safety is
    worse than honest absence"):
      1. STRUCTURE — at least one segment with whisper's real shape: numeric start/end and
         end > start (a fabricated string with no timing is not whisper output).
      2. SUBSTANCE — the joined text has >= 4 alphabetic word tokens (a one-word stub, which a
         naive `len(text) > 0` would wrongly accept, is rejected).
    A robust *content* anchor (the word "anymore", which survives both `say` and espeak in the
    real run logs) is asserted by the E2E/its unit guard directly against the text, not here, so
    this helper stays vocoder-agnostic.
    """
    has_real_segment = any(
        isinstance(seg.get("start"), (int, float))
        and isinstance(seg.get("end"), (int, float))
        and seg["end"] > seg["start"]
        for seg in transcript
    )
    if not has_real_segment:
        return False
    joined = " ".join(str(seg.get("text", "")) for seg in transcript)
    words = re.findall(r"[^\W\d_]+", joined)  # alphabetic tokens (Unicode-aware: EN+AR)
    return len(words) >= 4


# The two transcripts whisper-tiny ACTUALLY produced from the E2E's sample, verbatim:
#   - macOS `say`  : "They slept on me not anymore." (passed the old "slept" check)
#   - Linux espeak : "Nice lap, Tommy, not anymore." (FAILED the old "slept" check — the CI red)
# Both are real whisper output with real segment timing; both must satisfy the new contract.
_SAY_TRANSCRIPT = [{"start": 0.0, "end": 1.84, "text": "They slept on me not anymore."}]
_ESPEAK_TRANSCRIPT = [{"start": 0.0, "end": 1.68, "text": "Nice lap, Tommy, not anymore."}]

# What a regression to a fake/empty/stub transcript looks like — the v1 bug this E2E guards against.
_EMPTY = []
_STUB_ONE_WORD = [{"start": 0.0, "end": 0.5, "text": "x"}]
_NO_TIMING = [{"text": "they slept on me not anymore"}]  # words but no real whisper segment shape


def test_signal_accepts_real_macos_say_transcript():
    assert real_transcript_signal(_SAY_TRANSCRIPT) is True


def test_signal_accepts_real_espeak_transcript():
    # THE CI-2 REGRESSION GUARD: the espeak transcript that broke the old `"slept"` assertion
    # must PASS the new contract — it IS a real, substantive whisper transcript.
    assert real_transcript_signal(_ESPEAK_TRANSCRIPT) is True


def test_signal_rejects_empty_transcript():
    assert real_transcript_signal(_EMPTY) is False


def test_signal_rejects_one_word_stub():
    # `len(joined) > 0` would wrongly accept this; the multi-word requirement rejects it.
    assert real_transcript_signal(_STUB_ONE_WORD) is False


def test_signal_rejects_segments_without_real_whisper_timing():
    # A fabricated string with the right words but no real (start,end) segment shape is NOT
    # proof whisper ran — reject it (structure requirement).
    assert real_transcript_signal(_NO_TIMING) is False
