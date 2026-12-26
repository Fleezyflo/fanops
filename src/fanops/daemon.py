"""The pump: `fanops run --loop` as a launchd job, which outlives the terminal and starts again after a crash. And the
keeper's work, which brings the pump and the Studio onto merged code (`ensure`).

launchd starts a job in `/` with a bare PATH and reads no shell profile. So the job's description names the data
folder (WorkingDirectory) and the full PATH, as found when it is installed (`launchd.job_path`).

There is launchd on a Mac only. Elsewhere `install` and `stop` raise. Installing the pump publishes nothing: that
takes Go live."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import plistlib
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple, TypedDict

import fanops
from fanops.config import Config
from fanops.controlio import write_text_atomic
from fanops.daemon_siblings import (
    KEEPER_LABEL,
    KEEPER_POLL_INTERVAL_S,
    KeeperInstalled,
    ensure_keeper_loaded,
    install_keeper,
    keeper_plist_path,
)
from fanops.daemon_studio import (
    STUDIO_LABEL,
    renew_studio_plist,
    studio_agent_status,
    studio_fingerprint_changed,
    studio_plist_path,
)
from fanops.launchd import (
    LAUNCHCTL_ERRORS,
    MIN_INTERVAL_S,
    PLIST_ERRORS,
    PUMP_LABEL,
    fanops_bin,
    grep_int,
    installed_interval,
    is_loaded,
    job_path,
    launchctl,
    load_plist,
    plist_path,
    renew_plist,
    require_darwin,
    tick_s,
)
from fanops.log import get_logger
from fanops.pipeline_run import run_held
from fanops.retention import LOG_BYTES
from fanops.shapes import Object, is_list, is_object
from fanops.timeutil import parse_iso

_log = logging.getLogger(__name__)

# `kickstart -k` ends the process and waits for the new one, which launchd may hold back for MIN_INTERVAL_S.
_KICKSTART_TIMEOUT = float(MIN_INTERVAL_S + 30)


def installed_root(cfg: Config) -> Path | None:
    """The data folder that the installed pump works in. None when no pump is installed, or its description cannot be
    read."""
    p = plist_path(cfg)
    if not p.exists():
        return None
    try:
        wd = plistlib.loads(p.read_bytes()).get("WorkingDirectory")
    except PLIST_ERRORS as exc:
        _log.warning("installed_root: could not read %s (%s); skipping divergence check", p, exc)
        return None
    return Path(wd).resolve() if wd else None


def root_divergence(cfg: Config) -> Path | None:
    """The installed daemon's root when it is another one than cfg's, else None. `install` asks before it overwrites the
    description, and `cli.main` when it took the current folder because FANOPS_ROOT was not set: this process would then work
    on another ledger than the daemon."""
    pinned = installed_root(cfg)
    if pinned is None or pinned == cfg.root.resolve():
        return None
    return pinned


def installed_program(cfg: Config) -> str | None:
    """The program that the installed pump runs. None as in `installed_root`."""
    p = plist_path(cfg)
    if not p.exists():
        return None
    try:
        args = plistlib.loads(p.read_bytes()).get("ProgramArguments")
    except PLIST_ERRORS as exc:
        _log.warning("installed_program: could not read %s (%s)", p, exc)
        return None
    return str(args[0]) if is_list(args) and args else None


def render_plist(cfg: Config, *, interval: int) -> str:
    """launchd's description of the pump. It starts at login and again after a crash, but not after a clean end, and
    never twice at a time.

    launchd does not notice a process that hangs. `health.pump_state` does, by its last sign of life."""
    fb, path = fanops_bin(), job_path(cfg)
    pl = {
        "Label": PUMP_LABEL,
        "ProgramArguments": [fb, "run", "--loop", "--interval", str(interval)],
        "KeepAlive": {"SuccessfulExit": False},
        "RunAtLoad": True,
        "WorkingDirectory": str(cfg.root),
        "StandardOutPath": "/dev/null",  # run.log says it all; what Python prints when it dies goes to daemon.err
        "StandardErrorPath": str(cfg.reports / "daemon.err"),
        "ThrottleInterval": MIN_INTERVAL_S,
        "LSMultipleInstancesProhibited": True,
        "EnvironmentVariables": {"PATH": path, "HOME": str(cfg.home), "FANOPS_DAEMON_INTERVAL": str(interval)},
    }
    return plistlib.dumps(pl).decode()


class PumpJob(NamedTuple):
    """The pump as launchd and `ps` know it."""

    loaded: bool
    pid: int | None = None
    age_s: int | None = None  # of its process; None when `ps` does not say, and then the pump is left alone
    last_exit: int | None = None  # how the process before this one ended


def pump_job(cfg: Config) -> PumpJob:
    r = launchctl(cfg, "list", PUMP_LABEL)
    if r.returncode != 0:
        return PumpJob(loaded=False)
    pid, last_exit = grep_int(r.stdout, "PID"), grep_int(r.stdout, "LastExitStatus")
    if pid is None or pid <= 0:
        return PumpJob(True, last_exit=last_exit)
    try:
        ps = cfg.host.run(["ps", "-o", "etime=", "-p", str(pid)], timeout=10)
        age = _parse_etime(ps.stdout) if ps.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        age = None
    return PumpJob(True, pid, age, last_exit)


def _parse_etime(s: str) -> int | None:
    """The elapsed time that `ps -o etime=` prints (`MM:SS`, `HH:MM:SS`, `DD-HH:MM:SS`), in seconds. None for anything
    else."""
    s = (s or "").strip()
    if not s:
        return None
    days = 0
    if "-" in s:
        d, _, s = s.partition("-")
        try:
            days = int(d)
        except ValueError:
            return None
    parts = s.split(":")
    if not (2 <= len(parts) <= 3):
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    h, m, sec = [0, *nums] if len(nums) == 2 else nums
    return days * 86400 + h * 3600 + m * 60 + sec


def leave_pump_alone(cfg: Config, job: PumpJob) -> str | None:
    """Why neither its code nor its process may change now, or None. A pump that has just started has not said yet which code
    it runs, and one of unknown age may have. A pass holds the run lease: ended in it, speech recognition starts from
    zero."""
    if job.pid is not None and (job.age_s is None or job.age_s < _adopt_settle_s(cfg)):
        return "the pump has just started" if job.age_s is not None else "the pump's age is unknown"
    return "the pump is in a pass" if run_held(cfg) else None


def _adopt_settle_s(cfg: Config) -> int:
    """For how long a pump that has just started is left alone: one turn of the pump and one of the keeper.

    A pump says at the top of each turn which code it runs (`pump_lines`), and older code does not say so at all.
    Restarted before that, it would be restarted at every turn of the keeper and never finish a pass, so this has to
    be longer than KEEPER_POLL_INTERVAL_S. `_fast_forward_checkout` waits for it too: the files do not change under a
    pump that would not be restarted."""
    return tick_s(cfg) + KEEPER_POLL_INTERVAL_S


class Installed(KeeperInstalled):
    plist: str
    interval: int
    loaded: bool


class Ensured(TypedDict):
    label: str
    loaded: bool
    action: str  # what this call put right, or "none"
    deps: str  # "deps synced" when it changed the installed packages


class Stopped(TypedDict):
    label: str
    plist: str
    stopped: bool
    keeper_stopped: bool
    removed: bool


def install(cfg: Config, *, interval: int) -> Installed:
    """Write the pump's description and have launchd load it. A copy that is loaded already is unloaded first."""
    require_darwin(cfg)
    cfg.reports.mkdir(parents=True, exist_ok=True)
    cfg.control.mkdir(parents=True, exist_ok=True)
    pp = plist_path(cfg)
    pp.parent.mkdir(parents=True, exist_ok=True)
    if (other := root_divergence(cfg)) is not None:
        raise ValueError(
            f"existing daemon plist WorkingDirectory {str(other)!r} != {str(cfg.root)!r} — "
            f"refusing cross-checkout overwrite (stop --remove first)"
        )
    write_text_atomic(pp, render_plist(cfg, interval=interval))
    loaded = load_plist(cfg, pp, PUMP_LABEL)
    keeper = install_keeper(cfg)
    return {"plist": str(pp), "interval": interval, "loaded": loaded, **keeper}


# launchd opens these once and never cuts them. The process appends to the file, so it can be emptied without a restart.
# daemon.err belongs to the pump, studio.err to the Studio.
_LAUNCHD_LOGS = (("daemon.err", "pump"), ("studio.err", "studio"))
_STUDIO_PID_UNSET = object()


def _copytruncate(path: Path, size: int) -> bool:
    """Copy `path` to `path.1`, then empty it. A copy that fails leaves the file alone. Whoever finds another process at
    it returns at once: a second copy would overwrite the first with an empty file."""
    inode = path.stat().st_ino
    tmp = path.with_name(path.name + ".1.tmp")
    dest = path.with_name(path.name + ".1")
    with open(path, "rb") as held:  # closing it releases the lock
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            shutil.copyfile(path, tmp)
            if tmp.stat().st_size < size or path.stat().st_ino != inode:
                return False
            os.replace(tmp, dest)
            if path.stat().st_ino != inode:
                return False
            os.truncate(path, 0)
            return True
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as exc:
                _log.warning("rotate temp unlink %s failed: %s", tmp, exc)


def rotate_launchd_logs(
    cfg: Config,
    *,
    pid: int | None = None,
    studio_pid: int | object | None = _STUDIO_PID_UNSET,
    minimum_bytes: int | None = None,
) -> list[str]:
    """Cut daemon.err and studio.err when they are too long. Only when the process that writes to the file is known to
    append (`Host.appends`): emptied otherwise, it would go on at its old position. Returns the names of the files
    that were cut."""
    cap = LOG_BYTES if minimum_bytes is None else minimum_bytes
    pump_pid = pid
    if studio_pid is _STUDIO_PID_UNSET:
        studio_known = False
        studio_live: int | None = None
    else:
        studio_known = True
        studio_live = studio_pid if isinstance(studio_pid, int) and studio_pid > 0 else None
    rotated: list[str] = []
    for name, owner in _LAUNCHD_LOGS:
        path = cfg.reports / name
        if path.is_symlink() or not path.is_file():
            continue
        size = path.stat().st_size
        if size < cap:
            continue
        if owner == "pump":
            if pump_pid is None:
                pump_pid = pump_job(cfg).pid
            use_pid = pump_pid
        else:
            if not studio_known:
                studio_live = studio_agent_status(cfg)["pid"]
                studio_known = True
            use_pid = studio_live
        if use_pid is None or not cfg.host.appends(use_pid, 2, path):
            _log.warning(
                "rotate_launchd_logs: %s is %s bytes but O_APPEND on fd 2 is not proven (pid=%s) — leaving it",
                name,
                size,
                use_pid,
            )
            continue
        if _copytruncate(path, size):
            _log.warning("rotate_launchd_logs: %s reached %s bytes — copied to %s.1 and truncated", name, size, name)
            rotated.append(name)
    return rotated


def _renew_pump(cfg: Config, deployed: str | None) -> tuple[str, str, bool]:
    """Bring a loaded pump onto the code on disk: the packages, the ledger, launchd's description of it, and a restart when
    the process runs older code. Returns what was done, `deps synced` when the packages changed, and whether the pump
    still runs older code.

    A pump that has just started, or that works on a pass, is left alone. A restarted one says at its first tick which
    code it runs, and is young until then, so one deploy restarts it once."""
    job = pump_job(cfg)
    running = pump_lines(cfg, job).code  # what that process itself said, never the one before it
    stale = stale_code_reason(running, deployed)
    if wait := leave_pump_alone(cfg, job):
        if stale:
            get_logger(cfg)("deploy", "-", "restart_deferred", why=wait, stale=stale)
        return "none", "", bool(stale)
    # On every quiet pass, not only when the code is older: the process that fast-forwards still runs the previous
    # commit's sync rule, so the pass after it applies the deployed one. The ledger likewise: a pump that launchd started
    # on new code is not stale, and its ledger may still be the old one.
    sync_ok, deps = _sync_locked_deps(cfg)
    if not sync_ok:
        _log.warning(
            "ensure.kickstart_stale_code: %s — skipping kickstart onto half-synced venv (running=%s deployed=%s)",
            deps or "deps sync failed",
            running,
            deployed,
        )
        return "none", "", bool(stale)
    _migrate_ledger(cfg)
    interval = installed_interval(cfg)
    if interval is not None and renew_plist(cfg, plist_path(cfg), PUMP_LABEL, render_plist(cfg, interval=interval)):
        return "rewrite_plist", deps, False  # which has started it anew
    if not (stale or deps):
        return "none", deps, False
    launchctl(cfg, "kickstart", "-k", f"gui/{os.getuid()}/{PUMP_LABEL}", timeout=_KICKSTART_TIMEOUT)
    return "kickstart_stale_code" if stale else "kickstart_deps", deps, False


def _renew_studio(cfg: Config, deployed: str | None, deps: str) -> str:
    if renew_studio_plist(cfg):
        return "rewrite_plist"
    if deps or studio_fingerprint_changed(cfg, deployed):
        _kickstart_studio_if_present(cfg)
        return "kickstart_studio"
    return "none"


def ensure(cfg: Config) -> Ensured:
    """What the keeper does every two minutes: cut a log that has grown too long, load the pump when launchd does not have
    it, fast-forward the checkout, and bring the pump and then the Studio onto the code that is on disk.

    The keeper does this from outside, since a process cannot replace itself safely. A pump that launchd has just loaded
    runs that code already. The Studio follows the pump: on newer code than the pump it would meet a ledger that is not
    migrated yet. A log that cannot be cut stops nothing."""
    require_darwin(cfg)
    try:
        rotate_launchd_logs(cfg)
    except LAUNCHCTL_ERRORS as exc:
        _log.warning("ensure.rotate_launchd_logs: %s: %s", type(exc).__name__, str(exc)[:200], exc_info=True)
    action, deps, behind = "none", "", False
    was_loaded = loaded = is_loaded(cfg, PUMP_LABEL)
    if not was_loaded and (plist := plist_path(cfg)).exists():
        action, loaded = "bootstrap", load_plist(cfg, plist, PUMP_LABEL)
    if cfg.settings.FANOPS_AUTO_ADOPT:
        if was_loaded:
            _fast_forward_checkout(cfg)
        deployed = cfg.host.code_on_disk()
        if was_loaded:
            action, deps, behind = _renew_pump(cfg, deployed)
        if not behind:
            did = _renew_studio(cfg, deployed, deps)
            action = did if action == "none" else action
    if not is_loaded(cfg, KEEPER_LABEL):  # never in the keeper's own run, which a reload would end
        ensure_keeper_loaded(cfg)
    return {"label": PUMP_LABEL, "loaded": loaded, "action": action, "deps": deps}


def stop(cfg: Config, *, remove: bool = False) -> Stopped:
    """Unload the pump, and the keeper before it, which would load it again within two minutes. Then ask launchd whether
    the job is gone: `stopped` says that, not that a command was sent. `remove` deletes the descriptions too."""
    require_darwin(cfg)
    uid = os.getuid()
    kr = launchctl(cfg, "bootout", f"gui/{uid}/{KEEPER_LABEL}")
    if kr.returncode != 0:
        launchctl(cfg, "unload", "-w", str(keeper_plist_path(cfg)))
    keeper_stopped = launchctl(cfg, "list", KEEPER_LABEL).returncode != 0
    r = launchctl(cfg, "bootout", f"gui/{uid}/{PUMP_LABEL}")
    if r.returncode != 0:
        launchctl(cfg, "unload", "-w", str(plist_path(cfg)))  # for older versions of macOS
    stopped = launchctl(cfg, "list", PUMP_LABEL).returncode != 0
    if remove:
        plist_path(cfg).unlink(missing_ok=True)
        keeper_plist_path(cfg).unlink(missing_ok=True)
    return {
        "label": PUMP_LABEL,
        "plist": str(plist_path(cfg)),
        "stopped": stopped,
        "keeper_stopped": keeper_stopped,
        "removed": remove,
    }


_LOG_TAIL_BLOCK = 1 << 16  # bytes that are read at a time


def _log_lines_newest_first(p: Path, block: int = _LOG_TAIL_BLOCK) -> Iterator[str]:
    """The lines of run.log, the newest first, read in blocks from the end: whoever stops at the newest match touches
    only the tail. The lines are those of `str.splitlines()`. Raises OSError."""
    with p.open("rb") as fh:
        pos = fh.seek(0, os.SEEK_END)
        tail = b""
        while pos > 0:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            lines = (fh.read(step) + tail).split(b"\n")
            tail = lines[0]  # may begin in the block before this one
            for raw in reversed(lines[1:]):
                yield from reversed(raw.decode("utf-8").splitlines())
        yield from reversed(tail.decode("utf-8").splitlines())


def _record(line: str) -> Object | None:
    """What one line of run.log says. None for no record: a line of the log as it was before August 2026, or one that a full
    disk cut off."""
    try:
        rec: object = json.loads(line)
    except json.JSONDecodeError:
        return None
    return rec if is_object(rec) else None


def log_records(cfg: Config) -> Iterator[Object]:
    """The records of run.log, the newest first, then those of the logs put aside before it (`retention`). Each is read from
    its end, so whoever stops early touches only a tail."""
    for log in (cfg.log_path, *sorted(cfg.reports.glob("run.log.*"), reverse=True)):
        if log.is_file():
            yield from filter(None, map(_record, _log_lines_newest_first(log)))


class PumpLines(NamedTuple):
    """What the pump's own process wrote into run.log."""

    last: datetime | None = None  # its newest line
    tick: datetime | None = None  # when its newest turn began
    code: str | None = None  # the commit that this turn's first line names
    in_turn: bool = False  # that turn is not over


def pump_lines(cfg: Config, job: PumpJob) -> PumpLines:
    """Reads back to the first line of its newest turn (`commands.run._tick`), and no further than the birth of the process: before
    that its number was another's. A process that has not begun a turn has said nothing of its code yet."""
    if job.pid is None:
        return PumpLines()
    # `ps` counts whole seconds
    born = None if job.age_s is None else cfg.host.now() - timedelta(seconds=job.age_s + 1)
    last: datetime | None = None
    over = False
    for rec in log_records(cfg):
        at = parse_iso(rec["ts"])
        if born is not None and at < born:
            break
        if rec.get("pid") != str(job.pid):
            continue
        last = last or at
        if rec["stage"] == "run" and rec["outcome"] == "tick":
            return PumpLines(last, at, rec.get("code"), in_turn=not over)
        over = over or (rec["stage"] == "run" and rec["outcome"] == "done")
    return PumpLines(last)


def stale_code_reason(running: str | None, deployed: str | None) -> str | None:
    """Why the pump does not run the code on disk, or None when it does. It does not when one of the two is unknown."""
    if running is None or deployed is None:
        missing = " and ".join(n for n, v in (("pump SHA", running), ("disk SHA", deployed)) if v is None)
        return f"missing {missing} — a loaded pump is not on current code"
    if running != deployed:
        return f"pump reports code {running[:12]} but disk is {deployed[:12]}"
    return None


def _tail(text: str, n: int = 6) -> str:
    """The last lines of what a program printed, as one line."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    return " | ".join(lines[-n:]) if lines else ""


# What production installs. `uv sync` is exact: it removes every package these extras do not need.
_DEPLOY_EXTRAS = ("deploy", "studio", "framing", "asr", "youtube", "keyring")


def _code_checkout_root() -> Path | None:
    """The checkout that the running `fanops` comes from, or None."""
    here = Path(fanops.__file__).resolve().parent
    for cand in (here, *here.parents):
        if (cand / "uv.lock").is_file():
            return cand
    return None


def uv_pin(root: Path | None = None) -> str:
    """The version of uv that pyproject's `deploy` extra pins."""
    text = ((root or _code_checkout_root() or Path()) / "pyproject.toml").read_text(encoding="utf-8")
    return tomllib.loads(text)["project"]["optional-dependencies"]["deploy"][0].removeprefix("uv==")


def _sync_locked_deps(cfg: Config) -> tuple[bool, str]:
    """Make this venv hold exactly what uv.lock gives `_DEPLOY_EXTRAS`. Returns whether it does, and `deps synced` when
    that changed anything, or what failed: then nothing may restart on it.

    The uv for it is the version that pyproject's `deploy` extra pins, installed by pip when the venv has another one
    or none."""
    root = _code_checkout_root()
    if root is None:
        return True, ""

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        env = {**cfg.env, "UV_PROJECT_ENVIRONMENT": sys.prefix}
        return cfg.host.run([sys.executable, "-m", *argv], cwd=root, timeout=600, env=env)

    pin = uv_pin(root)
    sync = ("uv", "sync", "--frozen", *(f"--extra={x}" for x in _DEPLOY_EXTRAS))
    try:
        has = run("uv", "--version").stdout.split()[1:2]  # "uv 0.14.0 (…)", or nothing without uv
        r = None if has == [pin] else run("pip", "install", f"uv=={pin}")
        if r is None or r.returncode == 0:
            if run(*sync, "--check").returncode == 0:
                return True, ""
            r = run(*sync)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"deps sync failed ({type(e).__name__})"
    if r.returncode != 0:
        return False, f"deps sync failed: {_tail(r.stderr, 1) or f'exit {r.returncode}'}"
    return True, "deps synced"


def _migrate_ledger(cfg: Config) -> None:
    """Have the code on disk bring the ledger to its version, before anything restarts on it. That takes a process of its
    own: after a fast-forward this one still has the previous code in memory. Nothing to do is the usual case."""
    argv = [sys.executable, "-m", "fanops.ledger", "migrate"]
    try:
        # The folder is named: left to find it, the new process would look where it was started.
        done = cfg.host.run(argv, timeout=600, env={**cfg.env, "FANOPS_ROOT": str(cfg.root)})
        failed = _tail(done.stderr, 1) or f"exit {done.returncode}" if done.returncode else ""
    except (OSError, subprocess.TimeoutExpired) as e:
        failed = type(e).__name__
    if failed:
        raise DeployRefused(f"the ledger was not migrated, and nothing was restarted: {failed}")


def _git_code(cfg: Config, root: Path, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str] | None:
    """One call of git in the code checkout. None when git is missing or takes too long."""
    try:
        return cfg.host.run(["git", "-C", str(root), *args], timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


class DeployRefused(RuntimeError):
    """The keeper's deploy did not land, and nobody but the operator can help: the fast-forward names what is in its way, the
    migration what stopped it. `fanops daemon ensure` logs it as `deploy/refused`, and the doctor's row fails."""


# No git hook runs at this merge: one that writes a tracked file would stop every later one.
_DEPLOY_FF_NO_HOOKS = ("-c", "core.hooksPath=/dev/null")


def _files_merge_would_overwrite(stderr: str) -> list[str]:
    """The files that git names when it refuses a merge that would overwrite them."""
    files: list[str] = []
    capture = False
    for line in (stderr or "").splitlines():
        if "would be overwritten by merge:" in line:
            capture = True
            continue
        if capture and line.startswith("\t"):
            name = line.strip()
            if name:
                files.append(name)
            continue
        capture = False
    return files


def _fast_forward_checkout(cfg: Config) -> None:
    """Bring the code checkout to origin/main, so that `ensure` has new code to restart the pump on.

    Only by a fast-forward, and only when nothing says to leave the pump alone (`leave_pump_alone`): it is restarted
    right after, so no process works for long next to files of another version. A checkout with a commit of its own
    stays as it is. A merge that git refuses, because it would overwrite a changed or an untracked file, raises
    DeployRefused.

    git does overwrite a file that is ignored when a commit brings one of the same name. So nothing under the data
    folder may ever be tracked on main."""
    root, log = _code_checkout_root(), get_logger(cfg)
    if root is None:
        return
    fetched = _git_code(cfg, root, "fetch", "origin")
    if fetched is None or fetched.returncode != 0:
        why = _tail(fetched.stderr, 2) if fetched else "git is missing or does not answer"
        log("deploy", "-", "fetch_failed", level="warning", err=why)
        return
    revs = _git_code(cfg, root, "rev-parse", "HEAD", "origin/main", timeout=15)
    shas = revs.stdout.split() if revs is not None and revs.returncode == 0 else []
    if len(shas) != 2:
        log("deploy", "-", "unresolved", level="warning", err="git does not say what HEAD and origin/main are")
        return
    if shas[0] == shas[1]:
        return
    was, now = shas[0][:12], shas[1][:12]
    ours = _git_code(cfg, root, "merge-base", "--is-ancestor", "HEAD", "origin/main", timeout=15)
    if ours is not None and ours.returncode == 1:  # the pump may well run that commit, so the keeper goes on
        why = f"{was} -> {now}: the checkout has a commit that origin/main does not have"
        log("deploy", "-", "refused", level="error", err=why)
        return
    if wait := leave_pump_alone(cfg, pump_job(cfg)):
        log("deploy", "-", "deferred", was=was, now=now, why=wait)
        return
    merged = _git_code(cfg, root, *_DEPLOY_FF_NO_HOOKS, "merge", "--ff-only", "origin/main", timeout=120)
    if merged is None or merged.returncode != 0:
        err = merged.stderr if merged is not None else ""
        files = _files_merge_would_overwrite(err)
        raise DeployRefused(f"{was} -> {now}: {', '.join(files) or _tail(err, 4) or 'git is missing or timed out'}")
    log("deploy", "-", "done", was=was, now=now)


class Merged(NamedTuple):
    """origin/main as this checkout last fetched it."""

    commit: str
    at: datetime


def merged_code(cfg: Config) -> Merged | None:
    """The commit that production should run, and when it was merged. None when git does not say."""
    root = _code_checkout_root()
    said = _git_code(cfg, root, "log", "-1", "--format=%H %cI", "origin/main", timeout=15) if root else None
    if said is None or said.returncode != 0:
        return None
    commit, at = said.stdout.split()
    return Merged(commit, parse_iso(at))


def _kickstart_studio_if_present(cfg: Config) -> None:
    """Restart the Studio on the code on disk, if its launchd job is installed. `kickstart -k` ends the old process and
    launchd starts a new one. Nobody waits for it here: the keeper looks again two minutes later."""
    if studio_plist_path(cfg).exists():
        launchctl(cfg, "kickstart", "-k", f"gui/{os.getuid()}/{STUDIO_LABEL}", timeout=_KICKSTART_TIMEOUT)
