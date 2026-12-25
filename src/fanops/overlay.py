"""The hook that is burned into the first seconds of a clip: its subtitle file (ASS, which libass draws), and whether this
Mac's ffmpeg can draw one."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

from fanops.host import Host
from fanops.reframe_vf import HEIGHT, WIDTH

_SHOWN_S = 2.5  # how long the hook stands, from the clip's first picture on, and it fades out in the last of it
_FADE_MS = 200

# The card: at most two lines, as large as they allow, between these two sizes (shares of the clip's height). How wide a line
# gets is an estimate, a letter being about this wide at the font's size.
_LINES = 2
_LARGEST, _SMALLEST = 0.072, 0.052
_LETTER = 0.45
_SIDE = 60  # free on each side, in pixels
_ROOM = WIDTH - 2 * _SIDE


def _escape_text(text: str) -> str:
    """The hook as the text of an ASS line: a line break has a sign of its own there, and braces would hide what is between
    them."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\N")
    return text.replace("{", "").replace("}", "")


def _font_size(hook: str) -> int:
    """The largest size at which the hook fits on the card. A longer one takes the smallest, and a line more."""
    fits = int(_LINES * _ROOM / (len(hook) * _LETTER))
    return max(round(HEIGHT * _SMALLEST), min(round(HEIGHT * _LARGEST), fits))


def hook_legibility_warnings(hook: str) -> list[str]:
    """What will be hard to read about this hook, by the same estimate. It is burned all the same."""
    hook = hook.strip()
    size = _font_size(hook)
    lines, longest = math.ceil(len(hook) * _LETTER * size / _ROOM), max(map(len, hook.split()))
    warnings = [f"about {lines} lines at {size} px"] if lines > _LINES else []
    if longest * _LETTER * size > _ROOM:
        warnings.append(f"a word of {longest} letters is wider than the card")
    return warnings


def hook_ass(hook: str, seconds: float, font: str) -> str:
    """The subtitle file for the hook of a clip this long: white and bold with a thick black edge, in the middle of the picture,
    which reads on any footage without a box behind it. The last number of the style, -1, lets libass find out in which
    direction a line runs: with 1 an Arabic hook has its end sign, and every Latin word in it, on the wrong side."""
    white, black = "&H00FFFFFF", "&H00000000"
    look = f"{white},{white},{black},{black},-1,0,0,0,100,100,0,0,1,4,2,5,{_SIDE},{_SIDE},0,-1"
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        f"PlayResX: {WIDTH}",
        f"PlayResY: {HEIGHT}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, "
        "StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: HOOK,{font},{_font_size(hook.strip())},{look}",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        f"Dialogue: 0,0:00:00.00,0:00:{min(_SHOWN_S, seconds):05.2f},HOOK,,0,0,0,,"
        f"{{\\fad(0,{_FADE_MS})}}{_escape_text(hook)}",
    ]
    return "\n".join(lines) + "\n"


def subtitles_vf(ass_path: Path) -> str:
    """The ffmpeg filter that draws this subtitle file. In a filter, `\\`, `'`, `:` and `,` have a meaning of their own, so the
    path stands in quotes and these are escaped, the backslash first."""
    path = str(ass_path).replace("\\", "\\\\").replace("'", "'\\''").replace(":", "\\:").replace(",", "\\,")
    return f"subtitles='{path}'"


# `-filters` is an instant probe of what ffmpeg can do: a hang means a broken install.
_PROBE_TIMEOUT = 30.0


def ffmpeg_has_textfilter(host: Host) -> bool:
    """This Mac's ffmpeg can draw a subtitle file. It is asked once; without an answer (no ffmpeg, a crash, a hang) it cannot,
    and the next clip asks again."""
    if host.draws_text is None:
        try:
            r = host.run(["ffmpeg", "-hide_banner", "-filters"], timeout=_PROBE_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return False
        if r.returncode != 0:
            return False
        host.draws_text = "subtitles" in r.stdout
    return host.draws_text
