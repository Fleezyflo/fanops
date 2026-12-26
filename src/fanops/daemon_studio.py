"""Studio launchd KeepAlive resident — plist render/install/stop and port/fingerprint probes.

Extracted from daemon.py (SA-C8-6)."""

from __future__ import annotations

import logging
import os
import plistlib
import secrets
from pathlib import Path
from typing import TypedDict

import requests

from fanops import launchd
from fanops.config import Config
from fanops.controlio import write_text_atomic
from fanops.launchd import plist_path
from fanops.shapes import Object, as_object, is_object

_log = logging.getLogger(__name__)

STUDIO_LABEL = "com.fanops.studio"
STUDIO_DEFAULT_HOST = "127.0.0.1"
STUDIO_DEFAULT_PORT = 8787
_STUDIO_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def studio_bind_host_refused(host: str) -> str | None:
    h = (host or "").strip().lower()
    return None if h in _STUDIO_BIND_HOSTS else f"REFUSED: Studio must bind loopback-only (got {host!r})"


_STUDIO_PORT_TRIES = 60  # confirm the CYCLED Studio answers again (~2 min at 2s)
_STUDIO_PORT_STEP = 2.0


def studio_plist_path(cfg: Config) -> Path:
    return plist_path(cfg, STUDIO_LABEL)


def render_studio_plist(
    cfg: Config, *, host: str = STUDIO_DEFAULT_HOST, port: int = STUDIO_DEFAULT_PORT, generation: str | None = None
) -> str:
    """KeepAlive resident for the localhost Studio cockpit — direct `fanops studio` exec (keeper-style, no bash wrapper)."""

    fb, path = launchd.fanops_bin(), launchd.job_path(cfg)
    env = {"PATH": path, "HOME": str(cfg.home)}
    if generation:
        env["FANOPS_STUDIO_GENERATION"] = generation
    pl = {
        "Label": STUDIO_LABEL,
        "ProgramArguments": [
            fb,
            "studio",
            "--managed",
            "--host",
            host,
            "--port",
            str(port),
        ],
        "KeepAlive": {"SuccessfulExit": False},
        "RunAtLoad": True,
        "WorkingDirectory": str(cfg.root),
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": str(cfg.reports / "studio.err"),
        "ThrottleInterval": launchd.MIN_INTERVAL_S,
        "LSMultipleInstancesProhibited": True,
        "EnvironmentVariables": env,
    }
    return plistlib.dumps(pl).decode()


def studio_agent_status(cfg: Config) -> launchd.JobStatus:
    return launchd.job_status(cfg, STUDIO_LABEL, "Studio")


class StudioInstalled(TypedDict):
    studio_loaded: bool
    studio_plist: str
    host: str
    port: int
    generation: str
    old_pid: int | None


class StudioStopped(TypedDict):
    label: str
    plist: str
    stopped: bool
    removed: bool


def install_studio(
    cfg: Config,
    *,
    host: str = STUDIO_DEFAULT_HOST,
    port: int = STUDIO_DEFAULT_PORT,
    generation: str | None = None,
    wait: bool = False,
) -> StudioInstalled:
    """Write the Studio KeepAlive plist and load via launchctl. Idempotent: bootout any prior copy first.
    MOL-728: mint a `generation` nonce into the plist so the resident can prove it is the process launchd
    just started, not a survivor.

    `wait` picks whether we then BLOCK to confirm it came up.
    Default False, because installing and verifying are different jobs: fused, every caller paid a ~2min
    port poll whether it wanted the answer or not, which is a 120s hang for anything that only needed the
    plist written. `fanops studio --install` passes wait=True; it is the one caller that reports a verdict
    to a human standing there."""

    launchd.require_darwin(cfg)
    if refused := studio_bind_host_refused(host):
        raise ValueError(refused)
    cfg.reports.mkdir(parents=True, exist_ok=True)

    # 1. Own the generation invariant (MOL-728)
    if generation is None:
        generation = secrets.token_hex(16)

    # 2. Render and write new plist
    pp = studio_plist_path(cfg)
    pp.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(pp, render_studio_plist(cfg, host=host, port=port, generation=generation))

    # 3. Capture old PID — AFTER the write, so a failed/interrupted write never reaches launchctl at all.
    # (studio_agent_status shells `launchctl list`; reading it is harmless, but install_studio is fail-CLOSED
    # and its contract is that a write failure touches launchctl zero times. Ordering, not severity.)
    old_pid = studio_agent_status(cfg)["pid"]

    # 4. Load (bootout + bootstrap)
    loaded = launchd.load_plist(cfg, pp, STUDIO_LABEL)

    # 5. Verify replacement and freshness — only when the caller asked to wait for it. Without `wait`,
    # `studio_loaded` means what it says: launchd accepted the job. `verdict` is None to say so, rather
    # than reporting an unproven True.
    if loaded and wait:
        loaded = _studio_port_answers_within(cfg, host, port, expect_gen=generation, old_pid=old_pid)

    return {
        "studio_loaded": loaded,
        "studio_plist": str(pp),
        "host": host,
        "port": port,
        "generation": generation,
        "old_pid": old_pid,
    }


def renew_studio_plist(cfg: Config) -> bool:
    """`launchd.renew_plist` for the installed Studio, which keeps its address and its generation."""

    path = studio_plist_path(cfg)
    if not path.exists():
        return False
    have = plistlib.loads(path.read_bytes())
    args, generation = have["ProgramArguments"], have["EnvironmentVariables"].get("FANOPS_STUDIO_GENERATION")
    host, port = args[args.index("--host") + 1], int(args[args.index("--port") + 1])
    wanted = render_studio_plist(cfg, host=host, port=port, generation=generation)
    return launchd.renew_plist(cfg, path, STUDIO_LABEL, wanted)


def stop_studio(cfg: Config, *, remove: bool = False) -> StudioStopped:
    """Unload the Studio agent; confirm via launchctl list. remove=True deletes the plist."""

    launchd.require_darwin(cfg)
    uid = os.getuid()
    r = launchd.launchctl(cfg, "bootout", f"gui/{uid}/{STUDIO_LABEL}")
    if r.returncode != 0:
        launchd.launchctl(cfg, "unload", "-w", str(studio_plist_path(cfg)))
    stopped = launchd.launchctl(cfg, "list", STUDIO_LABEL).returncode != 0
    if remove:
        studio_plist_path(cfg).unlink(missing_ok=True)
    return {"label": STUDIO_LABEL, "plist": str(studio_plist_path(cfg)), "stopped": stopped, "removed": remove}


def _studio_port_answers_within(
    cfg: Config,
    host: str,
    port: int,
    *,
    expect_gen: str,
    old_pid: int | None,
    tries: int = _STUDIO_PORT_TRIES,
    step: float = _STUDIO_PORT_STEP,
) -> bool:
    """Ask until the process that launchd just started answers: the one with the generation `expect_gen`, and not the
    old one. No answer yet is no verdict, since the new process is still starting. False after `tries` questions,
    `step` seconds apart."""
    for i in range(tries):
        fp = studio_get_fingerprint(cfg, host, port)
        if fp is not None and fp.get("generation") == expect_gen and (old_pid is None or fp.get("pid") != old_pid):
            return True
        if i + 1 < tries:
            cfg.host.sleep(step)
    return False


def studio_get_fingerprint(
    cfg: Config, host: str = STUDIO_DEFAULT_HOST, port: int = STUDIO_DEFAULT_PORT
) -> Object | None:
    """What the Studio on this port says about itself, or None while nothing or something else answers there."""
    try:
        at = f"[{host}]" if ":" in host else host or STUDIO_DEFAULT_HOST
        resp = cfg.host.http.get(f"http://{at}:{port}/_fingerprint", timeout=2)
        said = resp.json() if resp.status_code == 200 else None
    except (requests.RequestException, ValueError) as exc:
        # DEBUG, not warning: a Studio that is still starting refuses the connection, and that is no incident.
        _log.debug("no Studio at %s:%s: %s", host, port, type(exc).__name__)
        return None
    return said if is_object(said) else None


def studio_fingerprint_changed(
    cfg: Config, disk_sha: str | None, host: str = STUDIO_DEFAULT_HOST, port: int = STUDIO_DEFAULT_PORT
) -> bool:
    """True only when the installed Studio resident reports a sha other than `disk_sha`.

    A missing plist, an unread fingerprint, or a missing sha is not a change. The pump heartbeat
    is not an input: a dead pump cannot stamp one, and that miss must not restart Studio.
    """
    if not disk_sha or not studio_plist_path(cfg).exists():
        return False
    serving = as_object(studio_get_fingerprint(cfg, host, port)).get("sha")
    return bool(serving) and serving != disk_sha
