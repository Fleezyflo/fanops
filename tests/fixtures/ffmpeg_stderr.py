# tests/fixtures/ffmpeg_stderr.py — a failed ffmpeg run's stderr, and the run.log line that records it (U4a)
"""ffmpeg prints its version banner and build configuration first and the cause of a failure last. 254 is
AVERROR(ENOENT): the input file is not there. The banner alone is longer than the logged tail."""

import json

BANNER = (
    "ffmpeg version 7.1 Copyright (c) 2000-2024 the FFmpeg developers\n"
    + "  configuration: --prefix=/opt/homebrew --enable-shared --enable-gpl --enable-libx264\n" * 18
)
CAUSE = (
    "[in#0 @ 0x6000] Error opening input: No such file or directory\n"
    "Error opening input file /v/gone.mp4.\nError opening input files: No such file or directory\n"
)
STDERR = BANNER + CAUSE


def logged(cfg, outcome):
    """The run.log records with `outcome`."""
    if not cfg.log_path.exists():
        return []
    return [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["outcome"] == outcome]


def assert_tail(line, reason):
    """One error line for the failed run: its reason token, and the last 800 characters of stderr, which end
    with the cause and no longer reach back to the banner."""
    assert (line["stage"], line["level"], line["reason"]) == ("clip", "error", reason)
    tail = line["stderr_tail"]
    assert len(tail) == 800 and tail.rstrip().endswith("Error opening input files: No such file or directory")
    assert not tail.startswith("ffmpeg version")
