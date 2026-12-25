"""`fanops studio`: the web pages of FanOps on this Mac."""

from __future__ import annotations

import argparse
import sys

from fanops.config import Config
from fanops.daemon_studio import _studio_bind_host_refused, _studio_get_fingerprint, install_studio, stop_studio
from fanops.health import system_health


def add(sub) -> None:
    p = sub.add_parser("studio", help="local content-cockpit web UI (Review/Schedule/Lift)")
    p.add_argument("--host", default="127.0.0.1")  # localhost only: nobody signs in
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    p.add_argument(
        "--dev-reload",
        action="store_true",
        help="UNSAFE DEV ONLY: run Studio in the foreground with automatic source reload",
    )
    service = p.add_mutually_exclusive_group()
    service.add_argument("--install", action="store_true", help="install + load as launchd KeepAlive resident (macOS)")
    service.add_argument(
        "--uninstall", action="store_true", help="unload the launchd Studio agent and remove its plist"
    )
    p.set_defaults(func=cmd_studio)


def cmd_studio(cfg: Config, args: argparse.Namespace) -> int:
    if refused := _studio_bind_host_refused(args.host):
        print(refused, file=sys.stderr)
        return 2
    if args.install:
        res = install_studio(cfg, host=args.host, port=args.port, wait=True)
        print(f"Studio service installed -> {res['studio_plist']}")
        print(f"Always-on at http://{args.host}:{args.port} (launchd KeepAlive; runs at login)")
        return 0 if res.get("studio_loaded") else 1
    if args.uninstall:
        res = stop_studio(cfg, remove=True)
        print(f"Studio service stopped -> {res['plist']}" + (" (plist removed)" if res.get("removed") else ""))
        return 0 if res.get("stopped") else 1
    if not args.managed and not args.dev_reload:
        print(
            "REFUSED: unmanaged foreground Studio can serve stale code indefinitely. "
            "Use `fanops studio --install` for the managed service, or "
            "`fanops studio --dev-reload` for explicit foreground development.",
            file=sys.stderr,
        )
        return 2
    # Under --dev-reload Flask says itself that a port is taken, and its serving child would meet its own parent here.
    if args.managed and cfg.host.platform == "darwin":
        if cfg.host.listens(args.host or "127.0.0.1", args.port):
            # Asked of the port and not of launchd: this process is the loaded service itself, and would find itself
            # "already running" at every start.
            print(f"Studio already serving at http://{args.host}:{args.port}")
            print("  open that URL, or stop that instance first to run a new one here")
            return 0
        if cfg.host.listens("::1", args.port) and _studio_get_fingerprint(cfg, "::1", args.port) is None:
            print(f"REFUSED: something else is answering http://[::1]:{args.port} (not FanOps).")
            print(f"  Browsers that open http://localhost:{args.port} hit that process, not Studio.")
            print(f"  Use http://127.0.0.1:{args.port}/ or free ::1:{args.port}.")
            return 2
    from fanops.studio.app import create_app  # needs Flask, which only an install with the [studio] extra has

    app = create_app(cfg)
    print(f"FanOps Studio on http://{args.host}:{args.port}  (Ctrl-C to stop)")
    for d in system_health(cfg):
        print(f"  [{'ok  ' if d.ok else 'DOWN'}] {d.name}: {d.detail}")
    # No debugger, whatever FLASK_DEBUG says: it would run code for anyone who can open the page. A thread per request, so
    # that a page opens while a clip is still being streamed to another.
    app.run(
        host=args.host,
        port=args.port,
        debug=False,
        threaded=True,
        use_reloader=args.dev_reload,
    )
    return 0
