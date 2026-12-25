"""The way of a file from `01_inbox` into the library: what waits, and what is refused."""

import os
from pathlib import Path

import pytest

from fanops.config import Config
from fanops.host import Host
from fanops.ingest import _still_written
from fanops.ledger import Ledger
from tests.conftest import TOOLS, run_cli
from tests.fakes import FakeHost, video_tools
from tests.fixtures.ffmpeg_stderr import logged

FINDER_COPIES = 443779200  # 24 January 1984, see `test_what_finder_is_still_copying_waits`


def _mac(tmp_path, **run) -> Config:
    return Config(tmp_path, env={}, host=FakeHost(run={**video_tools(), **run}))


def _drop(cfg, name: str, content: bytes = b"") -> Path:
    file = cfg.inbox / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content or name.encode())
    return file


def _files(folder: Path) -> list[str]:
    return sorted(f.name for f in folder.glob("*"))


def test_a_file_still_being_copied_waits(tmp_path):
    says = ["p501\nf7\naw\n"]  # lsof about a file that a program has open for writing
    cfg = _mac(tmp_path, lsof=lambda *_, **__: says[0])
    video = _drop(cfg, "show.mp4", b"the first half, ")
    run_cli(cfg, "run")
    assert Ledger.load(cfg).sources == {} and video.exists()
    assert {(r["unit_id"], r["bytes"]) for r in logged(cfg, "copying")} == {("show.mp4", "16")}
    with video.open("ab") as f:
        f.write(b"the second half")
    says[0] = "p502\nf3\nar\n"  # the copy is complete, and somebody is watching it
    run_cli(cfg, "run")
    [source] = Ledger.load(cfg).sources.values()
    assert Path(source.source_path).read_bytes() == b"the first half, the second half"


@pytest.mark.integration
@pytest.mark.macos_only
@pytest.mark.parametrize("dropped", ["show.mp4", "shoot"], ids=["a file", "a folder"])
def test_what_finder_is_still_copying_waits(tmp_path, dropped):
    """Measured on macOS 27.2: until its copy is complete, Finder gives what was dropped the creation date 24 January
    1984, a folder's files keep theirs, and no list of open files shows the copy."""
    cfg = _mac(tmp_path)
    video = _drop(cfg, "show.mp4" if dropped == "show.mp4" else "shoot/day 1/show.mp4")
    before = os.stat(cfg.inbox / dropped).st_birthtime
    os.utime(cfg.inbox / dropped, (FINDER_COPIES, FINDER_COPIES))  # an older change date takes the creation date along
    assert _still_written(cfg.host, cfg.inbox, video)
    run_cli(cfg, "run")
    assert Ledger.load(cfg).sources == {} and video.exists() and before != FINDER_COPIES


@pytest.mark.integration
@pytest.mark.macos_only
def test_macos_says_which_file_is_still_written(tmp_path):
    video = tmp_path / "show é 1.mp4"
    with video.open("wb"):
        assert _still_written(Host(TOOLS), tmp_path, video)
    with video.open("rb"):
        assert not _still_written(Host(TOOLS), tmp_path, video)


def test_a_song_called_taxi_is_a_video(tmp_path):
    cfg = _mac(tmp_path)
    for name in ("Taxi.mp4", "Bankroll freestyle.mp4", "Disagreement at the studio.mov"):
        _drop(cfg, name)
    for name in ("Tax return 2024.mp4", "bank_statement.mov", "Contracts.mp4", "my ID.mov"):
        _drop(cfg, name)
    run_cli(cfg, "run")
    assert len(Ledger.load(cfg).sources) == 3 and len(_files(cfg.inbox / ".ingested")) == 3
    assert _files(cfg.inbox / "refused") == ["Contracts.mp4", "Tax return 2024.mp4", "bank_statement.mov", "my ID.mov"]


def test_a_refused_file_is_kept_with_its_reason(tmp_path):
    ffprobe = video_tools()["ffprobe"]
    cfg = _mac(tmp_path, ffprobe=lambda argv, **call: "" if argv[-1].endswith(".m4a") else ffprobe(argv, **call))
    for name in ("my passport.mov", "cover.jpg", "shoot/voice.m4a"):
        _drop(cfg, name)
    run_cli(cfg, "run")
    run_cli(cfg, "run")
    assert _files(cfg.inbox / "refused") == ["cover.jpg", "my passport.mov", "voice.m4a"]
    assert Ledger.load(cfg).sources == {} and not (cfg.inbox / ".ingested").exists()
    assert {r["unit_id"]: r["reason"] for r in logged(cfg, "refused")} == {
        "cover.jpg": "a picture",
        "my passport.mov": "the name of a private paper",
        "voice.m4a": "no video in it",
    }
    assert len(logged(cfg, "refused")) == 3  # the second pass did not look at them again


def test_an_upload_on_its_way_is_not_swept_away(tmp_path):
    cfg = _mac(tmp_path)
    now, day = cfg.host.now().timestamp(), 86400
    for name, age in {"on its way.mp4.uploadpart": 60, "given up.mp4.uploadpart": 2 * day, "old.part": 2 * day}.items():
        os.utime(_drop(cfg, name), (now - age, now - age))
    run_cli(cfg, "run")
    assert [f.name for f in cfg.inbox.iterdir() if f.is_file()] == ["on its way.mp4.uploadpart"]
