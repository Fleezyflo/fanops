"""The crop that turns a video of another shape into a 9:16 picture: how far it zooms in on a face, and where it sits so that the
whole face stays in it. Everything here is arithmetic; what the crop follows is `framing`'s decision."""

from __future__ import annotations

from typing import NamedTuple

# The size of every clip. The hook burned into it is laid out for the same size (`overlay.hook_ass`).
WIDTH, HEIGHT = 1080, 1920

_MARGIN = 0.05  # kept free between a face and each edge of its crop, as a share of the video's picture
_EYE_LINE = 0.40  # where the eyes stand in the finished picture, from its top
# Somebody this small is far away, often in profile behind a microphone: they are shown with what is around them.
_FAR_FACE, _FAR_ZOOM = 0.18, 1.25

WHOLE = f"scale={WIDTH}:{HEIGHT},setsar=1"
# For a video whose size nobody knows: a crop could ask for a part that is not there.
WITH_BARS = (
    f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,setsar=1"
)


class Face(NamedTuple):
    """A face in one picture, or the middle of the same face in many. Every length is a share of the picture's width or
    height. `mouth` is how much the mouth changed since the picture before."""

    cx: float
    cy: float
    height: float
    eyes: float
    score: float
    width: float
    mouth: float = 0.0


class Crop(NamedTuple):
    """A part of the video's picture, in pixels."""

    wide: int
    tall: int
    x: int
    y: int

    def filter(self, tall: int = HEIGHT) -> str:
        """Cut this part out and bring it to the clip's width and `tall`."""
        return f"crop={self.wide}:{self.tall}:{self.x}:{self.y},scale={WIDTH}:{tall},setsar=1"


def is_upright(width: int, height: int) -> bool:
    return abs(width / height - WIDTH / HEIGHT) < 0.01


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


def _tallest(width: int, height: int, shape: float) -> int:
    """How tall the largest crop of this shape (its width by its height) is."""
    return height if width / height > shape else round(width / shape)


def middle(width: int, height: int) -> Crop:
    """The largest 9:16 crop, in the middle of the picture."""
    tall = _tallest(width, height, WIDTH / HEIGHT)
    wide = min(round(tall * WIDTH / HEIGHT), width)
    return Crop(wide, tall, (width - wide) // 2, (height - tall) // 2)


def around(face: Face, width: int, height: int, *, fill: float, zoom_max: float, shape: float = WIDTH / HEIGHT) -> Crop:
    """The crop of this shape in which the face is `fill` of the height, unless that takes more zoom than `zoom_max`. It is
    larger where the whole face with its margin needs more, and it never leaves the picture."""
    tallest = _tallest(width, height, shape)
    if face.height < _FAR_FACE:
        zoom_max = min(zoom_max, _FAR_ZOOM)
    for_the_face = max((face.height + 2 * _MARGIN) * height, (face.width + 2 * _MARGIN) * width / shape)
    tall = min(tallest, max(round(face.height * height / fill), round(tallest / zoom_max), round(for_the_face)))
    wide = min(round(tall * shape), width)
    x = round(face.cx * width - wide / 2)
    y = round(face.eyes * height - _EYE_LINE * tall)
    chin = round((face.cy + face.height / 2 + _MARGIN) * height) - tall
    crown = round((face.cy - face.height / 2 - _MARGIN) * height)
    if chin <= crown:
        y = _clamp(y, chin, crown)
    return Crop(wide, tall, _clamp(x, 0, width - wide), _clamp(y, 0, height - tall))
