import json
import subprocess
from pathlib import Path

import pytest

from fanops.clip import _build_ass_text, render_moment
from fanops.clip_ffmpeg import ffmpeg_clip_cmd
from fanops.config import Config
from fanops.ids import child_id
from fanops.ledger import Ledger
from fanops.models import Batch, ClipState, Moment, MomentState, Source
from fanops.reframe_vf import reframe_filter
from fanops.render_fingerprint import (
    _REFRAME_GEOM_V,
    _render_fingerprint,
    _render_fingerprint_payload,
    fingerprint_of_payload,
    fingerprint_payload_bytes,
)
from fanops.window_math import fit_window
from tests.fakes import FakeHost, video_tools, writes
from tests.fixtures.ffmpeg_stderr import STDERR, assert_tail, logged
from tests.fixtures.speech_segments import LOW_LOGPROB, MUSIC_HALLUC, talk_seg


@pytest.fixture(autouse=True)
def _cv_off(monkeypatch):
    # M3d: creative_variation now DEFAULTS ON, but render_moment burns the MOMENT hook into the SHARED clip
    # only on the OFF path (ON -> hook=None, per-surface hooks own the burn at crosspost). This file tests
    # that shared-clip render path, so pin OFF; an ON-path test would set FANOPS_CREATIVE_VARIATION=1 itself.
    monkeypatch.setenv("FANOPS_CREATIVE_VARIATION", "0")


def _vf_of(cmd: list[str]) -> str:
    """Return the value passed to the (last) -vf flag in an ffmpeg cmd list."""
    return cmd[cmd.index("-vf") + 1]


def test_ffmpeg_clip_cmd_submicrosecond_window_avoids_scientific_notation():
    # L02: ffmpeg -ss/-to args must stay decimal (never scientific notation) for sub-microsecond windows.
    cmd = ffmpeg_clip_cmd("/s/x.mp4", "/o/c.mp4", 0.0000001, 0.0000002, "9:16", src_w=1920, src_h=1080)
    joined = " ".join(cmd)
    assert "e-" not in joined.lower() and "e+" not in joined.lower()
    assert "0.000" in joined


def test_clip_cmd_seek_is_output_relative_and_reframes():
    cmd = ffmpeg_clip_cmd("/s/x.mp4", "/o/c.mp4", 1.5, 8.0, "9:16", src_w=1920, src_h=1080)
    # -ss BEFORE -i (fast seek), -to AFTER -i (output-relative, version-stable)
    assert cmd.index("-ss") < cmd.index("-i") < cmd.index("-to")
    assert "1.500" in cmd and "6.500" in cmd  # -to is output-relative DURATION (end-start), not absolute end
    assert "8.0" not in cmd  # FIX F39: absolute end must NOT be emitted (caused version-fragile cuts)
    assert any("crop" in p or "scale" in p for p in cmd)
    assert cmd[-1] == "/o/c.mp4"


def test_reframe_filter_handles_vertical_source():
    # wide source -> width-crop to 9:16; already-vertical -> scale-only, never a crop.
    assert reframe_filter("9:16", 1920, 1080) == "crop=ih*1080/1920:ih,scale=1080:1920,setsar=1"
    assert reframe_filter("9:16", 1080, 1920) == "scale=1080:1920,setsar=1"


# ---- Theme 2: upper-third crop bias (aware reframe), default-OFF, byte-identical when off ----


def test_reframe_filter_top_bias_off_is_byte_identical():
    # Default (top_bias=False) must equal today's reframe across every aspect + source shape.
    for aspect in ("9:16", "1:1", "16:9"):
        for w, h in ((1080, 1920), (1920, 1080), (1080, 1080), (0, 0)):
            assert reframe_filter(aspect, w, h, top_bias=True) is not None  # callable with the new kw
            assert reframe_filter(aspect, w, h, top_bias=False) == reframe_filter(aspect, w, h)


def test_reframe_filter_top_bias_lifts_a_vertical_height_crop():
    # A vertical source -> 1:1 target crops HEIGHT; the centered crop cuts the top (heads). top_bias
    # offsets the crop window UP (keeps headroom) — an explicit y offset, not the ffmpeg-default centre.
    centered = reframe_filter("1:1", 1080, 1920)
    biased = reframe_filter("1:1", 1080, 1920, top_bias=True)
    assert biased != centered
    assert ":0:" in biased and "/4" in biased  # upper-biased crop x=0, y=(leftover)/4
    assert biased.startswith("crop=iw:iw*1080/1080")


def test_reframe_filter_top_bias_noop_on_scale_only_and_width_crop():
    # 9:16->9:16 is scale-only (no crop); a wide source -> tall target crops WIDTH (full height kept).
    # Neither decapitates vertically, so top_bias leaves both byte-identical.
    assert reframe_filter("9:16", 1080, 1920, top_bias=True) == reframe_filter("9:16", 1080, 1920)
    assert reframe_filter("9:16", 1920, 1080, top_bias=True) == reframe_filter("9:16", 1920, 1080)


def test_ffmpeg_clip_cmd_threads_top_bias():
    cmd = ffmpeg_clip_cmd("/s/x.mp4", "/o/c.mp4", 1.5, 8.0, "1:1", src_w=1080, src_h=1920, top_bias=True)
    assert reframe_filter("1:1", 1080, 1920, top_bias=True) in _vf_of(cmd)
    # default (no top_bias) stays exactly today's centered reframe
    plain = ffmpeg_clip_cmd("/s/x.mp4", "/o/c.mp4", 1.5, 8.0, "1:1", src_w=1080, src_h=1920)
    assert _vf_of(plain) == reframe_filter("1:1", 1080, 1920)


def test_render_fingerprint_includes_top_bias():
    # Toggling aware-reframe on an already-rendered clip MUST bust the Phase D warm-skip (a different
    # crop is different bytes) — so the fingerprint depends on the bias.
    from fanops.render_fingerprint import _render_fingerprint

    base = _render_fingerprint("/s.mp4", 0.0, 10.0, "1:1", 1080, 1920, "")
    biased = _render_fingerprint("/s.mp4", 0.0, 10.0, "1:1", 1080, 1920, "", top_bias=True)
    assert base != biased
    assert _render_fingerprint("/s.mp4", 0.0, 10.0, "1:1", 1080, 1920, "", top_bias=False) == base  # off == today


def _seeded(tmp_path, *, run=None, env=None, source=None, **moment):
    """A Mac whose programs are `run` (by default an ffmpeg that works), and a ledger with one decided moment:
    seconds 10 to 28 of a wide two-minute video, unless `source` and `moment` say otherwise."""
    host = FakeHost(run=run or video_tools())
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0", **(env or {})}, host=host)
    led = Ledger.load(cfg)
    video = {"id": "src_1", "source_path": str(cfg.sources / "src_1.mp4"), "width": 1920, "height": 1080}
    led.add_source(Source(**{**video, "duration": 120.0, **(source or {})}))
    window = {"id": "mom_1", "parent_id": "src_1", "start": 10, "end": 28, "reason": "r"}
    led.add_moment(Moment(**{**window, "state": MomentState.decided, **moment}))
    return cfg, led, host


def _words(argv, flag):
    """What follows each `flag` in a command."""
    return [argv[i + 1] for i, word in enumerate(argv) if word == flag]


def test_render_moment_applies_top_bias_when_enabled(tmp_path):
    cfg, led, host = _seeded(tmp_path, env={"FANOPS_AWARE_REFRAME": "1"}, source={"width": 1080, "height": 2400})
    render_moment(led, cfg, "mom_1")
    assert "/4" in _vf_of(host.ran[0])  # the biased crop reached ffmpeg


def test_render_moment_creates_the_moments_one_clip(tmp_path):
    cfg, led, _ = _seeded(tmp_path)
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.parent_id == "mom_1" and clip.state is ClipState.rendered
    assert list(led.clips) == [clip.id] == [child_id("clip", "mom_1", "9:16")]  # the name every stored clip has
    assert led.moments["mom_1"].state is MomentState.clipped


RANGES = pytest.mark.parametrize("segments", [[], [(2.0, 8.0), (20.0, 26.0)]], ids=["one range", "two ranges"])


@RANGES
def test_a_short_file_is_not_a_clip(tmp_path, segments):
    """ffmpeg can exit 0 and leave half a clip, for example of a video file that breaks off."""
    cfg, led, _ = _seeded(tmp_path, run=video_tools(lambda cut: cut / 2), start=2, end=14, segments=segments)
    earlier = cfg.clips / f"{child_id('clip', 'mom_1', '9:16')}.mp4"
    earlier.parent.mkdir(parents=True, exist_ok=True)
    earlier.write_bytes(b"EARLIER")
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.error
    assert clip.error_reason == "length_mismatch: 6.00 s instead of 12.00 s"
    [line] = logged(cfg, "length_mismatch")
    assert (line["unit_id"], line["level"], line["expected"], line["measured"]) == (clip.id, "error", "12.00", "6.00")
    assert earlier.read_bytes() == b"EARLIER"  # the short file replaced nothing
    assert led.moments["mom_1"].state is MomentState.decided  # the next pass tries again


@RANGES
def test_a_clip_may_miss_its_window_by_a_few_frames(tmp_path, segments):
    cfg, led, _ = _seeded(tmp_path, run=video_tools(lambda cut: cut - 0.4), start=2, end=14, segments=segments)
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered and Path(clip.path).read_text() == "11.600"


@RANGES
def test_without_ffprobe_a_clip_waits(tmp_path, segments):
    cfg, led, _ = _seeded(tmp_path, run={**video_tools(), "ffprobe": None}, start=2, end=14, segments=segments)
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.error and clip.error_reason == "toolchain missing: ffprobe"
    assert led.moments["mom_1"].state is MomentState.decided


def test_render_moment_records_error_on_ffmpeg_failure(tmp_path):
    boom = subprocess.CompletedProcess([], 1, stdout="", stderr="boom: no such file")  # and it writes no file
    cfg, led, _ = _seeded(tmp_path, run={"ffmpeg": boom})
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.error
    assert clip.error_reason == "ffmpeg rc=1"  # the short token; ffmpeg's words go to run.log
    [line] = logged(cfg, "render_failed")
    assert "boom" in line["stderr_tail"]
    assert clip.id in led.clips
    # moment must NOT advance to clipped on failure (so a re-run retries)
    assert led.moments["mom_1"].state is MomentState.decided


def test_a_failed_render_logs_its_stderr_tail(tmp_path):
    """Before U4a the clip's error_reason held the first 180 characters of stderr (the banner, never the cause)
    and run.log had no line for the failure."""
    gone = subprocess.CompletedProcess([], 254, stdout="", stderr=STDERR)
    cfg, led, _ = _seeded(tmp_path, run={"ffmpeg": gone})
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.error and clip.error_reason == "ffmpeg rc=254"
    [line] = logged(cfg, "render_failed")
    assert line["unit_id"] == clip.id
    assert_tail(line, "ffmpeg rc=254")
    assert led.moments["mom_1"].state is MomentState.decided


def test_render_moment_records_error_on_empty_output(tmp_path):
    # ffmpeg RAN (rc=0) but wrote a 0-BYTE mp4 (truncated/failed mux). An empty clip marked `rendered` advances the
    # moment to `clipped` and blows up later in crosspost media-upload — fail-safe instead: ClipState.error, moment
    # stays `decided` (retriable).
    cfg, led, _ = _seeded(tmp_path, run={"ffmpeg": writes(b"")})
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.error
    assert clip.id in led.clips
    assert led.moments["mom_1"].state is MomentState.decided  # empty output is NOT a successful clip


def test_render_moment_records_error_when_ffmpeg_absent(tmp_path):
    # ffmpeg off PATH -> the start raises FileNotFoundError. This must fail-safe exactly like the nonzero-rc branch:
    # record ClipState.error and leave the moment at `decided` so the existing re-render path retries when ffmpeg
    # returns — NOT a raised exception (which the pipeline would quarantine into the terminal MomentState.error).
    cfg, led, _ = _seeded(tmp_path, run={"ffmpeg": None})
    led, clip = render_moment(led, cfg, "mom_1")  # must NOT raise
    assert clip.state is ClipState.error
    assert "toolchain missing: ffmpeg" in (clip.error_reason or "")
    assert clip.id in led.clips
    # moment stays retriable (NOT MomentState.error, NOT clipped) — re-run renders again
    assert led.moments["mom_1"].state is MomentState.decided


def test_ffmpeg_clip_cmd_appends_extra_vf():
    # extra_vf is chained AFTER the reframe with a comma; default None keeps old behavior.
    cmd = ffmpeg_clip_cmd("/s/x.mp4", "/o/c.mp4", 1.5, 8.0, "9:16", src_w=1920, src_h=1080, extra_vf="subtitles=x.ass")
    vf = _vf_of(cmd)
    assert vf.endswith(",subtitles=x.ass")  # reframe first, then the chained filter
    assert reframe_filter("9:16", 1920, 1080) in vf  # reframe still present, un-mangled
    # default None == old behavior: exactly the reframe, no trailing comma/filter
    plain = ffmpeg_clip_cmd("/s/x.mp4", "/o/c.mp4", 1.5, 8.0, "9:16", src_w=1920, src_h=1080)
    assert _vf_of(plain) == reframe_filter("9:16", 1920, 1080)


def test_render_never_burns_transcript_even_with_trusted_segments(tmp_path):
    said = [
        talk_seg("trusted line here", start=0.0, end=3.0),
        {**MUSIC_HALLUC, "start": 3.0, "end": 6.0, "text": "background noise"},
    ]
    burn = {"FANOPS_BURN_SUBS": "1"}
    cfg, led, host = _seeded(tmp_path, env=burn, source={"transcript": said, "language": "en"}, start=0, end=7, hook="")
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered
    assert "subtitles=" not in _vf_of(host.ran[0])
    assert not list(cfg.clips.glob("*.ass"))


@pytest.mark.parametrize(
    ("global_on", "batch_burn"),
    [
        # Batch burn_subs=True no longer forces transcript burn — hookless -> clean clip.
        pytest.param(False, True, id="true_does_not_restore_transcript_burn"),
        pytest.param(True, False, id="false_suppresses_transcript"),
        pytest.param(True, None, id="without a word from the batch"),
    ],
)
def test_a_batch_never_burns_the_transcript(tmp_path, global_on, batch_burn):
    """Hookless, so the only on-screen text in play is the transcript."""
    source = {"batch_id": "b_1", "transcript": [talk_seg("hello world", start=0.0, end=3.0)]}
    env = {"FANOPS_BURN_SUBS": "1" if global_on else "0"}
    cfg, led, host = _seeded(tmp_path, env=env, source=source, start=0, end=7, hook="")
    led.add_batch(Batch(id="b_1", name="b", burn_subs=batch_burn))
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered
    assert _vf_of(host.ran[0]) == reframe_filter("9:16", 1920, 1080)
    assert not list(cfg.clips.glob("*.ass"))


def test_hook_burn_failed_false_for_clean_clip(tmp_path):
    # No hook + subs off -> nothing to burn -> NOT a failure (a clean clip is intentional, not a drop).
    cfg, led, _ = _seeded(tmp_path, env={"FANOPS_BURN_SUBS": "0"})
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered and clip.hook_burn_failed is False


@pytest.mark.parametrize("burn_subs", ["1", "0"])
def test_render_is_clean_without_a_hook(tmp_path, burn_subs):
    # No hook -> a CLEAN clip even with a transcript: no "subtitles=" in -vf, no .ass.
    said = [{"start": 0.0, "end": 3.0, "text": "hello world"}]
    cfg, led, host = _seeded(tmp_path, env={"FANOPS_BURN_SUBS": burn_subs}, source={"transcript": said}, start=0, end=7)
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered
    assert "subtitles=" not in _vf_of(host.ran[0])
    assert not list(cfg.clips.glob("*.ass"))


def test_render_skips_ffmpeg_when_warm_artifact_matches(tmp_path):
    # Phase D: a lock-free pre-warm pass already rendered cid.mp4 + wrote its fingerprint. render_moment
    # must adopt the existing file and SKIP ffmpeg when the intended-render fingerprint matches — this is
    # what keeps the multi-minute transcode out of the ledger lock. It still records the clip + advances
    # the moment, so the in-lock commit pass is fast.
    cfg, led, host = _seeded(tmp_path)
    led, clip = render_moment(led, cfg, "mom_1")  # warm: produces mp4 + fingerprint
    assert clip.state is ClipState.rendered
    led.set_moment_state("mom_1", MomentState.decided)  # reset so a 2nd render is attempted
    host.ran.clear()
    led, clip2 = render_moment(led, cfg, "mom_1")
    assert host.ran == []  # warm artifact reused — no ffmpeg
    assert clip2.state is ClipState.rendered and led.moments["mom_1"].state is MomentState.clipped


def test_reframe_branches_exact():
    # 16:9 from a tall source -> crop height then scale to even 1920x1080
    assert reframe_filter("16:9", 1080, 1920) == "crop=iw:iw*1080/1920,scale=1920:1080,setsar=1"
    # 1:1 from a wide source -> crop width (square from height) then scale
    assert reframe_filter("1:1", 1920, 1080) == "crop=ih*1080/1080:ih,scale=1080:1080,setsar=1"
    # unknown source dims -> scale+pad fallback, never a crop
    unknown = reframe_filter("9:16", 0, 0)
    assert "pad=" in unknown and "crop" not in unknown
    # near-exact aspect match -> scale only (no crop)
    assert reframe_filter("16:9", 1920, 1080) == "scale=1920:1080,setsar=1"


def test_render_moment_records_error_when_ffmpeg_hangs(tmp_path):
    # A HUNG ffmpeg (corrupt input, stuck filesystem) is worse than an absent one: render_moment
    # runs INSIDE advance()'s ledger transaction, so an unbounded subprocess held the flock against
    # every other pass and Studio write. The run must carry a hard timeout=, and TimeoutExpired must
    # fail-safe exactly like the absent/nonzero-rc branches: ClipState.error + moment stays
    # `decided` (retriable on re-run), never a raise.
    bounds = []

    def hung(argv, *, timeout, **_):
        bounds.append(timeout)
        raise subprocess.TimeoutExpired(argv, timeout)

    cfg, led, _ = _seeded(tmp_path, run={"ffmpeg": hung})
    led, clip = render_moment(led, cfg, "mom_1")  # must NOT raise
    assert clip.state is ClipState.error
    assert "timed out" in (clip.error_reason or "")
    assert led.moments["mom_1"].state is MomentState.decided  # retriable, not terminal
    assert bounds == [600.0]  # the bound is actually wired


# --- fit_window default is the picked moment (no talk/song/short floor or ceiling) -------------


@pytest.mark.parametrize(
    ("end", "duration"),
    [
        pytest.param(13.0, 120.0, id="default_keeps_short_pick"),
        pytest.param(40.0, 120.0, id="default_keeps_long_pick"),
        pytest.param(12.0, 0.0, id="unprobed_duration_keeps_pick"),
    ],
)
def test_fit_window_by_default_keeps_the_pick(end, duration):
    assert fit_window(10.0, end, duration) == (10.0, end)


@pytest.mark.parametrize(
    ("end", "duration", "lo", "hi", "fitted_end"),
    [
        # duration != hi so an honoured-hi clamp would be visible (end=20). hi is ignored; EOF uses duration.
        pytest.param(50.0, 30.0, 0.0, 20.0, 30.0, id="eof_clamps_when_hi_is_duration"),
        pytest.param(13.0, 120.0, 12.0, 22.0, 13.0, id="optional_floor_does_not_pad"),
    ],
)
def test_fit_window_with_a_band_never_pads(end, duration, lo, hi, fitted_end):
    assert fit_window(10.0, end, duration, lo=lo, hi=hi) == (10.0, fitted_end)


# --- render uses picked window (EOF clamp only — no band grow/trim) ---------------------


@pytest.mark.parametrize(
    ("end", "seconds"),
    [
        # 4s pick stays 4s
        pytest.param(14.0, "4.000", id="short_pick_unchanged"),
        # 18s pick already
        # left exactly as picked
        pytest.param(28.0, "18.000", id="in_band_window"),
    ],
)
def test_render_moment_keeps_the_picked_length(tmp_path, end, seconds):
    cfg, led, host = _seeded(tmp_path, start=10.0, end=end)
    render_moment(led, cfg, "mom_1")
    assert _words(host.ran[0], "-ss") == ["10.000"] and _words(host.ran[0], "-to") == [seconds]


def test_render_moment_uses_pick_window(tmp_path):
    said = [talk_seg("a", start=9.3, end=12.0), talk_seg("b", start=25.0, end=28.4)]
    cfg, led, host = _seeded(tmp_path, source={"transcript": said}, start=10.0, end=28.0)
    render_moment(led, cfg, "mom_1")
    assert _words(host.ran[0], "-ss") == ["10.000"]  # pick, not snap to 9.3
    assert _words(host.ran[0], "-to") == ["18.000"]  # pick span (end - start)


def test_render_moment_snap_ignores_junk_boundaries(tmp_path):
    said = [
        {**LOW_LOGPROB, "start": 9.4, "end": 9.8, "text": "junk start"},
        talk_seg("real speech", start=9.3, end=12.0),
        talk_seg("phrase end", start=15.0, end=17.2),
        {**LOW_LOGPROB, "start": 16.0, "end": 16.6, "text": "junk end"},
    ]
    cfg, led, host = _seeded(tmp_path, source={"transcript": said}, start=10.0, end=16.5)
    render_moment(led, cfg, "mom_1")
    assert _words(host.ran[0], "-ss") == ["10.000"]  # pick, not trusted snap 9.3
    assert _words(host.ran[0], "-to") == ["6.500"]  # pick span; junk end ignored


def test_render_moment_keeps_profile_pick_unchanged(tmp_path):
    cfg, led, host = _seeded(tmp_path, env={"FANOPS_CLIP_PROFILE": "song"}, start=10.0, end=24.0)
    render_moment(led, cfg, "mom_1")
    assert _words(host.ran[0], "-to") == ["14.000"]


# --- P1 T1: strongest-frame helper exists; render does not apply it -----------------------------
# pick_visual_start stays defined (sidecar unit tests below). The cut is the pick; first_frame_kind
# stays None on the default path.


# ---- Theme 3: sharpness probe + versioned vstart sidecar (C2/H2 stale-cache trap) ----


def _vstart_key(src_path, start, end):
    import hashlib

    return hashlib.sha256(f"{src_path}|{round(start, 3)}|{round(end, 3)}".encode()).hexdigest()[:16]


def test_probe_frame_strength_returns_sharpness(mocker):
    # The probe now also derives a sharpness proxy from a SECOND Laplacian-convolution pass (its YAVG).
    from fanops.visual_start import _probe_frame_strength

    def run(cmd, **kw):
        j = " ".join(str(x) for x in cmd)

        class R:
            returncode = 0
            stderr = ""
            stdout = (
                "lavfi.signalstats.YAVG=40\n"
                if "convolution" in j
                else "lavfi.signalstats.YMIN=16\nlavfi.signalstats.YAVG=120\nlavfi.signalstats.YMAX=210\n"
            )

        return R()

    mocker.patch("fanops.visual_start.subprocess.run", side_effect=run)
    assert _probe_frame_strength("/x.mp4", 5.0) == (120.0, 210.0 - 16.0, 40.0)  # luma, contrast, sharpness


def test_probe_frame_strength_sharpness_is_fail_open(mocker):
    # If the Laplacian pass dies, sharpness degrades to None (contrast-only downstream) — never raises.
    from fanops.visual_start import _probe_frame_strength

    def run(cmd, **kw):
        j = " ".join(str(x) for x in cmd)
        if "convolution" in j:
            raise OSError("laplacian pass failed")

        class R:
            returncode = 0
            stderr = ""
            stdout = "lavfi.signalstats.YMIN=16\nlavfi.signalstats.YAVG=120\nlavfi.signalstats.YMAX=210\n"

        return R()

    mocker.patch("fanops.visual_start.subprocess.run", side_effect=run)
    assert _probe_frame_strength("/x.mp4", 5.0) == (120.0, 194.0, None)


def test_pick_visual_start_rejects_stale_unversioned_sidecar(tmp_path, mocker):
    # C2/H2: a pre-Theme-3 vstart sidecar (no "v") must NOT be adopted — else the source serves the
    # old, sharpness-blind decision forever. Stale -> cache miss -> re-probe + rewrite versioned.
    import json

    from fanops.visual_start import pick_visual_start

    out = tmp_path / "clips"
    out.mkdir()
    src = f"{tmp_path}/s.mp4"
    start, end = 10.0, 12.0
    key = _vstart_key(src, start, end)
    (out / f"vstart_{key}.json").write_text(json.dumps({"start": 99.0, "kind": "visual"}))  # stale, no "v"

    def run(cmd, **kw):  # weak stats everywhere -> no move from start
        class R:
            returncode = 0
            stderr = ""
            stdout = "lavfi.signalstats.YMIN=0\nlavfi.signalstats.YAVG=3\nlavfi.signalstats.YMAX=5\n"

        return R()

    spy = mocker.patch("fanops.visual_start.subprocess.run", side_effect=run)
    new_start, _kind = pick_visual_start(src, start, end, scene_peaks=[], out_dir=out)
    spy.assert_called()  # stale sidecar rejected -> probed
    assert new_start != 99.0  # the bogus cached start was ignored
    assert json.loads((out / f"vstart_{key}.json").read_text())["v"] == 2  # rewritten versioned


def test_pick_visual_start_adopts_versioned_sidecar(tmp_path, mocker):
    import json

    from fanops.visual_start import pick_visual_start

    out = tmp_path / "clips"
    out.mkdir()
    src = f"{tmp_path}/s.mp4"
    start, end = 10.0, 12.0
    key = _vstart_key(src, start, end)
    (out / f"vstart_{key}.json").write_text(json.dumps({"v": 2, "start": 11.0, "kind": "visual"}))
    spy = mocker.patch("fanops.visual_start.subprocess.run")
    new_start, kind = pick_visual_start(src, start, end, scene_peaks=[], out_dir=out)
    spy.assert_not_called()  # v2 adopted -> no ffmpeg
    assert new_start == 11.0 and kind == "visual"


def test_render_moment_visual_start_does_not_move_cut(tmp_path):
    cfg, led, host = _seeded(tmp_path)  # FANOPS_VISUAL_START is ON by default — still not applied
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered
    assert clip.first_frame_kind is None
    [cut] = [argv for argv in host.ran if argv[0] == "ffmpeg"]
    assert _words(cut, "-ss") == ["10.000"]  # pick, not a strong-frame slide
    assert _words(cut, "-to") == ["18.000"]
    assert clip.cut_seconds == 18
    assert "-c:a" in cut  # audio still encoded -> untouched


def test_visual_start_provenance_honest_with_transcript(tmp_path):
    # visual-start is not applied; rendered start is the pick/fit start and first_frame_kind stays None.
    said = [talk_seg("a", start=9.3, end=12.0), talk_seg("b", start=25.0, end=28.4)]
    cfg, led, host = _seeded(tmp_path, source={"transcript": said})
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.first_frame_kind is None
    assert _words(host.ran[0], "-ss") == ["10.000"]  # pick/fit start; no snap, no visual slide


def test_render_moment_visual_start_off_does_not_probe(tmp_path):
    # FANOPS_VISUAL_START=0 -> no signalstats probe at all, start unchanged, first_frame_kind None.
    cfg, led, host = _seeded(tmp_path, env={"FANOPS_VISUAL_START": "0"})
    led, clip = render_moment(led, cfg, "mom_1")
    assert not any("signalstats" in str(argv) for argv in host.ran)  # feature off -> no probe
    assert clip.first_frame_kind is None  # dim not engaged
    assert _words(host.ran[0], "-ss") == ["10.000"]  # band/snap start, unchanged


def test_render_silent_for_legible_hook(tmp_path):
    cfg, led, _ = _seeded(tmp_path, hook="wait for the drop")
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered and not clip.hook_burn_failed
    assert logged(cfg, "hook_legibility") == []  # a clear hook is silent


def test_render_visual_start_does_not_change_fingerprint(tmp_path):
    # visual-start is not applied, so two renders of the same pick share a fingerprint
    # and the second adopts the warm mp4 (no re-cut).
    cfg, led, host = _seeded(tmp_path)  # FANOPS_VISUAL_START is ON by default — still not applied
    render_moment(led, cfg, "mom_1")
    assert _words(host.ran[0], "-ss") == ["10.000"]
    for f in cfg.clips.glob("vstart_*.json"):
        f.unlink()
    led.set_moment_state("mom_1", MomentState.decided)
    host.ran.clear()
    render_moment(led, cfg, "mom_1")
    assert host.ran == [], "same pick window must warm-skip (visual-start does not move the cut)"


# ---- MOL-178 (S3): supercut render branch — absolute-seek concat, postable, fail-open ----


def test_supercut_concats_absolute_spans_in_order(tmp_path):
    spans = [(10.0, 15.0), (30.0, 33.0), (50.0, 52.0)]  # 5 + 3 + 2 = 10s assembled
    cfg, led, host = _seeded(tmp_path, start=10, end=52, segments=spans)
    render_moment(led, cfg, "mom_1")
    cut = host.ran[0]
    assert _words(cut, "-ss") == ["10.000", "30.000", "50.000"]  # ABSOLUTE seeks, source order
    assert _words(cut, "-t") == ["5.000", "3.000", "2.000"]
    assert cut.count("-i") == 3
    assert "concat=n=3:v=1:a=1" in _words(cut, "-filter_complex")[0]


def test_supercut_is_postable_and_advances_moment(tmp_path):
    cfg, led, _ = _seeded(tmp_path, start=10, end=35, segments=[(10.0, 15.0), (30.0, 35.0)])
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered  # postable
    assert led.moments["mom_1"].state is MomentState.clipped  # advances the moment


def test_supercut_cut_seconds_is_sum_of_spans(tmp_path):
    cfg, led, _ = _seeded(tmp_path, start=10, end=51.5, segments=[(10.0, 15.0), (30.0, 33.5), (50.0, 51.5)])
    _, clip = render_moment(led, cfg, "mom_1")
    assert clip.cut_seconds == round(5.0 + 3.5 + 1.5, 3)


def test_supercut_first_frame_kind_none_ok(tmp_path):
    cfg, led, _ = _seeded(tmp_path, start=10, end=50, segments=[(10.0, 22.0), (40.0, 50.0)])
    _, clip = render_moment(led, cfg, "mom_1")  # FANOPS_VISUAL_START is ON by default
    assert clip.state is ClipState.rendered and clip.first_frame_kind is None  # visual_start bypassed on supercut


def test_supercut_fail_open_to_envelope(tmp_path):
    works = video_tools()["ffmpeg"]

    def refuses(argv, **kw):
        return 1 if "-filter_complex" in argv else works(argv, **kw)

    run = {**video_tools(), "ffmpeg": refuses}
    cfg, led, host = _seeded(tmp_path, run=run, start=10, end=34, segments=[(10.0, 14.0), (30.0, 34.0)])
    led, clip = render_moment(led, cfg, "mom_1")
    assert any("-filter_complex" in argv for argv in host.ran)  # supercut tried first
    # Silent ClipState.rendered after a failed supercut is the hole (THEATRE-FIX-F, expected RED
    # while the envelope fallback is recorded as a successful intended render).
    assert clip.state is ClipState.error
    assert clip.error_reason


def test_a_failed_supercut_logs_its_stderr_tail(tmp_path):
    """Before U4a the supercut's reason carried `out=` and the first 180 characters of stderr, and its
    run.log line carried that same banner head."""
    gone = subprocess.CompletedProcess([], 254, stdout="", stderr=STDERR)
    cfg, led, _ = _seeded(tmp_path, run={"ffmpeg": gone}, start=10, end=34, segments=[(10.0, 14.0), (30.0, 34.0)])
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.error and clip.error_reason == "supercut rc=254"
    [line] = logged(cfg, "supercut_failed")
    assert line["unit_id"] == clip.id
    assert_tail(line, "supercut rc=254")


def test_single_window_render_byte_identical(tmp_path):
    cfg, led, host = _seeded(tmp_path, segments=[])
    render_moment(led, cfg, "mom_1")
    assert "-filter_complex" not in host.ran[0]
    assert _words(host.ran[0], "-ss") == ["10.000"]  # fit_window in-band pick unchanged start


def test_native_default_render_has_no_template_overlay(tmp_path):
    # P1 T5: the default render is the base REFRAMED clip — no burned template card. vf is exactly the reframe filter.
    cfg, led, host = _seeded(tmp_path)
    render_moment(led, cfg, "mom_1")
    assert _vf_of(host.ran[0]) == reframe_filter("9:16", 1920, 1080)  # no template/subtitle filter


# ---------------------------------------------------------------------------------------------------
# Reframe dry-run seams: the fingerprint payload split, and the extracted _build_ass_text.
# These GUARD the refactor — they do not test the dry-run itself (that is test_reframe_dryrun.py).
# ---------------------------------------------------------------------------------------------------

_FP_KW = {
    "src_path": "/s.mp4",
    "cs": 1.0,
    "ce": 11.0,
    "aspect_value": "9:16",
    "src_w": 1920,
    "src_h": 1080,
    "ass_text": "X",
}
_FOCUS4 = (0.61, 0.44, 0.30, 0.38)  # subject lock: zooms  -> geom True
_SAL2 = (0.61, 0.44)  # motion saliency: pans -> geom False
_TRACK = [(0.0, 5.0, 0.3, 0.5, 0.28, 0.4), (5.0, 10.0, 0.7, 0.5, 0.28, 0.4)]


@pytest.mark.parametrize(
    "kw",
    [
        {},  # centered
        {"focus": _FOCUS4, "content_type": "single-speaker-talk"},  # subject lock
        {"track": _TRACK, "content_type": "multi-speaker-talk"},  # active-speaker track
        {"focus": _SAL2, "content_type": None},  # motion saliency
        {"supercut_segments": [(1.0, 3.0), (7.0, 9.0)]},  # supercut
        {"top_bias": True},
    ],
)
def test_fingerprint_payload_split_is_hash_compatible(kw):
    """The payload/hash split changed NOTHING: _render_fingerprint is still sha256 over the exact same
    canonical bytes.

    This proves the fingerprint SERIALIZATION is unchanged. It does NOT prove rendered-byte identity —
    that is protected separately by the filter-argument tests, the Layer-1 routing characterization, the
    ASS goldens below, and the E2E suite."""
    payload = _render_fingerprint_payload(**_FP_KW, **kw)
    assert fingerprint_of_payload(payload) == _render_fingerprint(**_FP_KW, **kw)
    assert fingerprint_payload_bytes(payload) == json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")


def test_fingerprint_CANNOT_see_a_content_type_on_a_saliency_focus():
    """C-2 / D9, stated as a NEGATIVE so nobody mistakes the fingerprint golden for coverage of it.

    `ct` only enters the payload when `geom` is true, and geom is FALSE for a 2-tuple focus. So if a
    refactor made the saliency branch 'helpfully' return a content_type, EVERY saliency clip's
    fingerprint would be UNCHANGED and this family of tests would stay green. The only guards that can
    see it are the Layer-1 tuple vector (test_framing_outcomes) and the resolver's own assertion."""
    base = _render_fingerprint(**_FP_KW, focus=_SAL2, track=None, content_type=None)
    for ct in ("music", "silent", "no-people"):
        assert _render_fingerprint(**_FP_KW, focus=_SAL2, track=None, content_type=ct) == base
    # ... whereas on a 4-tuple focus (geom True) the content_type DOES change the bytes:
    assert _render_fingerprint(**_FP_KW, focus=_FOCUS4, content_type="music") != _render_fingerprint(
        **_FP_KW, focus=_FOCUS4, content_type=None
    )
    assert _render_fingerprint_payload(**_FP_KW, focus=_FOCUS4, content_type="music")["geom"] == _REFRAME_GEOM_V


def _ass_corpus(tmp_path, monkeypatch, *, hook=None, transcript=None, burn="1", batch_burn=None):
    monkeypatch.setenv("FANOPS_BURN_SUBS", burn)
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    bid = None
    if batch_burn is not None:
        b = Batch(id="bat_1", name="b", burn_subs=batch_burn)
        led.add_batch(b)
        bid = b.id
    led.add_source(
        Source(
            id="src_1",
            source_path=str(cfg.sources / "s.mp4"),
            width=1920,
            height=1080,
            duration=120.0,
            transcript=transcript or [],
            language="en",
            batch_id=bid,
        )
    )
    led.add_moment(
        Moment(
            id="mom_1",
            parent_id="src_1",
            content_token="t",
            start=10.0,
            end=28.0,
            reason="r",
            state=MomentState.decided,
            hook=hook,
        )
    )
    return led, cfg


def test_build_ass_text_none_when_nothing_wanted_and_is_NOT_a_failure(tmp_path, monkeypatch):
    """The (None, False) that leaves a stale {cid}.ass on disk — D6, the trap the dry-run must survive."""
    led, cfg = _ass_corpus(tmp_path, monkeypatch, hook=None, burn="0")
    text, hbf = _build_ass_text(led, cfg, "mom_1", "c", clip_start=10.0, clip_end=28.0)
    assert text is None and hbf is False


def test_render_never_burns_transcript_on_talk_source(tmp_path):
    """Talk source, no hook, global burn_subs ON: no transcript layer."""
    said = [talk_seg("spoken line", start=0.0, end=3.0)]
    env = {"FANOPS_BURN_SUBS": "1"}
    cfg, led, host = _seeded(tmp_path, env=env, source={"transcript": said}, start=0, end=7, hook="")
    led, clip = render_moment(led, cfg, "mom_1")
    assert clip.state is ClipState.rendered
    assert "subtitles=" not in _vf_of(host.ran[0])
    assert not list(cfg.clips.glob("*.ass"))
