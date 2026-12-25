# Decision: the crop of a wide video needs OpenCV, and says so

**Status:** accepted in July 2026 (PR 633), and changed in December 2026 with the rewrite of `framing.py`.

**Decided.** With smart framing on, a wide video is not cut when nobody can look for faces in it. A clip that shows the
middle because the detector is broken looks exactly like one in which nobody is, so the operator would never learn of it.

| What is wrong | What happens |
|---|---|
| OpenCV is not installed, or its face detector does not start (`framing._detector`) | the cut is refused, kind `toolchain`; it is due again in the next pass, and `clip/render_deferred` names the remedy |
| ffmpeg gives no pictures, or the detector fails on them (`framing._look`) | the cut is refused, kind `failed`, and nothing is kept, so the next try looks again; after the third one the Library shows the reason |
| the detector works and finds nobody | the crop shows the middle: an answer like any other, kept with the video |
| `FANOPS_SMART_FRAMING=0`, or an upright video | nothing is looked for, and OpenCV is not needed |

**One detector for a process.** Until December 2026 each clip built its own, because a detector keeps the size of its
picture from one call to the next. Now `Host.faces` keeps one, and `framing._DETECTING` lets one clip at a time use it.

**Tests:** `tests/test_framing.py`.
