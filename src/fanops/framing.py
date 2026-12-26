"""What the upright crop of a wide video follows: two people who talk in turn, two who share the picture, one person, or nobody,
and then it stays in the middle. `resolve` decides it for one range of a video, from the faces in pictures taken nine times a
second. A crop never moves within a shot: one that follows every move of a face looks like a nervous camera. What the detector
saw is kept in a file for each video, so a range is looked at once."""

from __future__ import annotations

import json
import threading
from bisect import bisect_left, bisect_right
from itertools import groupby
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from typing import Any, Literal, NamedTuple

from fanops.clip_ffmpeg import Shot
from fanops.config import Config
from fanops.controlio import write_text_atomic
from fanops.errors import RenderRefused, ToolchainMissingError, reason
from fanops.log import get_logger
from fanops.models import Source
from fanops.reframe_vf import HEIGHT, WHOLE, WIDTH, WITH_BARS, Crop, Face, around, is_upright, middle
from fanops.speech_trust import window_has_trusted_speech
from fanops.stage_lock import stage_lock

# How the detector looks at a range. Another number here needs another `_VERSION`.
_FPS = 9  # often enough to see a mouth move
_WIDTH = 960  # of a picture, in pixels: on smaller ones a face that is far away is missed
_SURE = 0.6  # what the detector is less sure of is no face
_SPECK = 0.06  # and neither is one lower than this share of the picture: it is an icon or somebody in the background
_VERSION = 5  # of the file that keeps the faces
_MODEL = Path(__file__).parent / "data" / "yunet_2023mar.onnx"
_LOOK_TIMEOUT = 60.0
_DETECTING = threading.Lock()  # the detector keeps the size of its picture from one call to the next

# The crop follows a face that is at one place, give or take `_FACE_SPREAD` of the width, in `_FACE_SHARE` of the pictures. It
# takes twice as many for a small face, because a pattern on a slide passes for one now and then, and for a face so far to the
# side that the crop loses the middle, where the other pictures have what they show.
_FACE_SHARE, _FACE_SPREAD, _SMALL_FACE, _ASIDE = 0.25, 0.08, 0.10, 0.15
_POSTER = 0.3  # a face this much weaker than the main one hangs on the wall behind it

# Two people: each is there in `_SIDE_SHARE` of the pictures that show anybody. They share the picture when they are there
# together, and about the same size.
_SIDE_SHARE, _TOGETHER, _ALIKE = 0.34, 0.65, 0.6
_GRID, _PRESENTER = 3, 1.4  # a video call has this many faces, and its presenter is this much larger than the others

# Who has the picture: one whose mouth moves this much more than the other's, for `_HOLD_S`. A turn under `_SHORTEST_S` is none.
_LOUDER, _HOLD_S, _SHORTEST_S = 1.2, 0.35, 1.5

# How much of the clip's height a face should fill, and how far the crop may zoom in for that. Among several people it moves
# over to the one it shows and hardly zooms.
_TALK_FILL, _MUSIC_FILL = 0.42, 0.26
_ZOOM, _ZOOM_FOR_A_TURN, _ZOOM_AMONG_SEVERAL = 1.6, 1.7, 1.15

Strategy = Literal["whole", "centre", "subject", "stack", "speakers"]
Content = Literal["multi-speaker-talk", "single-speaker-talk", "music", "silent", "no-people"]
Picture = list[Face]


class Turn(NamedTuple):
    """A part of the range, in seconds from its beginning, and the faces that its crops are placed on: none for the middle, and
    two for two crops on top of each other."""

    start: float
    end: float
    faces: tuple[Face, ...] = ()


class Framing(NamedTuple):
    """What the crop of one range follows, the shots this makes, and what it was read from."""

    strategy: Strategy
    shots: list[Shot]
    content_type: Content | Literal["-"] = "-"
    face_share: float = 0.0  # of the pictures that show a face
    centre: str = "-"  # of each crop, from the left edge of the video's picture


def resolve(cfg: Config, src: Source, start: float, end: float) -> Framing:
    """Frame one range of the video. An upright one is shown whole. When the faces cannot be looked for, this raises: a clip that
    shows the middle for that reason would look like one in which nobody is."""
    width, height = src.width, src.height
    if not width or not height:
        return Framing("whole", [Shot(start, end, (WITH_BARS,))])
    if is_upright(width, height):
        return Framing("whole", [Shot(start, end, (WHOLE,))])
    if not cfg.settings.FANOPS_SMART_FRAMING:
        return Framing("centre", [Shot(start, end, (middle(width, height).filter(),))])
    pictures = _faces(cfg, src, start, end)
    share = sum(map(bool, pictures)) / len(pictures)
    content = _content(src, start, end, pictures, share)
    strategy, turns = _follow(pictures, content, end - start)
    shots: list[Shot] = []
    centres: list[str] = []
    for turn in turns:
        crops = _crops(turn.faces, width, height, strategy, content)
        shown = tuple(crop.filter(HEIGHT // len(crops)) for crop in crops)
        shots.append(Shot(start + turn.start, start + turn.end, shown))
        centres.append("/".join(f"{(crop.x + crop.wide / 2) / width:.2f}" for crop in crops))
    return Framing(strategy, shots, content, round(share, 2), " ".join(centres))


def has_seen(cfg: Config, src: Source, start: float, end: float) -> bool:
    """`resolve` can answer without looking at the video."""
    whole = not src.width or not src.height or is_upright(src.width, src.height)
    return whole or not cfg.settings.FANOPS_SMART_FRAMING or _window(start, end) in _kept(cfg, src)


# --- what the detector sees ---


def _window(start: float, end: float) -> str:
    return f"{start:.2f}-{end:.2f}"


def _kept_in(cfg: Config, src: Source) -> Path:
    return cfg.agent_io / "framing" / f"{src.id}.detect.json"


def _kept(cfg: Config, src: Source) -> dict[str, list[list[list[float]]]]:
    """The ranges of the video that the detector has seen. A file of another version, or one that cannot be read, holds none."""
    path = _kept_in(cfg, src)
    if not path.exists():
        return {}
    try:
        kept = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        get_logger(cfg)("framing", src.id, "unreadable", level="warning", file=path.name, err=reason(e)[:160])
        return {}
    return kept["windows"] if kept["v"] == _VERSION else {}


def _faces(cfg: Config, src: Source, start: float, end: float) -> list[Picture]:
    """The faces in each picture of the range: those in the file, or those that the detector finds now."""
    with stage_lock(cfg, stage="framing", key=src.id):
        kept, window = _kept(cfg, src), _window(start, end)
        if window not in kept:
            kept[window] = [[list(face) for face in picture] for picture in _look(cfg, src, start, end)]
            _kept_in(cfg, src).parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(_kept_in(cfg, src), json.dumps({"v": _VERSION, "windows": kept}))
    return [[Face(*face) for face in picture] for picture in kept[window]]


_REMEDY = "run `uv sync --inexact --extra framing`, or set FANOPS_SMART_FRAMING=0 to crop to the middle"


def _detector(cfg: Config) -> tuple[Any, Any]:
    """OpenCV and its face detector, which is built once (`Host.faces` keeps it)."""
    with _DETECTING:
        if cfg.host.faces is None:
            cv2 = cfg.host.package("cv2")
            if cv2 is None:
                raise ToolchainMissingError(f"OpenCV is not installed, so no face can be looked for: {_REMEDY}")
            try:
                cfg.host.faces = cv2, cv2.FaceDetectorYN.create(str(_MODEL), "", (320, 320), _SURE)
            except (AttributeError, cv2.error) as e:  # an OpenCV without it, or one that cannot read the model
                raise ToolchainMissingError(f"the face detector does not start ({reason(e)[:120]}): {_REMEDY}") from e
        return cfg.host.faces


def _look(cfg: Config, src: Source, start: float, end: float) -> list[Picture]:
    """Take the pictures of the range in one run of ffmpeg, and find the faces in them."""
    cv2, detector = _detector(cfg)
    with TemporaryDirectory(prefix="fanops-") as folder:
        cut = ["-ss", f"{start:.3f}", "-i", src.source_path, "-t", f"{end - start:.3f}"]
        into = ["-vf", f"fps={_FPS},scale={_WIDTH}:-2", f"{folder}/%05d.jpg"]
        ran = cfg.host.run(["ffmpeg", "-y", *cut, *into], timeout=_LOOK_TIMEOUT)
        files = sorted(Path(folder).glob("*.jpg"))
        if ran.returncode != 0 or not files:
            why = f"no pictures to look for faces in: ffmpeg rc={ran.returncode}"
            raise RenderRefused("failed", why, ran.stderr)
        try:
            with _DETECTING:
                return _seen(cv2, detector, files)
        except cv2.error as e:
            why, window = reason(e)[:160], _window(start, end)
            get_logger(cfg)("framing", src.id, "detector_failed", level="error", window=window, err=why)
            raise RenderRefused("failed", f"the face detector failed: {why}") from e


def _seen(cv2: Any, detector: Any, files: list[Path]) -> list[Picture]:
    """The faces of each picture, the main one first. For the main one on each side of the middle it says how much the mouth
    changed since the picture before."""
    mouths: dict[bool, Any] = {}
    pictures: list[Picture] = []
    for file in files:
        image = cv2.imread(str(file))
        tall, wide = image.shape[:2]
        detector.setInputSize((wide, tall))
        rows = detector.detect(image)[1]
        found = [] if rows is None else [(_face(row, wide, tall), row) for row in rows]
        picture: Picture = []
        measured: set[bool] = set()
        for face, row in sorted(found, key=lambda f: _rank(f[0]), reverse=True):
            on_the_left = face.cx < 0.5
            if face.height < _SPECK:
                continue
            if on_the_left not in measured and (mouth := _mouth(cv2, image, row)) is not None:
                if on_the_left in mouths:
                    face = face._replace(mouth=round(float(cv2.absdiff(mouth, mouths[on_the_left]).mean()), 2))
                mouths[on_the_left] = mouth
            measured.add(on_the_left)
            picture.append(face)
        pictures.append(picture)
    return pictures


def _face(row: Any, wide: int, tall: int) -> Face:
    """A row of the detector holds the box, both eyes, the nose, both corners of the mouth, and how sure it is."""
    x, y, w, h = (float(number) for number in row[:4])
    eyes = (float(row[5]) + float(row[7])) / 2
    shares = ((x + w / 2) / wide, (y + h / 2) / tall, h / tall, eyes / tall, float(row[14]), w / wide)
    return Face(*(round(min(1.0, max(0.0, share)), 4) for share in shares))


def _mouth(cv2: Any, image: Any, row: Any) -> Any:
    """The mouth of a face as a small grey picture, or None when it lies on the picture's edge."""
    right_x, right_y, left_x, left_y = (float(number) for number in row[10:14])
    x, y, half = (right_x + left_x) / 2, (right_y + left_y) / 2, 0.7 * max(8.0, abs(left_x - right_x))
    tall, wide = image.shape[:2]
    x0, x1 = max(0, int(x - half)), min(wide, int(x + half))
    y0, y1 = max(0, int(y - 0.8 * half)), min(tall, int(y + 0.8 * half))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    return cv2.resize(cv2.cvtColor(image[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY), (48, 32))


# --- who is in it ---


def _rank(face: Face) -> tuple[float, float]:
    return face.score, face.height


def _main(faces: Picture) -> Face:
    return max(faces, key=_rank)


def _weight(face: Face) -> float:
    return face.score * face.height


def _typical(faces: list[Face]) -> Face:
    return Face(*(median(numbers) for numbers in zip(*faces, strict=True)))


def _people(pictures: list[Picture]) -> int:
    """How many people a picture of the range shows, the middle of all counts."""

    def count(faces: Picture) -> int:
        return sum(_weight(face) >= _POSTER * _weight(_main(faces)) for face in faces)

    return sorted(map(count, pictures))[len(pictures) // 2]


def _two_people(pictures: list[Picture]) -> tuple[list[Face], list[Face], int] | None:
    """The main face on the left and on the right in each picture, and how often both are there, when these are two people. One
    who has turned away in most pictures still counts: at its best a face is no poster."""
    anybody = [picture for picture in pictures if picture]
    lefts = [[face for face in picture if face.cx < 0.5 - _FACE_SPREAD] for picture in anybody]
    rights = [[face for face in picture if face.cx > 0.5 + _FACE_SPREAD] for picture in anybody]
    left, right = [_main(faces) for faces in lefts if faces], [_main(faces) for faces in rights if faces]
    both = sum(bool(a and b) for a, b in zip(lefts, rights, strict=True))
    enough = max(2, round(_SIDE_SHARE * len(anybody)))
    if not both or min(len(left), len(right)) < enough:
        return None
    best = max(_weight(face) for picture in anybody for face in picture)
    if min(max(map(_weight, left)), max(map(_weight, right))) < _POSTER * best:
        return None
    return left, right, both


def _content(src: Source, start: float, end: float, pictures: list[Picture], share: float) -> Content:
    """What kind of range it is. It decides between one person and several, and how close the crop goes."""
    if share < _FACE_SHARE:
        return "no-people"
    if not window_has_trusted_speech(src, start, end):
        return "music" if src.vocals else "silent"
    several = _people(pictures) >= 2 or _two_people(pictures) is not None
    return "multi-speaker-talk" if several else "single-speaker-talk"


# --- what the crop follows ---


def _follow(pictures: list[Picture], content: Content, seconds: float) -> tuple[Strategy, list[Turn]]:
    """The small faces of a video call do not talk to its presenter in the picture, so the crop stays with that one."""
    talk, grid = content == "multi-speaker-talk", _people(pictures) >= _GRID
    one = _presenter(pictures) if talk and grid else _subject(pictures)
    if talk and not (grid and one):
        if turns := _turns(pictures, seconds):
            return "speakers", turns
        if pair := _pair(pictures):
            return "stack", [Turn(0.0, seconds, pair)]
    return ("subject", [Turn(0.0, seconds, (one,))]) if one else ("centre", [Turn(0.0, seconds)])


def _subject(pictures: list[Picture]) -> Face | None:
    """The main face, when it is at one place in enough pictures."""
    faces = sorted(_main(picture) for picture in pictures if picture)
    if not faces:
        return None
    places = [face.cx for face in faces]
    around_each = ((bisect_left(places, x - _FACE_SPREAD), bisect_right(places, x + _FACE_SPREAD)) for x in places)
    first, last = max(around_each, key=lambda some: some[1] - some[0])
    there = faces[first:last]
    face = _typical(there)
    clear = face.height >= _SMALL_FACE and abs(face.cx - 0.5) <= _ASIDE
    return face if len(there) >= (1 if clear else 2) * _FACE_SHARE * len(pictures) else None


def _presenter(pictures: list[Picture]) -> Face | None:
    """The large face in a grid of small ones, as in a video call. Its size tells it apart: the detector is often surer about one
    of the small ones."""
    grids = [sorted(p, key=lambda face: face.height, reverse=True) for p in pictures if len(p) >= _GRID]
    presenter = _typical([grid[0] for grid in grids])
    others = median(face.height for grid in grids for face in grid[1:])
    return presenter if presenter.height >= _PRESENTER * others else None


def _pair(pictures: list[Picture]) -> tuple[Face, Face] | None:
    """Two people of about the same size who are there together most of the time. No upright crop could show both."""
    found = _two_people(pictures)
    if found is None or _people(pictures) != 2:
        return None
    left, right, both = found
    weaker, stronger = sorted((max(map(_weight, left)), max(map(_weight, right))))
    if both < _TOGETHER * max(len(left), len(right)) or weaker < _ALIKE * stronger:
        return None
    return _typical(left), _typical(right)


def _sides(picture: Picture) -> dict[str, Face]:
    """The main face on the left and on the right."""
    left, right = [face for face in picture if face.cx < 0.5], [face for face in picture if face.cx >= 0.5]
    return {side: _main(faces) for side, faces in (("left", left), ("right", right)) if faces}


def _talker(sides: dict[str, Face]) -> str | None:
    """Whose mouth moves clearly more. Somebody who is alone in the picture has it."""
    if len(sides) < 2:
        return next(iter(sides), None)
    left, right = sides["left"].mouth, sides["right"].mouth
    if left and left >= _LOUDER * right:
        return "left"
    return "right" if right and right >= _LOUDER * left else None


def _holders(talkers: list[str | None]) -> list[str | None]:
    """Who has the picture at each moment: it goes to the other one after `_HOLD_S` of talk, so a single sound does not cut."""
    holders: list[str | None] = []
    holder = other = None
    talked = 0
    for talker in talkers:
        if talker == holder:
            other, talked = None, 0
        elif talker is not None:
            talked = talked + 1 if talker == other else 1
            other = talker
            if holder is None or talked >= round(_HOLD_S * _FPS):
                holder, other, talked = talker, None, 0
        holders.append(holder)
    return holders


def _turns(pictures: list[Picture], seconds: float) -> list[Turn]:
    """Who has the picture when, for one person on the left and one on the right; empty when it is one of them all the time. A
    short turn goes to the one before it: cutting away and back at once is a flicker."""
    sides = [_sides(picture) for picture in pictures]
    holders = _holders([_talker(there) for there in sides])
    turns: list[Turn] = []
    for holder, group in groupby(range(len(sides)), key=holders.__getitem__):
        if holder is None:
            continue
        at = list(group)
        faces = [sides[n][holder] for n in at if holder in sides[n]]
        heights = sorted(face.height for face in faces)
        # A microphone or a turned head makes a face look smaller than it is, so its height comes from the clearer pictures.
        face = _typical(faces)._replace(height=heights[round(0.75 * (len(heights) - 1))])
        turn = Turn(at[0] / _FPS, (at[-1] + 1) / _FPS, (face,))
        same_place = turns and abs(turns[-1].faces[0].cx - face.cx) <= _FACE_SPREAD
        if turns and (same_place or turn.end - turn.start < _SHORTEST_S):
            turns[-1] = turns[-1]._replace(end=turn.end)
        else:
            turns.append(turn)
    if len(turns) > 1 and turns[0].end - turns[0].start < _SHORTEST_S:
        del turns[0]
    if len(turns) < 2:
        return []
    return [turns[0]._replace(start=0.0), *turns[1:-1], turns[-1]._replace(end=seconds)]


def _crops(faces: tuple[Face, ...], width: int, height: int, strategy: Strategy, content: Content) -> list[Crop]:
    if not faces:
        return [middle(width, height)]
    fill = _MUSIC_FILL if content == "music" else _TALK_FILL
    alone = _ZOOM_AMONG_SEVERAL if content == "multi-speaker-talk" else _ZOOM
    zoom = _ZOOM_FOR_A_TURN if strategy == "speakers" else alone
    shape = WIDTH * len(faces) / HEIGHT
    return [around(face, width, height, fill=fill, zoom_max=zoom, shape=shape) for face in faces]
