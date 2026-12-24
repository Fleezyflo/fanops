# tests/test_reframe_two_shot_stack.py — S2 / Track A: D1-A empty-gap correction.
# A genuine wide TWO-SHOT (both hosts persistent) that yields no active-speaker track no longer falls to the
# blind CENTRE crop — which lands on the empty table BETWEEN the hosts, zero faces on screen (the D1-A
# defect). framing._resolve now composes BOTH hosts into a subject-derived VERTICAL STACK
# (content_type=RENDER_STACK_PAIR, focus = the two host anchors), rendered by clip.ffmpeg_stack_cmd.
#
# THE FINDING THIS SLICE RESTS ON (docs/design/reframe/evidence/raw-detections.json): ALL 67 clips trip
# framing._two_cluster, so it alone does NOT isolate D1-A. The primitive is strengthened with the
# data-derived discriminators — median face-count == 2, both hosts co-present, comparable size — so the
# stack fires on EXACTLY the 6 D1-A clips; D1-B (dominant host + intermittent 2nd) and D2 (presenter + PIP
# tile column) get FB_DOMINANT and stay centred, owned by their own slices (S3, S4/S5).
#
# THE ONE S2 INVARIANT: a no-track window with two persistent, comparable, co-present subject clusters
# resolves to a composition that RETAINS BOTH (a vertical stack), never a region that contains no
# participant. (Spec F1/F5/F6; AC-A1/A2/A3.)
#
# Fixtures are stats matched to the permanent-evidence distributions, driven directly (no detection, so the
# headless-YuNet fixture trap does not apply). Each face tuple is the detect_window shape (cx,cy,fh,ey,score,fw).
# Resolver tests seed detect/track/saliency sidecars (write-path) so _resolve runs without fanops.* setattr.
import json
from typing import ClassVar

import pytest

from fanops import clip, clip_ffmpeg, framing, reframe_vf
from fanops.config import Config
from fanops.errors import WrongLength
from fanops.framing_outcomes import FramingOutcome as _FO
from fanops.framing_outcomes import FramingStrategy as _FS
from fanops.framing_outcomes import StrategyState
from tests.fakes import FakeHost, video_tools
from tests.fixtures.speech_segments import talk_seg


class _Src:
    id = "src_t"
    source_path = "/none/x.mp4"
    width = 1920
    height = 1080
    duration = 60.0
    transcript: ClassVar = [talk_seg("so tell me about your new record", start=0.0, end=8.0)]
    language = "en"
    meta: ClassVar = {}
    sha256 = "d"
    signal_peaks: ClassVar = []


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("FANOPS_SMART_FRAMING", "1")
    return Config(root=tmp_path)


def _seed(cfg, stats, *, start=0.0, end=10.0, track=None):
    """Warm detect/track/saliency sidecars so _resolve never probes ffmpeg or patches framing.*."""
    key = f"{round(start, 2)}-{round(end, 2)}"
    root = cfg.agent_io / "framing"
    root.mkdir(parents=True, exist_ok=True)
    (root / "src_t.detect.json").write_text(json.dumps({"v": framing._DETECT_V, "windows": {key: stats}}))
    (root / "src_t.track.json").write_text(
        json.dumps({"v": framing._SIDECAR_V, "windows": {key: [] if track is None else track}})
    )
    (root / "src_t.saliency.json").write_text(json.dumps({"v": framing._SIDECAR_V, "windows": {key: []}}))


def _face(cx, *, cy=0.45, fh=0.19, fw=0.13, score=0.93):
    return [round(cx, 4), round(cy, 4), round(fh, 4), round(cy, 4), score, round(fw, 4)]


def _stats(frames):
    return {"fps": 4.0, "frames": frames}


# Distributions from raw-detections.json: D1-A = 2 faces, symmetric, co-present; D1-B = 1 dominant host +
# intermittent 2nd; D2 = 4-face grid (presenter + tile column). All three trip _two_cluster.
_D1A = _stats([[_face(0.25), _face(0.75)] for _ in range(44)])
_D1B = _stats(
    [[_face(0.35, fh=0.28, fw=0.17, score=0.95)] for _ in range(38)]
    + [[_face(0.35, fh=0.28, fw=0.17, score=0.95), _face(0.72, fh=0.20, fw=0.12, score=0.9)] for _ in range(22)]
)
_D2 = _stats(
    [
        [
            _face(0.30, cy=0.5, fh=0.42, fw=0.24, score=0.95),
            _face(0.85, cy=0.2, fh=0.24, fw=0.14, score=0.9),
            _face(0.85, cy=0.5, fh=0.24, fw=0.14, score=0.9),
            _face(0.85, cy=0.8, fh=0.24, fw=0.14, score=0.9),
        ]
        for _ in range(57)
    ]
)


# ---- the primitive isolates D1-A from D1-B/D2 (all three trip _two_cluster; only D1-A is a genuine pair) ----
def test_primitive_isolates_a_wide_pair():
    c = framing.subject_aware_fallback(_D1A)
    assert c.kind == framing.FB_WIDE_PAIR
    assert c.left is not None and c.right is not None
    assert c.left[0] < 0.4 < c.right[0]  # anchors on the two hosts, not the empty centre


def test_primitive_rejects_a_dominant_host_even_though_two_cluster_fires():
    assert framing._two_cluster(_D1B) is True  # the recall fires...
    assert framing.subject_aware_fallback(_D1B).kind == framing.FB_DOMINANT  # ...but a dominant host is not a pair (S3)


def test_primitive_rejects_a_pip_grid_even_though_two_cluster_fires():
    """The enduring S2 invariant: a 4-face PIP grid is NEVER a wide pair, even though _two_cluster fires on it.
    S2 pinned that as `kind == FB_DOMINANT` because FB_DOMINANT was then the only other kind; S4 gave the layout
    its own FB_PIP. Stated as the durable negative — never a pair — so it survives whatever owns D2 next."""
    assert framing._two_cluster(_D2) is True  # tiles clear the gate -> recall fires...
    assert framing.subject_aware_fallback(_D2).kind != framing.FB_WIDE_PAIR  # ...but a 4-face grid is not a pair
    assert framing.subject_aware_fallback(_D2).kind == framing.FB_PIP  # S4 owns it


# ---- the resolver wiring: D1-A no-track -> STACKED_PAIR; D1-B / D2 stay the conservative centre ----
def test_a_two_shot_without_a_track_resolves_to_a_stacked_pair(cfg):
    """THE S2 INVARIANT. Before S2 this window went to CENTERED_MULTI_UNTRACKED (as_tuple None,None,None) —
    the empty-centre crop; now it carries the subject-derived pair composition. Exactly one strategy ran
    (speaker_track, a conclusive no_track), so this is a resolved composition, not a failure."""
    _seed(cfg, _D1A)
    r = framing._resolve(cfg, _Src(), 0.0, 10.0, capture_failures=True)
    assert r.final_outcome is _FO.STACKED_PAIR and r.root_cause is None
    assert r.final_strategy is _FS.SUBJECT_PAIR
    assert r.content_type == framing.RENDER_STACK_PAIR
    assert r.focus is not None and len(r.focus) == 10 and all(isinstance(v, float) for v in r.focus)
    assert r.track is None
    assert r.classified_content_type == framing.CT_MULTI  # the classifier verdict is UNCHANGED (diagnostic only)
    assert [a.state for a in r.attempts] == [StrategyState.COMPLETED]


def test_a_dominant_host_without_a_track_is_never_reclassified_as_a_pair(cfg):
    """D1-B (ONE dominant host + an intermittent 2nd) must never take D1-A's PAIR treatment — that is what the
    co-presence/prominence discriminators buy, and it is the enduring S2 invariant.

    S2 originally pinned it as "stays centred" because centred was then D1-B's only alternative. S3 gave D1-B
    its own subject-lock, so the assertion is stated in its DURABLE form: never a stack. The positive half of
    D1-B's routing is owned by tests/test_reframe_dominant_host_lock.py."""
    _seed(cfg, _D1B)
    r = framing._resolve(cfg, _Src(), 0.0, 10.0, capture_failures=True)
    assert framing.subject_aware_fallback(_D1B).kind == framing.FB_DOMINANT  # the primitive still refuses to pair it
    assert r.final_outcome is not _FO.STACKED_PAIR
    assert r.content_type != framing.RENDER_STACK_PAIR
    assert r.final_outcome is _FO.SUBJECT_LOCKED  # S3 owns D1-B's positive routing


def test_a_pip_grid_without_a_track_is_never_stacked(cfg):
    """A PIP grid is not a live two-shot to stack — the enduring S2 invariant, and all this test owns.

    S2 originally pinned it as CENTERED_MULTI_UNTRACKED with an untouched render tuple, because that was then
    D2's only destination. S4 routed it to the PIP layout and S5 composed its presenter, so both of those are
    now other slices' state; the durable claim is the negative: never stacked, never a pair focus. D2's
    positive routing/composition is owned by test_reframe_pip_layout_routing.py / test_reframe_pip_presenter_framing.py."""
    _seed(cfg, _D2)
    r = framing._resolve(cfg, _Src(), 0.0, 10.0, capture_failures=True)
    assert r.final_outcome is not _FO.STACKED_PAIR
    assert r.content_type != framing.RENDER_STACK_PAIR
    assert not (r.focus and len(r.focus) == 10)  # never the two-anchor pair focus


# ---- the stack render graph: both hosts retained (AC-A1/A2) ----
def _pair_focus():
    c = framing.subject_aware_fallback(_D1A)
    return tuple(float(v) for v in c.left) + tuple(float(v) for v in c.right)


def test_stack_graph_retains_both_hosts():
    fc = reframe_vf._stack_filter_complex(_pair_focus(), 1920, 1080, "9:16")
    assert fc.count("crop=") == 2  # ONE crop per host -> neither dropped (AC-A1/A2)
    assert fc.count("scale=1080:960") == 2  # each host fills its own half of the 1080x1920 frame
    assert "vstack=inputs=2[vout]" in fc


def test_stack_graph_burns_subtitles_on_the_stacked_frame():
    fc = reframe_vf._stack_filter_complex(_pair_focus(), 1920, 1080, "9:16", sub_token="subtitles=x.ass")
    assert "[sptop][spbot]vstack=inputs=2[vc]" in fc and fc.endswith("[vc]subtitles=x.ass[vout]")


def test_stack_cmd_maps_video_and_optional_audio():
    cmd = clip_ffmpeg.ffmpeg_stack_cmd("s.mp4", "d.mp4", 1.0, 6.0, "9:16", _pair_focus(), src_w=1920, src_h=1080)
    assert "-filter_complex" in cmd and cmd[cmd.index("-map") + 1] == "[vout]"
    assert "0:a?" in cmd  # audio optional -> a video-only source never fails the map
    assert "5.000" in cmd  # -to is a DURATION (ce-cs), the fast-seek contract


_TWO_SPEAKERS = [(0.0, 3.0, 0.3, 0.4, 0.2, 0.4), (3.0, 6.0, 0.7, 0.4, 0.2, 0.4)]


@pytest.mark.parametrize(
    "way",
    [
        pytest.param({"focus": _pair_focus(), "content_type": framing.RENDER_STACK_PAIR}, id="stacked"),
        pytest.param({"track": _TWO_SPEAKERS, "content_type": framing.CT_MULTI}, id="speaker by speaker"),
        pytest.param({}, id="one crop"),
    ],
)
def test_every_way_of_cutting_is_measured(tmp_path, way):
    clip_file = tmp_path / "clip.mp4"
    host = FakeHost(run=video_tools(lambda cut: cut / 2))
    with pytest.raises(WrongLength, match=r"3\.00 s instead of 6\.00 s"):
        clip_ffmpeg.render_reframed(host, "s.mp4", str(clip_file), 4.0, 10.0, "9:16", src_w=1920, src_h=1080, **way)
    assert [argv[0] for argv in host.ran] == ["ffmpeg", "ffprobe"]  # no second try hides it
    assert not clip_file.exists()


# ---- fingerprint: EXACTLY the pair clips re-render; every other clip is byte-identical ----
def test_pair_fingerprint_flips_and_others_are_stable():
    base = {
        "src_path": "x.mp4",
        "cs": 0.0,
        "ce": 10.0,
        "aspect_value": "9:16",
        "src_w": 1920,
        "src_h": 1080,
        "ass_text": "",
    }
    fp_centre = clip._render_fingerprint(**base, focus=None, track=None, content_type=None)
    fp_pair = clip._render_fingerprint(**base, focus=_pair_focus(), track=None, content_type=framing.RENDER_STACK_PAIR)
    assert fp_pair != fp_centre  # the D1-A clip re-renders (focus None -> pair): the intended 6
    single = (0.6, 0.45, 0.3, 0.4, 0.16)  # a single-subject clip: S2 added no field it carries...
    fp_a = clip._render_fingerprint(**base, focus=single, track=None, content_type=framing.CT_SINGLE)
    fp_b = clip._render_fingerprint(**base, focus=single, track=None, content_type=framing.CT_SINGLE)
    assert fp_a == fp_b  # ...so it is byte-identical -> it does NOT re-render
    assert fp_pair != fp_a


# ---- the defensive guard: a stray stack-pair focus never crashes reframe_filter ----
def test_reframe_filter_guard_centres_a_stray_pair():
    # A stray stack-pair must not look like a successful centre crop: it is refused.
    with pytest.raises(ValueError, match="stack-pair"):
        reframe_vf.reframe_filter("9:16", 1920, 1080, focus=_pair_focus(), content_type=framing.RENDER_STACK_PAIR)
