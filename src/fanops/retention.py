"""Which files lie in the data folder, how long each kind stays, and the daily step that clears away what is over.

`RULES` names everything FanOps writes. A file that no rule names is somebody else's: it is never deleted, and `fanops doctor`
lists it."""

from __future__ import annotations

import fcntl
from collections import defaultdict
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple

from fanops.config import Config
from fanops.controlio import write_text_atomic
from fanops.ledger import Ledger
from fanops.log import get_logger, state
from fanops.models import PostState
from fanops.timeutil import parse_iso

LOG_BYTES = 20 * 1024 * 1024  # a log this long is put aside, and its next line begins a new one
_UNSENT = (PostState.queued, PostState.submitting, PostState.submitted, PostState.needs_reconcile)


def _stays(_cfg: Config, _files: list[Path]) -> list[Path]:
    return []


def _older_than(days: int) -> Callable[[Config, list[Path]], list[Path]]:
    def over(cfg: Config, files: list[Path]) -> list[Path]:
        since = cfg.host.now().timestamp() - days * 86400
        return [f for f in files if f.lstat().st_mtime < since]

    return over


def _no_post_waits(cfg: Config, files: list[Path]) -> list[Path]:
    """The smaller copies of clips with no post on its way out. A post that is sent later has a new one made."""
    led = Ledger.load(cfg)
    clips = (led.clips.get(p.parent_id) for p in led.posts.values() if p.state in _UNSENT)
    needed = {Path(clip.path).stem for clip in clips if clip is not None}
    return [f for f in files if f.name.split(".")[0] not in needed]


def _answered(cfg: Config, files: list[Path]) -> list[Path]:
    """A question with its answer and its count of failed tries, a month after the last of the three was written."""
    old = set(_older_than(30)(cfg, files))
    questions: dict[str, list[Path]] = defaultdict(list)
    for f in files:
        questions[f.name.rsplit(".", 2)[0]].append(f)
    return [
        f
        for parts in questions.values()
        if old.issuperset(parts) and any(p.name.endswith(".response.json") for p in parts)
        for f in parts
    ]


def _old_snapshots(cfg: Config, files: list[Path]) -> list[Path]:
    """The third part of a snapshot's name says when it was taken (`ledger._snapshot_dest`), and its side files share it."""
    since = f"{cfg.host.now() - timedelta(days=30):%Y%m%dT%H%M%SZ}"
    over = {taken for taken in sorted({f.name.split(".")[2] for f in files})[:-3] if taken < since}
    return [f for f in files if f.name.split(".")[2] in over]


def _is_free(lock: Path) -> bool:
    with lock.open() as held:  # closing it lets go
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def _unheld(_cfg: Config, files: list[Path]) -> list[Path]:
    return [f for f in files if _is_free(f)]


class Rule(NamedTuple):
    """One kind of file: its patterns under the data folder, and which of the files found there are over."""

    name: str
    where: tuple[str, ...]
    over: Callable[[Config, list[Path]], list[Path]] = _stays


RULES = (
    # Post again sends a clip's file, and one whose video is gone cannot be made a second time.
    Rule("clips", ("03_clips/**/*",)),
    Rule("videos", ("01_inbox/**/*", "02_sources/*")),
    Rule(
        "control",
        tuple(
            f"00_control/{name}"
            for name in (
                *("ledger.sqlite", "ledger.sqlite-*", "accounts.json", "personas.json", "context.md", "tuning.json"),
                *("hashtags.json", "tag_catalogue.json", "clip_tag_relevance.json", "tag_activity.json"),
                *("account_stats.json", "deps_health.json", "llm_breaker.json", "paused"),
                *(
                    ".hashtag_scrape_cooldown.json",
                    ".recaption_progress.json",
                    ".cleaned",
                    "studio_audit.log",
                    "*.lock",
                ),
            )
        ),
    ),
    # What each step found out about a video: the next run takes it instead of an hour's work.
    Rule(
        "work",
        tuple(
            f"04_agent_io/{part}" for part in ("transcripts/*", "signals/*", "framing/*.detect.json", "keyframes/**/*")
        ),
    ),
    Rule("published", ("06_published/*/*.json",)),
    Rule("copies", ("04_agent_io/*.crf*.mp4",), _no_post_waits),
    Rule("questions", ("04_agent_io/requests/*.json",), _answered),
    Rule("snapshots", ("00_control/ledger.snapshot.*",), _old_snapshots),
    # A day, so that nothing goes that is just being written.
    Rule("music", ("04_agent_io/transcripts/vocals/**/*",), _older_than(1)),
    Rule("browser", ("00_control/scrape_chrome/**/*",), _older_than(1)),
    Rule("locks", ("04_agent_io/.locks/*/*",), _unheld),
    Rule("logs", ("07_reports/*.log*", "07_reports/*.err*", "07_reports/*.out"), _older_than(90)),
)


def _files(cfg: Config, rule: Rule) -> list[Path]:
    return [f for pattern in rule.where for f in cfg.base.glob(pattern) if f.is_symlink() or not f.is_dir()]


def unknown(cfg: Config) -> list[str]:
    """What no rule names and has lain there for a day. A folder that holds nothing else is named as a whole."""
    known = {f for rule in RULES for f in _files(cfg, rule)}
    homes = {folder for f in known for folder in f.parents} | {cfg.base}
    found = set()
    for f in _older_than(1)(cfg, [f for f in cfg.base.rglob("*") if f not in known]):
        if f.is_dir() or f.name == ".DS_Store":
            continue
        top = f
        while top.parent not in homes:
            top = top.parent
        found.add(f"{top.relative_to(cfg.base)}{'' if top == f else '/'}")
    return sorted(found)


def _remove(cfg: Config, files: list[Path]) -> None:
    """The files, and every folder that is empty without them. The folder of a stage stays."""
    for f in files:
        f.unlink(missing_ok=True)
    folders = {folder for f in files for folder in f.parents if cfg.base in folder.parent.parents}
    for folder in sorted(folders, key=lambda folder: len(folder.parts), reverse=True):
        if not any(folder.iterdir()):
            folder.rmdir()


def _put_aside(cfg: Config) -> None:
    """A long log gets the day into its name. These two are opened anew for every line, or every start; those that launchd
    holds open are cut by the keeper (`daemon.rotate_launchd_logs`)."""
    for log in (cfg.log_path, cfg.reports / "daemon-keeper.err"):
        if log.is_file() and (size := log.stat().st_size) > LOG_BYTES:
            log.rename(log.with_name(f"{log.name}.{cfg.host.now():%Y-%m-%d}"))
            get_logger(cfg)("clean", log.name, "rotated", bytes=size)


def clean_up(cfg: Config, *, remove: bool = False) -> None:
    """Once a day: what is over goes, a long log is put aside, and what no rule names is told. As long as the operator has
    not read the first list, nothing is removed and the log says what would be."""
    now, last = cfg.host.now(), cfg.control / ".cleaned"
    if last.exists() and now - parse_iso(last.read_text()) < timedelta(days=1):
        return
    log = get_logger(cfg)
    for rule in RULES:
        if over := rule.over(cfg, _files(cfg, rule)):
            size = sum(f.lstat().st_size for f in over)
            if remove:
                _remove(cfg, over)
                log("clean", rule.name, "removed", files=len(over), bytes=size)
            else:
                log("clean", rule.name, "would_remove", files=len(over), bytes=size)
    _put_aside(cfg)
    if names := unknown(cfg):
        state(cfg, "clean", "-", "unknown", names=", ".join(names))
    write_text_atomic(last, now.isoformat())
