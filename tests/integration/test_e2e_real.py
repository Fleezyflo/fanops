import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from fanops.agentstep import gate_keys_for, latest_request_id, request_path, response_path
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import CaptionSet, MomentDecision, MomentHookDecision, PostState
from fanops.pipeline import advance
from fanops.speech_trust import real_transcript_signal

pytestmark = [pytest.mark.integration, pytest.mark.asr]

# Whisper model this test pins itself to (see _make_spoken_sample / the monkeypatch below).
# `tiny` is the smallest checkpoint (nightly caches the HF hub and pre-fetches it before the smoke); pinning it in-test
# means the golden path no longer depends on the operator remembering `FANOPS_WHISPER_MODEL=tiny`
# on the command line — forgetting it would let the default `turbo` try a >1GB download that
# fails on offline / air-gapped / TLS-proxied hosts, silently erroring the source and failing
# this test with a cryptic `assert 0 == 1` instead of a clear skip.
_PINNED_WHISPER_MODEL = "tiny"


def _skip_or_fail(reason: str) -> None:
    from tests._require_e2e import skip_or_fail

    skip_or_fail(reason)


def _have(*bins):
    return all(shutil.which(b) for b in bins)


def _make_spoken_sample(dst: Path) -> bool:
    """Render a short clip with REAL speech so whisper has something to transcribe.

    The TTS wav stays in a temp directory, not beside `dst`. A sibling sample.wav in the
    inbox is audio-only: ingest skips it (`no_video_stream`) and no moment is opened.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fanops-spoken-") as td:
        wav = Path(td) / "speech.wav"
        if shutil.which("say"):  # macOS
            subprocess.run(
                ["say", "-o", str(wav), "--data-format=LEF32@22050", "they slept on me. not anymore."], check=False
            )
        elif shutil.which("espeak"):
            subprocess.run(["espeak", "-w", str(wav), "they slept on me. not anymore."], check=False)
        else:
            return False
        if not wav.exists():
            return False
        # wide source so the 9:16 crop path is exercised
        # Full 8s video (audio is shorter; trailing video is silent) so an in-bounds moment pick
        # validates. -shortest would clamp the clip to the ~1.6s TTS and make a 4s pick out-of-bounds.
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=duration=8:size=1280x720:rate=30",
                "-i",
                str(wav),
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                "-t",
                "8",
                str(dst),
            ],
            check=False,
            capture_output=True,
        )
        return dst.exists()


def test_real_transcript_drives_moment_and_real_clip_renders(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_QUEUE_GATE", "0")  # pipeline must catalogue+advance, not hold pending
    if not _have("ffmpeg", "ffprobe"):
        _skip_or_fail("needs ffmpeg + ffprobe on PATH")
    from fanops.transcribe import _fw_available

    if not _fw_available():
        _skip_or_fail("needs the [asr] extra (faster-whisper) — no whisper-CLI fallback")
    # Pin tiny so the golden path does not try a >1GB large-v3 download.
    monkeypatch.setenv("FANOPS_ASR_MODEL", _PINNED_WHISPER_MODEL)
    monkeypatch.setenv("FANOPS_ASR_LANGUAGE", "en")
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "handle": "@mohflow.edits",
                        "account_id": "999",
                        "platforms": ["instagram", "tiktok"],
                        "status": "active",
                    }
                ]
            }
        )
    )
    if not _make_spoken_sample(cfg.inbox / "sample.mp4"):
        _skip_or_fail("no TTS available to synthesize speech")

    # pass 1: real whisper + real signals + real request
    s = advance(cfg, base_time="2026-06-02T18:00:00Z")
    assert s["awaiting"]["moments"] == 1
    src_id = next(iter(Ledger.load(cfg).sources))
    dotted = gate_keys_for(cfg, "moments", f"{src_id}.")
    pick_key = dotted[0] if dotted else src_id
    req = json.loads(request_path(cfg, "moments", pick_key).read_text())
    # THE KEY ASSERTION v1 could not make: REAL whisper ran on REAL audio and produced a REAL,
    # substantive transcript (not a fake/empty/stub one). We assert that CONTRACT — structure +
    # substance — via real_transcript_signal, NOT a single literal token. The old check
    # (`"slept" in joined`) over-specified one word that survived macOS `say` but not the Linux
    # CI's espeak vocoder (whisper-tiny hears espeak's sample as "Nice lap, Tommy, not anymore.").
    # See tests/test_e2e_transcript_assertion.py for the per-vocoder RED/GREEN proof.
    assert real_transcript_signal(req["transcript"]), (
        f"expected a real, substantive whisper transcript, got: {req['transcript']}"
    )
    from fanops.speech_trust import segment_trusted

    trusted = [s for s in req["transcript"] if segment_trusted(s, src_lang="en")]
    assert trusted, f"no full-trust segment: {req['transcript']}"
    seg = trusted[0]

    # answer the PICK gate (pass 1) with a written MomentDecision
    rid = latest_request_id(cfg, "moments", pick_key)
    response_path(cfg, "moments", pick_key).write_text(
        MomentDecision(
            source_id=src_id,
            request_id=rid,
            picks=[
                {
                    "start": float(seg["start"]),
                    "end": float(seg["end"]),
                    "reason": "the line",
                    "transcript_excerpt": (seg.get("text") or ""),
                }
            ],
        ).model_dump_json()
    )

    # M1b: ingesting the pick lands picks_decided + opens the per-pick frame-seeing hook gate (real
    # ffmpeg extracts the window stills) — NO clip renders yet (render keys on `decided`).
    s = advance(cfg, base_time="2026-06-02T18:00:00Z")
    assert s["clips"] == 0 and s["awaiting"]["moment_hooks"] >= 1
    hook_keys = gate_keys_for(cfg, "moment_hooks", f"{src_id}.")
    hook_key = hook_keys[0]
    hrid = latest_request_id(cfg, "moment_hooks", hook_key)
    response_path(cfg, "moment_hooks", hook_key).write_text(
        MomentHookDecision(request_id=hrid, hook="wait for the line").model_dump_json()
    )

    # answering the hook gate promotes the moment to decided -> real ffmpeg cut + reframe -> request captions
    s = advance(cfg, base_time="2026-06-02T18:00:00Z")
    assert s["clips"] >= 1
    led = Ledger.load(cfg)
    clip = next(iter(led.clips.values()))
    # the rendered file is a real, vertical mp4
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            clip.path,
        ],
        capture_output=True,
        text=True,
    )
    assert "1080,1920" in out.stdout.replace(" ", "")

    # answer captions for both surfaces, publish in dryrun (past base => due)
    clip_id = clip.id
    rid2 = latest_request_id(cfg, "captions", clip_id)
    response_path(cfg, "captions", clip_id).write_text(
        CaptionSet(
            request_id=rid2,
            items=[
                {"surface": "mohflow.edits/instagram", "caption": "no warning. just impact."},
                {"surface": "mohflow.edits/tiktok", "caption": "wait for it."},
            ],
        ).model_dump_json()
    )
    s = advance(cfg, base_time="2020-01-01T00:00:00Z")
    # post-approval gate: the 2 posts are born awaiting_approval -> an unattended advance publishes none.
    assert s["posts"] == 2 and s["published"] == 0
    # operator approves both. dryrun-boundary (M1): a dryrun (not-live) post is built + approved +
    # scheduled but NEVER enters distribution — so the next pass publishes NOTHING and both posts stay
    # `queued` (held at the processing<->distribution seam), never a phantom `published` row. This golden
    # path proves the full real-toolchain pipeline UP TO the boundary; the live publish rail is covered by
    # the live publish/track integration tests.
    with Ledger.transaction(cfg) as led:
        for pid in list(led.posts):
            led.approve_post(pid, now_iso="2020-01-01T00:00:00Z")
    s = advance(cfg, base_time="2020-01-01T00:00:00Z")
    assert s["published"] == 0
    led = Ledger.load(cfg)
    assert all(p.state is PostState.queued for p in led.posts.values())  # held at the boundary, not distributed
    assert not any((p.public_url or "").startswith("dryrun://") for p in led.posts.values())  # no phantom url
