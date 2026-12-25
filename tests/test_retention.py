"""What goes and what stays in the data folder (`fanops.retention`)."""

from __future__ import annotations

import fcntl
import json
import os
from datetime import timedelta

import pytest

from fanops import daemon
from fanops.config import Config
from fanops.doctor import build_health_report
from fanops.ledger import Ledger
from fanops.models import PostState
from fanops.retention import LOG_BYTES, clean_up, unknown
from tests.conftest import post_waits
from tests.fakes import FakeHost


@pytest.fixture
def cfg(tmp_path) -> Config:
    cfg = Config(tmp_path, host=FakeHost())
    with Ledger.transaction(cfg):  # an empty one
        return cfg


def _put(cfg, name, days, text="x"):
    """A file of the data folder, last written `days` ago."""
    f = cfg.base / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    written = (cfg.host.now() - timedelta(days=days)).timestamp()
    os.utime(f, (written, written))
    return f


def _left(cfg, *names):
    return [name for name in names if (cfg.base / name).exists()]


def _said(cfg):
    lines = map(json.loads, cfg.log_path.read_text().splitlines()) if cfg.log_path.exists() else ()
    return [(r["unit_id"], r["outcome"]) for r in lines if r["stage"] == "clean"]


def test_a_clip_file_is_never_removed(cfg):
    """Nor is a video, or what the steps found out about one."""
    kept = (
        *(
            "03_clips/clip_1.mp4",
            "03_clips/batch_1/src_1/clip_2.mp4",
            "01_inbox/.ingested/a.mov",
            "02_sources/src_1.mp4",
        ),
        *(
            "04_agent_io/transcripts/src_1.json",
            "04_agent_io/transcripts/src_1.mp3",
            "06_published/2025-01-01/post_1.json",
        ),
    )
    for name in kept:
        _put(cfg, name, 900)
    clean_up(cfg, remove=True)
    assert _left(cfg, *kept) == list(kept)
    assert _said(cfg) == []


def test_an_unknown_file_is_never_deleted(cfg):
    for name in ("00_control/ledger.json.bak", "05_scheduled/old/post_1.json", "00_control/.DS_Store"):
        _put(cfg, name, 900)
    _put(cfg, "00_control/accounts.json", 900, '{"accounts": []}')
    _put(cfg, "00_control/just_being_written.tmp", 0)
    clean_up(cfg, remove=True)
    named = ["00_control/ledger.json.bak", "05_scheduled/"]
    assert unknown(cfg) == named and (cfg.base / "05_scheduled/old/post_1.json").exists()
    assert _said(cfg) == [("-", "unknown")]
    (row,) = (r for r in build_health_report(cfg).checks if r["label"].startswith("every file in the data folder"))
    assert row["severity"] == "warn" and ", ".join(named) in row["hint"]


def test_the_newest_three_snapshots_stay(cfg):
    """With the files beside them, however old they are. The name says when one was taken: a look inside renews its time."""
    taken = ("20250101", "20250201", "20250301", "20250401", "20250501")
    names = [
        f"00_control/ledger.snapshot.{day}T000000Z.ab.{part}" for day in taken for part in ("sqlite", "accounts.json")
    ]
    for name in names:
        _put(cfg, name, 0)
    clean_up(cfg, remove=True)
    assert _left(cfg, *names) == names[4:]


def test_a_snapshot_stays_a_month(cfg):
    names = [f"00_control/ledger.snapshot.202512{day}T000000Z.ab.sqlite" for day in (10, 11, 12, 13, 14)]
    for name in names:
        _put(cfg, name, 20)
    clean_up(cfg, remove=True)
    assert _left(cfg, *names) == names


@pytest.mark.parametrize(
    ("name", "days"),
    [
        ("04_agent_io/transcripts/vocals/htdemucs/src_1/no_vocals.mp3", 1),
        ("00_control/scrape_chrome/a/Default/Cookies", 1),
        ("07_reports/run.log.2025-10-01", 90),
        ("07_reports/daemon.out", 90),
    ],
)
def test_a_file_goes_when_its_time_is_over(cfg, name, days):
    f = _put(cfg, name, days - 0.1)
    clean_up(cfg, remove=True)
    assert f.exists()
    cfg.host.sleep(86400)
    clean_up(cfg, remove=True)
    stage = name.split("/")[0]
    assert not f.exists() and list((cfg.base / stage).glob("*/")) == [], "the folders it leaves empty go too"
    assert (cfg.base / stage).exists()


def test_a_question_goes_a_month_after_its_answer(cfg):
    def ask(key, days, *parts):
        names = [f"04_agent_io/requests/{key}.{part}.json" for part in parts]
        for name in names:
            _put(cfg, name, days)
        return names

    answered = ask("moment_hooks__src_1.ab12", 31, "request", "response", "attempts")
    lately = ask("captions__clip_1", 29, "request", "response")
    unanswered = ask("captions__clip_2", 400, "request", "attempts")
    clean_up(cfg, remove=True)
    assert _left(cfg, *answered, *lately, *unanswered) == [*lately, *unanswered]


def test_a_smaller_copy_stays_until_its_post_is_live(cfg):
    post_waits(cfg, "p1")
    with Ledger.transaction(cfg) as led:
        clip = led.clips[led.posts["p1"].parent_id]
        led.set_post_state("p1", PostState.queued)
    needed, other = (
        _put(cfg, f"04_agent_io/{stem}.crf28.mp4", 900) for stem in (clip.path.split("/")[-1][:-4], "gone")
    )
    clean_up(cfg, remove=True)
    assert needed.exists() and not other.exists()
    with Ledger.transaction(cfg) as led:
        led.posts["p1"].public_url = "https://www.tiktok.com/@a/video/1"
        led.set_post_state("p1", PostState.published)
    cfg.host.sleep(86400)
    clean_up(cfg, remove=True)
    assert not needed.exists()


def test_a_lock_goes_when_nobody_holds_it(cfg):
    held, free = (_put(cfg, f"04_agent_io/.locks/render/{clip}.lock", 0) for clip in ("clip_1", "clip_2"))
    with held.open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        clean_up(cfg, remove=True)
        assert held.exists() and not free.exists()


def test_a_long_log_is_put_aside_and_read_on(cfg):
    """What the pump says of itself is found in the log before, until its next turn begins."""
    cfg.reports.mkdir(parents=True)
    with cfg.log_path.open("wb") as f:
        f.truncate(LOG_BYTES)
        f.seek(0, os.SEEK_END)
        f.write(b'\n{"ts":"2026-01-05T11:00:00+00:00","stage":"run","outcome":"tick","code":"abc"}\n')
    clean_up(cfg)
    assert (cfg.reports / "run.log.2026-01-05").stat().st_size > LOG_BYTES
    assert [(r["stage"], r["outcome"]) for r in daemon.log_records(cfg)] == [("clean", "rotated"), ("run", "tick")]


def test_it_comes_once_a_day_and_until_it_is_switched_on_only_tells(cfg):
    f = _put(cfg, "00_control/scrape_chrome/Cookies", 5)
    clean_up(cfg)
    clean_up(cfg)
    assert _said(cfg) == [("browser", "would_remove")]
    cfg.host.sleep(86400)
    clean_up(cfg)
    assert _said(cfg) == [("browser", "would_remove")] * 2 and f.exists()
