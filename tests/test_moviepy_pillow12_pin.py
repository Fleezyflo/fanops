# tests/test_moviepy_pillow12_pin.py — [compose] pins MoviePy as a commit archive (the pyproject comment says why):
# the pin is immutable, uv.lock holds that archive's hash, Pillow is past MoviePy 2.2.1's cap, and a wrapping
# TextClip renders under it. Delete this file with the pin.
from __future__ import annotations

import re, tomllib
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_PIN = re.compile(r"^moviepy @ (?P<url>https://\S+/archive/[0-9a-f]{40}\.tar\.gz)#sha256=(?P<sha>[0-9a-f]{64})$")


def _compose_pin() -> re.Match:
    """The pin as (url, sha). A branch, tag or git+ ref can move and has no hash, so it does not match."""
    reqs = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    (req,) = reqs["compose"]
    pin = _PIN.match(req)
    assert pin, f"[compose] must name a 40-hex commit archive with its #sha256=, not {req!r}"
    return pin


def _locked(name: str) -> dict:
    (pkg,) = [p for p in tomllib.loads((_ROOT / "uv.lock").read_text(encoding="utf-8"))["package"] if p["name"] == name]
    return pkg


def test_uv_lock_holds_the_archive_pyproject_names():
    """`uv lock` keeps an entry whose hash differs from the fragment, so only this comparison sees that drift."""
    pin, pkg = _compose_pin(), _locked("moviepy")
    assert pkg["source"] == {"url": pin["url"]}
    assert pkg["sdist"]["hash"] == f"sha256:{pin['sha']}"


def test_uv_lock_resolves_pillow_past_the_moviepy_cap():
    """MoviePy 2.2.1 caps pillow<12; Pillow 11 carries known advisories."""
    assert int(_locked("pillow")["version"].split(".")[0]) >= 12


@pytest.mark.integration
def test_real_moviepy_wrapping_textclip_renders_under_pillow_12():
    """The pin's whole point, proven on real installs. MoviePy 2.2.1-release sizes captions with
    Pillow's private `ImageDraw._multiline_spacing`, dropped after Pillow 11.2 (upstream CHANGELOG:
    "Fix TextClip broken with Pillow > 11.2"); commit 97316f37 ships its own. A CAPTION TextClip long
    enough to WRAP is the only path through that code, so a one-liner would pass even on a bad pin.
    Skipped where .[compose] is absent (unit lane); FANOPS_REQUIRE_E2E=1 turns that skip into a
    failure on the e2e lane, which is the lane where the pin actually has to hold."""
    pytest.importorskip("moviepy")
    import PIL
    from fanops.compose import TemplateSpec, _text_layer
    assert int(PIL.__version__.split(".")[0]) >= 12, (
        f"Pillow is {PIL.__version__} — this smoke only proves the pin against Pillow 12+")

    def raster(text):
        clip = _text_layer(text, TemplateSpec(), 720, 1280, top=True)
        try: return clip.get_frame(0)                            # forces the Pillow text raster
        finally: clip.close()

    one = raster("DROP")
    many = raster("WAIT FOR THE BEAT TO DROP BECAUSE THIS IS THE PART EVERYONE REWINDS TWICE")
    # Taller than the single-line raster == the caption really wrapped, so line spacing was computed
    # — no magic pixel constant, and a one-liner (which never reaches the shim) cannot satisfy it.
    assert many.shape[0] > one.shape[0], f"caption did not wrap: {many.shape} vs {one.shape}"
    assert many.shape[1] <= int(720 * 0.9) + 8                   # honoured the caption wrap width
