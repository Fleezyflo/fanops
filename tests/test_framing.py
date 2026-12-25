"""What the upright crop of a wide video follows (`framing.resolve`), and where it lies (`reframe_vf`). A scene is the faces that
the detector saw, nine pictures a second, as the file beside the video keeps them. The sizes, places and counts of the
scenes are those measured on the interviews of the catalogue."""

import json
import re
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import pytest

from fanops import framing
from fanops.clip import render_moment
from fanops.config import Config
from fanops.errors import RenderRefused, ToolchainMissingError
from fanops.framing import resolve
from fanops.ledger import Ledger
from fanops.models import Moment, MomentState, Source
from fanops.reframe_vf import Face, around, middle
from tests.conftest import TOOLS
from tests.fakes import FakeHost, video_tools
from tests.fixtures.ffmpeg_stderr import logged
from tests.fixtures.speech_segments import LOW_LOGPROB, talk_seg

TALK = [talk_seg("so tell me about your new record", start=0.0, end=30.0)]


def _video(**other: Any) -> Source:
    wide = {"id": "src_t", "source_path": "/videos/x.mp4", "width": 1920, "height": 1080, "duration": 60.0}
    return Source(**{**wide, "language": "en", "transcript": TALK, **other})


def _face(
    cx: float, height: float = 0.276, width: float = 0.166, score: float = 0.93, cy: float = 0.45, mouth: float = 0.0
):
    return Face(cx, cy, height, cy, score, width, mouth)


def _saw(cfg: Config, pictures: list) -> float:
    """Write down that the detector saw these pictures from the start of the video on. Returns how many seconds they are."""
    end = round(len(pictures) / 9, 2)
    file = cfg.agent_io / "framing" / "src_t.detect.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({"v": 5, "windows": {f"0.00-{end:.2f}": pictures}}))
    return end


def _framed(tmp_path: Path, pictures: list, src: Source | None = None) -> framing.Framing:
    cfg = Config(tmp_path, env={})
    return resolve(cfg, src or _video(), 0.0, _saw(cfg, pictures))


def _crops(framed: framing.Framing) -> list[list[tuple[int, ...]]]:
    """Width, height, left and top of the crops of each shot, in pixels of the video."""
    found = [
        [re.match(r"crop=(\d+):(\d+):(\d+):(\d+),", picture) for picture in shot.pictures] for shot in framed.shots
    ]
    return [[tuple(int(n) for n in crop.groups()) for crop in shot if crop] for shot in found]


def _shows(crop: tuple[int, ...], face: Face) -> bool:
    """The whole face is in the crop."""
    wide, tall, x, y = crop
    left, right = (face.cx - face.width / 2) * 1920, (face.cx + face.width / 2) * 1920
    top, bottom = (face.cy - face.height / 2) * 1080, (face.cy + face.height / 2) * 1080
    return x <= left and right <= x + wide and y <= top and bottom <= y + tall


HOST, GUEST = _face(0.352), _face(0.74, height=0.20, width=0.12, score=0.88)
ONE_HOST = [[HOST]] * 38 + [[HOST, GUEST]] * 22
LEFT, RIGHT = _face(0.25, height=0.19, width=0.13), _face(0.75, height=0.19, width=0.13)
TWO_PEOPLE = [[LEFT, RIGHT]] * 44
PRESENTER = _face(0.358, cy=0.52, height=0.404, width=0.235, score=0.9303)
TILES = [
    _face(0.77, cy=0.82, height=0.170, width=0.102, score=0.97),  # the detector is surest about the smallest
    _face(0.78, cy=0.50, height=0.242, width=0.145, score=0.96),
    _face(0.76, cy=0.18, height=0.242, width=0.145, score=0.95),
]
VIDEO_CALL = [[*TILES, PRESENTER]] * 86
FOUR_ALIKE = [[_face(x, cy=y, height=0.24, width=0.14) for x in (0.27, 0.73) for y in (0.27, 0.73)]] * 60


@pytest.mark.parametrize(
    ("pictures", "strategy", "shown"),
    [
        pytest.param(ONE_HOST, "subject", [HOST], id="a host, and a guest now and then"),
        pytest.param(TWO_PEOPLE, "stack", [LEFT, RIGHT], id="two people at a table"),
        pytest.param(VIDEO_CALL, "subject", [PRESENTER], id="a video call with a presenter"),
        pytest.param(FOUR_ALIKE, "centre", [], id="a video call of equals"),
        pytest.param([[]] * 60, "centre", [], id="nobody"),
    ],
)
def test_the_recorded_scenes_still_resolve_the_same(tmp_path, pictures, strategy, shown):
    framed = _framed(tmp_path, pictures)
    assert framed.strategy == strategy
    [crops] = _crops(framed)
    assert all(_shows(crop, face) for crop, face in zip(crops, shown, strict=False))
    in_the_middle = middle(1920, 1080)
    assert not any(_shows(in_the_middle, face) for face in shown)  # the plain crop would cut each of these faces
    if len(crops) == 1:
        assert crops[0][1] >= 1080 / 1.15 - 1  # among several people it moves over, and hardly zooms


@pytest.mark.parametrize(
    ("face", "share", "followed"),
    [
        (_face(0.4, height=0.2), 0.34, True),
        (_face(0.4, height=0.2), 0.2, False),
        (_face(0.4, height=0.08), 0.34, False),  # a pattern on a slide passes for a small face now and then
        (_face(0.4, height=0.08), 0.6, True),
        (_face(0.4, height=0.04), 1.0, False),  # an icon
        (_face(0.25, height=0.2), 0.34, False),  # the other two thirds have what they show in the middle
        (_face(0.25, height=0.2), 0.6, True),
    ],
)
def test_a_face_in_a_third_of_the_pictures_is_followed(tmp_path, face, share, followed):
    there = round(share * 50)
    cfg = Config(tmp_path, env={}, host=_opencv(lambda n: [face] if n < there else []))
    framed = resolve(cfg, _video(source_path=_file(tmp_path)), 0.0, 50 / 9)
    assert framed.strategy == ("subject" if followed else "centre")
    assert framed.face_share == (0.0 if face.height < 0.06 else round(there / 50, 2))
    assert framed.centre == (f"{face.cx:.2f}" if followed else "0.50")


def test_a_face_that_wanders_leaves_the_crop_in_the_middle(tmp_path):
    framed = _framed(tmp_path, [[_face(0.1 + 0.8 * n / 59)] for n in range(60)])
    assert (framed.strategy, framed.face_share) == ("centre", 1.0)


def test_a_poster_on_the_wall_is_nobody(tmp_path):
    framed = _framed(tmp_path, [[_face(0.3, height=0.25, score=0.87), _face(0.75, height=0.065, score=0.64)]] * 40)
    assert framed.content_type == "single-speaker-talk" and framed.centre == "0.30"


# --- who talks ---


def _talking(*turns: tuple[str, float]) -> list:
    """Two people, of whom one moves the mouth: ("left", 4.0) for four seconds."""
    pictures = []
    for side, seconds in turns:
        moves = {"left": (6.0, 2.0), "right": (2.0, 6.0), "both": (4.0, 4.0)}[side]
        pictures += [[LEFT._replace(mouth=moves[0]), RIGHT._replace(mouth=moves[1])]] * round(9 * seconds)
    return pictures


def test_the_picture_goes_to_whoever_talks(tmp_path):
    framed = _framed(tmp_path, _talking(("left", 4), ("both", 1), ("right", 4), ("left", 3)))
    assert framed.strategy == "speakers" and framed.centre == "0.25 0.75 0.25"
    assert all(_shows(crop, face) for [crop], face in zip(_crops(framed), (LEFT, RIGHT, LEFT), strict=True))
    starts, ends = [shot.start for shot in framed.shots], [shot.end for shot in framed.shots]
    assert starts[0] == 0.0 and starts[1:] == ends[:-1] and ends[-1] == 12.0  # one shot after the other, without a gap
    assert starts[1] == pytest.approx(5.0, abs=0.35) and starts[2] == pytest.approx(9.0, abs=0.35)


def test_a_short_remark_does_not_cut_away(tmp_path):
    framed = _framed(tmp_path, _talking(("left", 5), ("right", 1), ("left", 5)))
    assert framed.strategy == "stack"  # one of the two talks all the time, so both stay in the picture


def test_someone_who_is_out_of_the_picture_does_not_talk(tmp_path):
    """The camera cuts between the two."""
    framed = _framed(tmp_path, [[LEFT]] * 36 + [[LEFT, RIGHT]] * 2 + [[RIGHT]] * 36)
    assert framed.strategy == "speakers" and framed.centre == "0.25 0.75"


# --- what kind of range it is ---


@pytest.mark.parametrize(
    ("other", "content"),
    [
        ({}, "single-speaker-talk"),
        ({"transcript": [], "vocals": True}, "music"),
        ({"transcript": []}, "silent"),
        (
            {"transcript": [{**LOW_LOGPROB, "start": 0.0, "end": 8.0, "text": "you you you"}]},
            "silent",
        ),  # heard in noise
    ],
)
def test_the_transcript_says_whether_anybody_talks(tmp_path, other, content):
    assert _framed(tmp_path, [[_face(0.4)]] * 60, _video(**other)).content_type == content


def test_music_is_framed_wider_than_talk(tmp_path):
    talk, music = (
        _crops(_framed(tmp_path, [[_face(0.4, height=0.24)]] * 60, _video(**other)))[0][0][1]
        for other in ({}, {"transcript": [], "vocals": True})
    )
    assert talk < music


# --- where the crop lies ---


@pytest.mark.parametrize("cx", [0.01, 0.5, 0.99])
@pytest.mark.parametrize("cy", [0.01, 0.5, 0.99])
def test_a_crop_stays_inside_the_picture(cx, cy):
    crop = around(_face(cx, cy=cy), 1920, 1080, fill=0.42, zoom_max=1.6)
    assert 0 <= crop.x <= 1920 - crop.wide and 0 <= crop.y <= 1080 - crop.tall


@pytest.mark.parametrize(
    "face",
    [_face(0.66, height=0.30, width=0.18), _face(0.5, height=0.24, width=0.29), _face(0.5, height=0.40, cy=0.30)],
    ids=["beside the middle", "wide", "near the top"],
)
def test_the_whole_face_is_in_the_crop(face):
    assert _shows(around(face, 1920, 1080, fill=0.42, zoom_max=1.6), face)


def test_a_face_that_is_far_away_is_hardly_enlarged():
    far, near = (around(_face(0.5, height=h, width=h * 0.4), 1920, 1080, fill=0.42, zoom_max=1.6) for h in (0.12, 0.27))
    assert far.tall == pytest.approx(1080 / 1.25, abs=2) and near.tall < far.tall


def test_the_eyes_are_above_the_middle():
    crop = around(_face(0.5, height=0.25), 1920, 1080, fill=0.42, zoom_max=1.6)
    assert (0.45 * 1080 - crop.y) / crop.tall == pytest.approx(0.40, abs=0.01)


def test_a_video_taller_than_a_phone_loses_its_top_and_bottom():
    assert middle(1080, 2400) == (1080, 1920, 0, 240)


# --- what is shown without a look ---


@pytest.mark.parametrize(
    ("other", "strategy", "picture"),
    [
        ({"width": 720, "height": 1280}, "whole", "scale=1080:1920,setsar=1"),
        ({"width": 406, "height": 720}, "whole", "scale=1080:1920,setsar=1"),
        (
            {"width": 0, "height": 0},
            "whole",
            "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1",
        ),
    ],
    ids=["upright", "nearly upright", "nobody knows its size"],
)
def test_an_upright_video_is_shown_whole(tmp_path, other, strategy, picture):
    cfg = Config(tmp_path, env={}, host=FakeHost(run={}))  # neither ffmpeg nor OpenCV
    framed = resolve(cfg, _video(**other), 2.0, 9.0)
    assert (framed.strategy, framed.shots) == (strategy, [(2.0, 9.0, (picture,))])


def test_without_smart_framing_nobody_is_looked_for(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0"}, host=FakeHost(run={}))
    framed = resolve(cfg, _video(), 2.0, 9.0)
    assert (framed.strategy, framed.centre) == ("centre", "-") and _crops(framed) == [[(608, 1080, 656, 0)]]


# --- the look itself ---


def _file(tmp_path: Path) -> str:
    video = tmp_path / "x.mp4"
    video.write_bytes(b"a video")
    return str(video)


def _row(face: Face, wide: int = 320, tall: int = 180) -> list[float]:
    """The face as the detector says it, in pixels: its box, eyes, nose, the corners of its mouth, and how sure it is."""
    x, y, w, h = (
        (face.cx - face.width / 2) * wide,
        (face.cy - face.height / 2) * tall,
        face.width * wide,
        face.height * tall,
    )
    eyes = [x + 0.3 * w, face.eyes * tall, x + 0.7 * w, face.eyes * tall]
    mouth = [x + 0.3 * w, y + 0.8 * h, x + 0.7 * w, y + 0.8 * h]
    return [x, y, w, h, *eyes, x + w / 2, y + 0.6 * h, *mouth, face.score]


def _opencv(
    sees: Callable[[int], list[Face]], *, paint: Callable[[Any, int], None] | None = None, ffmpeg=None
) -> FakeHost:
    """OpenCV as it is, with a detector that finds the faces `sees` says for the first, the second … picture."""
    looked: list[int] = []

    def grid(argv, **_):
        [frames] = [round(9 * float(argv[argv.index("-t") + 1]))]
        for n in range(frames):
            picture = np.zeros((180, 320, 3), np.uint8)
            if paint:
                paint(picture, n)
            cv2.imwrite(argv[-1] % (n + 1), picture)
        return 0

    def detect(_picture):
        looked.append(1)
        rows = [_row(face) for face in sees(len(looked) - 1)]
        return len(rows), np.array(rows, np.float32) if rows else None

    host = FakeHost(run={"ffmpeg": ffmpeg or grid})
    host.faces = cv2, SimpleNamespace(setInputSize=lambda size: None, detect=detect)
    return host


def test_the_mouth_that_moves_is_measured(tmp_path):
    """On the left the lower face changes from picture to picture. On the right nothing does."""

    def paint(picture, n):
        picture[70:110, 60:100] = 255 * (n % 2)

    cfg = Config(tmp_path, env={}, host=_opencv(lambda n: [LEFT, RIGHT], paint=paint))
    resolve(cfg, _video(source_path=_file(tmp_path)), 0.0, 2.0)
    [pictures] = json.loads((cfg.agent_io / "framing" / "src_t.detect.json").read_text())["windows"].values()
    moved = [[face[-1] for face in sorted(picture)] for picture in pictures]
    assert moved[0] == [0.0, 0.0] and all(left > 100 and right < 5 for left, right in moved[1:])


def test_a_range_is_looked_at_once(tmp_path):
    cfg = Config(tmp_path, env={}, host=_opencv(lambda n: [_face(0.3)]))
    src, answers = _video(source_path=_file(tmp_path)), []
    both = [threading.Thread(target=lambda: answers.append(resolve(cfg, src, 1.0, 3.0))) for _ in range(2)]
    for thread in both:
        thread.start()
    for thread in both:
        thread.join(timeout=20)
    assert answers[0] == answers[1] == resolve(cfg, src, 1.0, 3.0) and answers[0].centre == "0.30"
    assert len(cfg.host.ran) == 1 and framing.has_seen(cfg, src, 1.0, 3.0)
    [argv] = cfg.host.ran
    assert argv[:8] == ["ffmpeg", "-y", "-ss", "1.000", "-i", src.source_path, "-t", "2.000"]
    assert not Path(argv[-1]).parent.exists()  # the pictures are gone
    assert not framing.has_seen(cfg, src, 3.0, 5.0)
    resolve(cfg, src, 3.0, 5.0)
    assert len(cfg.host.ran) == 2


@pytest.mark.parametrize("kept", ['{"v": 4, "windows": {"1.00-3.00": {"frames": []}}}', "{broken"])
def test_a_file_that_cannot_be_used_is_made_again(tmp_path, kept):
    cfg = Config(tmp_path, env={}, host=_opencv(lambda n: [_face(0.3)]))
    file = cfg.agent_io / "framing" / "src_t.detect.json"
    file.parent.mkdir(parents=True)
    file.write_text(kept)
    assert resolve(cfg, _video(source_path=_file(tmp_path)), 1.0, 3.0).centre == "0.30"
    assert json.loads(file.read_text())["v"] == 5
    assert len(logged(cfg, "unreadable")) == ("broken" in kept)


# --- nobody can look ---


def _no_file(argv, **_):
    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="no pictures")


@pytest.mark.parametrize(
    ("ffmpeg", "why"),
    [(1, "no pictures to look for faces in: ffmpeg rc=1"), (_no_file, "no pictures to look for faces in: ffmpeg rc=0")],
)
def test_a_video_that_gives_no_pictures_is_not_an_empty_room(tmp_path, ffmpeg, why):
    cfg = Config(tmp_path, env={}, host=_opencv(lambda n: [], ffmpeg=ffmpeg))
    with pytest.raises(RenderRefused, match=why) as e:
        resolve(cfg, _video(), 0.0, 2.0)
    assert e.value.kind == "failed"


def test_a_broken_detector_is_not_an_empty_room(tmp_path):
    broken = [True]

    def sees(n):
        if broken:
            raise cv2.error("the network cannot be run")
        return [_face(0.3)]

    cfg = Config(tmp_path, env={}, host=_opencv(sees))
    src = _video(source_path=_file(tmp_path))
    with pytest.raises(RenderRefused, match="the face detector failed: the network cannot be run") as e:
        resolve(cfg, src, 0.0, 2.0)
    assert e.value.kind == "failed" and not framing.has_seen(cfg, src, 0.0, 2.0)
    [line] = logged(cfg, "detector_failed")
    assert (line["level"], line["unit_id"], line["window"]) == ("error", "src_t", "0.00-2.00")
    broken.clear()
    assert resolve(cfg, src, 0.0, 2.0).centre == "0.30"


def _refuses(*_):
    raise cv2.error("the model cannot be read")


@pytest.mark.parametrize(
    "packages",
    [
        {"cv2": None},
        {"cv2": SimpleNamespace(error=cv2.error)},
        {"cv2": SimpleNamespace(error=cv2.error, FaceDetectorYN=SimpleNamespace(create=_refuses))},
    ],
    ids=["not installed", "too old", "cannot read its model"],
)
def test_without_a_detector_nothing_is_cut(tmp_path, packages):
    cfg = Config(tmp_path, env={}, host=FakeHost(run=video_tools(), packages=packages))
    with pytest.raises(ToolchainMissingError, match="--extra framing"):
        resolve(cfg, _video(), 0.0, 2.0)
    led = Ledger.load(cfg)
    led.add_source(_video())
    led.add_moment(Moment(id="mom_1", parent_id="src_t", start=0, end=7, reason="r", state=MomentState.decided))
    with pytest.raises(RenderRefused) as e:
        render_moment(led, cfg, "mom_1")
    assert e.value.kind == "toolchain" and cfg.host.ran == []


def test_one_detector_serves_every_clip(tmp_path):
    made: list[object] = []
    blank = SimpleNamespace(setInputSize=lambda size: None, detect=lambda picture: (0, None))
    create = SimpleNamespace(create=lambda *_: made.append(blank) or blank)
    opencv = SimpleNamespace(error=cv2.error, imread=cv2.imread, FaceDetectorYN=create)
    host = _opencv(lambda n: [])
    host.faces, host.packages = None, {"cv2": opencv}
    cfg = Config(tmp_path, env={}, host=host)
    for start in (0.0, 1.0, 2.0):
        resolve(cfg, _video(), start, start + 1)
    assert len(made) == 1


@pytest.mark.integration
def test_opencv_looks_at_a_real_video(tmp_path):
    """With the real ffmpeg, OpenCV and model. A machine without OpenCV fails here: production cannot cut a wide video then."""
    video = str(tmp_path / "x.mp4")
    made = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30:duration=2", video]
    subprocess.run(made, check=True)
    cfg = Config(tmp_path, env=TOOLS)
    framed = resolve(cfg, _video(source_path=video, width=1280, height=720), 0.0, 2.0)
    assert (framed.content_type, framed.strategy, framed.face_share) == ("no-people", "centre", 0.0)
    [pictures] = json.loads((cfg.agent_io / "framing" / "src_t.detect.json").read_text())["windows"].values()
    assert len(pictures) == 18
