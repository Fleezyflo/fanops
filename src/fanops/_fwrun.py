"""Hear one file with faster-whisper: `python -m fanops._fwrun`. It is a program of its own, so that one that hangs can
be ended (`transcribe_engine`). It runs on this Mac's processor and needs the extra `asr`.

It writes a JSON file named after the input: the language, and the lines with their times, their words, and how sure
the model was. Whatever goes wrong ends it with an error, never with an empty transcript."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from fanops.config import certifi_ssl_env
from fanops.host import Host
from fanops.models import Segment, Transcript, Word


def _certifi_env() -> None:
    certifi_ssl_env(os.environ)  # to download the model, which Python on a Mac may not trust the server for


def _load_model(model: str) -> Any:
    """The model, with int8 numbers: fast enough without a graphics card."""
    return Host(os.environ).package("faster_whisper").WhisperModel(model, device="cpu", compute_type="int8")


def _segment(s: Any) -> Segment:
    """A line as faster-whisper gives it, and how sure it was of it."""
    line: Segment = {
        "start": float(s.start),
        "end": float(s.end),
        "text": s.text,
        "avg_logprob": float(s.avg_logprob),
        "no_speech_prob": float(s.no_speech_prob),
        "compression_ratio": float(s.compression_ratio),
    }
    if s.words:
        line["words"] = [_word(w) for w in s.words]
    return line


def _word(w: Any) -> Word:
    """A word and its times, which can be missing."""
    return {
        "word": w.word,
        "start": (None if w.start is None else float(w.start)),
        "end": (None if w.end is None else float(w.end)),
    }


def transcribe_to_json(audio: str, out_dir: str, model: str, language: str | None) -> str:
    """Hear `audio` and write `<out_dir>/<its name>.json`, whole or not at all. Returns its path.

    `language` is one language, or nothing: then it is found out. With several, such as "en,ar", it is found out for
    each line, and may be one that is not in the list. `overlay._scrub_caption_text` takes such lines out of the
    picture. Silence is left out, and a line is not guessed from the one before it, so that one bad line does not
    repeat itself."""
    wm = _load_model(model)
    langs = [x for x in (language or "").replace(",", " ").split() if x]
    multi = len(langs) > 1
    segments, info = wm.transcribe(
        audio,
        language=(None if multi else (langs[0] if langs else None)),
        multilingual=multi,
        word_timestamps=True,
        task="transcribe",
        vad_filter=True,
        condition_on_previous_text=False,
    )
    said: Transcript = {"language": info.language, "segments": [_segment(s) for s in segments]}
    js = Path(out_dir) / f"{Path(audio).stem}.json"
    js.parent.mkdir(parents=True, exist_ok=True)
    tmp = js.with_suffix(js.suffix + ".tmp")
    tmp.write_text(json.dumps(said, ensure_ascii=False))
    os.replace(str(tmp), str(js))
    return str(js)


def main(argv: list[str] | None = None) -> int:
    _certifi_env()
    p = argparse.ArgumentParser(prog="fanops._fwrun")
    p.add_argument("--model", required=True)
    p.add_argument("--language", default="")
    p.add_argument("--output_dir", required=True)
    p.add_argument("audio")
    a = p.parse_args(argv)
    transcribe_to_json(a.audio, a.output_dir, a.model, a.language or None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
