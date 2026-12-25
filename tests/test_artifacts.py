"""What the files on disk say about the work on a video (`artifacts`)."""

import json

from fanops.artifacts import stage_files, transcript_sidecar_path, written_at
from fanops.config import Config
from fanops.models import Source, SourceState
from fanops.signals import _SIDECAR_V
from tests.fixtures.speech_segments import talk_seg


def _made(cfg, src, *segments):
    """Every step of the video has left its file."""
    files = {
        "transcripts/vid.json": json.dumps({"language": "en", "segments": list(segments)}),
        f"signals/{src.id}.json": json.dumps({"v": _SIDECAR_V, "peaks": [], "duration": 10.0}),
        f"framing/{src.id}.detect.json": "{}",
        f"keyframes/{src.id}/abc/kf_0.jpg": "a still",
    }
    for name, text in files.items():
        (cfg.agent_io / name).parent.mkdir(parents=True, exist_ok=True)
        (cfg.agent_io / name).write_text(text)


def test_the_files_say_which_steps_are_done(tmp_path):
    cfg = Config(tmp_path)
    src = Source(id="src_1", source_path="/v/vid.mp4", state=SourceState.error)
    assert stage_files(cfg, src) == {}
    _made(cfg, src, talk_seg("a line", start=0, end=1))
    files = stage_files(cfg, src)
    assert list(files) == ["transcribe", "signals", "framing", "keyframes"]
    assert files["transcribe"] == transcript_sidecar_path(cfg, src.source_path)
    assert list(written_at(files)) == list(files) and written_at(files)["signals"].endswith("+00:00")
    (cfg.agent_io / "signals" / "src_1.json").write_text('{"v": 1, "peaks": []}')  # of an older version
    assert list(stage_files(cfg, src)) == ["transcribe", "framing", "keyframes"]


def test_nothing_counts_without_a_transcript_that_can_be_used(tmp_path):
    """This one does not say how sure speech recognition was, so the video is transcribed again."""
    cfg = Config(tmp_path)
    src = Source(id="src_1", source_path="/v/vid.mp4", state=SourceState.error)
    _made(cfg, src, {"start": 0, "end": 1, "text": "an old line"})
    assert stage_files(cfg, src) == {}
