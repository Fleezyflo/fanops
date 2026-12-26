"""Cut a moment into its one clip: the ranges of the video that it names, framed for an upright screen (`framing`), with its
hook burned into the first seconds (`overlay`). The stamp beside a clip says which ffmpeg command made it, so a clip is cut
again when, and only when, that command has changed (`render_fingerprint`)."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import NamedTuple

from fanops import framing, overlay
from fanops.clip_ffmpeg import Shot, clip_command, run_cut
from fanops.config import Config
from fanops.errors import RenderRefused, StageBusyError, ToolchainMissingError
from fanops.ids import child_id
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Clip, ClipState, Moment, MomentState, Source, on_screen_hook
from fanops.render_fingerprint import stamp_of
from fanops.stage_lock import stage_lock
from fanops.window_math import ranges_of

# The one shape every platform takes. The text is part of each clip's id: another text would give every clip a new name.
SHAPE = "9:16"


def source_on_disk(src: Source | None) -> bool:
    """The file a render reads (`Source.source_path`, as ffmpeg opens it) is on disk."""
    return src is not None and bool(src.source_path) and Path(src.source_path).is_file()


def clip_id(moment_id: str) -> str:
    """The name of a moment's one clip, and of its file."""
    return child_id("clip", moment_id, SHAPE)


class _Plan(NamedTuple):
    """What a cut is made of."""

    framings: list[framing.Framing]
    shots: list[Shot]
    seconds: float
    hook: str  # the subtitle file that shows the hook, or nothing
    stamp: str


def _plan(cfg: Config, src: Source, m: Moment) -> _Plan:
    ranges = ranges_of(m, src.duration)
    framings = [framing.resolve(cfg, src, start, end) for start, end in ranges]
    shots = [shot for framed in framings for shot in framed.shots]
    seconds, text = sum(end - start for start, end in ranges), on_screen_hook(m.hook)
    hook = overlay.hook_ass(text, seconds, cfg.settings.FANOPS_SUBTITLE_FONT) if text else ""
    # The id of a video is made from what is in it (`ids.make_id`).
    return _Plan(framings, shots, seconds, hook, stamp_of(clip_command(src.id, "", shots, hook)))


def _stamp_file(file: Path) -> Path:
    return file.with_suffix(".render.json")


def _has_stamp(cfg: Config, file: Path, stamp: str) -> bool:
    """The file is there and was made by this cut. A stamp nobody can read says nothing."""
    beside = _stamp_file(file)
    if not file.exists() or not beside.exists():
        return False
    try:
        return json.loads(beside.read_text()).get("cmd") == stamp
    except (OSError, ValueError) as e:
        get_logger(cfg)("clip", file.stem, "stamp_unreadable", level="warning", err=str(e)[:160])
        return False


class Cut(NamedTuple):
    """A clip that is ready to be put in its place: its row, and its new file unless the one that is there is this cut."""

    row: Clip
    stamp: str
    new: Path | None

    def put(self) -> None:
        if self.new is not None:
            os.replace(self.new, self.row.path)
            _stamp_file(Path(self.row.path)).write_text(json.dumps({"cmd": self.stamp}))


@contextmanager
def _refusals() -> Generator[None]:
    """Whatever keeps a clip from being cut leaves as `RenderRefused`."""
    try:
        yield
    except StageBusyError as e:
        raise RenderRefused("busy", "another process is cutting this clip") from e
    except (ToolchainMissingError, OSError) as e:
        raise RenderRefused("toolchain", f"{type(e).__name__}: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise RenderRefused("failed", f"{e.cmd[0]} timed out after {e.timeout:.0f}s", e.stderr) from e


@contextmanager
def cutting(led: Ledger, cfg: Config, moment_id: str) -> Generator[Cut]:
    """Cut the moment's clip next to its place, and hold it until the caller puts it there: an earlier file stays the clip until
    then, and for good when the caller does not. One that could not be cut raises `RenderRefused`. This does not wait for
    another process that is cutting the same clip."""
    m = led.moments[moment_id]
    file = cfg.clips / f"{clip_id(moment_id)}.mp4"
    new = file.with_suffix(".mp4.part.mp4")  # ffmpeg takes the format from the last ending
    with ExitStack() as held:
        with _refusals():
            held.enter_context(stage_lock(cfg, stage="render", key=file.stem, timeout=0))
            held.callback(new.unlink, missing_ok=True)
            cut = _cut(cfg, led.sources[m.parent_id], m, file, new)
        yield cut


def _cut(cfg: Config, src: Source, m: Moment, file: Path, new: Path) -> Cut:
    plan, cid = _plan(cfg, src, m), file.stem
    followed = "+".join(dict.fromkeys(framed.strategy for framed in plan.framings))
    row = Clip(id=cid, parent_id=m.id, path=str(file), cut_seconds=round(plan.seconds, 3), framing=followed)
    if _has_stamp(cfg, file, plan.stamp):
        return Cut(row, plan.stamp, None)
    cfg.clips.mkdir(parents=True, exist_ok=True)
    drawn = _hook_filter(cfg, m, cid, plan.hook) if plan.hook else ""
    run_cut(cfg.host, clip_command(src.source_path, str(new), plan.shots, drawn), plan.shots)
    each = {
        "content_type": "+".join(framed.content_type for framed in plan.framings),
        "face_share": "+".join(f"{framed.face_share:.2f}" for framed in plan.framings),
        "centre": "+".join(framed.centre for framed in plan.framings),
    }
    get_logger(cfg)("clip", cid, "framed", strategy=followed, spans=len(plan.framings), **each)
    return Cut(row, plan.stamp, new)


def _hook_filter(cfg: Config, m: Moment, cid: str, hook: str) -> str:
    """Write the hook's subtitle file, for the filter that draws it. A clip whose hook cannot be drawn is not cut."""
    if not overlay.ffmpeg_has_textfilter(cfg.host):
        raise RenderRefused("toolchain", "this ffmpeg cannot draw text, so the hook cannot be burned")
    if warnings := overlay.hook_legibility_warnings(on_screen_hook(m.hook) or ""):
        get_logger(cfg)("clip", cid, "hook_legibility", warning="; ".join(warnings))
    file = cfg.clips / f"{cid}.ass"
    file.write_text(hook, encoding="utf-8")
    return overlay.subtitles_vf(file)


def is_up_to_date(cfg: Config, src: Source, m: Moment) -> bool:
    """The moment's clip is what today's rules make of it. One whose range nobody has looked at yet is not: that takes the
    detector, and `cutting` does it."""
    if not all(framing.has_seen(cfg, src, start, end) for start, end in ranges_of(m, src.duration)):
        return False
    return _has_stamp(cfg, cfg.clips / f"{clip_id(m.id)}.mp4", _plan(cfg, src, m).stamp)


def render_moment(led: Ledger, cfg: Config, moment_id: str) -> tuple[Ledger, Clip]:
    """Cut the moment's clip, or take the file that the same cut left. When that cannot be done, the ledger and an earlier file
    stay as they are (`RenderRefused`)."""
    with cutting(led, cfg, moment_id) as cut:
        cut.put()
    record_cut(led, cut.row)
    return led, led.clips[cut.row.id]


def record_cut(led: Ledger, row: Clip) -> None:
    """Write a new cut down. A clip that was cut before keeps its captions, and its state too unless that was an error; an
    uploaded copy of it is not this file."""
    old = led.clips.get(row.id)
    if old is None:
        led.add_clip(row)
    else:
        new = {"path": row.path, "cut_seconds": row.cut_seconds, "framing": row.framing, "media_url": None}
        led.clips[row.id] = old.model_copy(update=new)
        if old.state is ClipState.error:
            captioned = ClipState.captioned if old.meta_captions else ClipState.rendered
            led.set_clip_state(row.id, captioned, error_reason=None)
    led.moments[row.parent_id] = led.moments[row.parent_id].model_copy(update={"render_attempts": 0})
    led.set_moment_state(row.parent_id, MomentState.clipped, error_reason=None)
