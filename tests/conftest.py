"""What the whole suite shares. A test reaches the outside world through its own `Config`: the settings, the programs, the
requests, the clock and the keychain it names there (`tests/fakes.py`), and nothing else. `Config(tmp_path)` alone has the
default settings and a Mac without a single program."""

import importlib.util
import json
import logging
import os
import sys
from collections.abc import Callable
from threading import Thread

import pytest

from fanops.cli import build_parser, run_command
from fanops.config import Config
from fanops.errors import LockBusyError
from fanops.ledger import Ledger
from fanops.ledger_sqlite import SqliteLedgerStore
from fanops.log import _RunLog
from fanops.models import Moment, MomentState
from fanops.post.run import publish_post
from tests.fakes import LocalZernio, Undeclared
from tests.tag_line_fakes import qualify


def ledger_lock_is_free(cfg) -> bool:
    """True iff the ledger store write lock can be acquired right now (i.e. NOT held). Used inside an
    injected network/subprocess closure to assert the lock is NOT held during slow work."""
    other = Config(cfg.root)
    other.lock_wait_s = 0
    try:
        with SqliteLedgerStore(other).lock():
            pass
        return True
    except LockBusyError:
        return False


def on_zernio(cfg, *channels: str, account_id: str = "") -> None:
    """Writes accounts.json: active accounts whose channels Zernio publishes, `on_zernio(cfg, "a/instagram", "tk/tiktok")`.
    `account_id` is every channel's integration id; without one a post goes out under the id it carries."""
    rows: dict[str, dict] = {}
    for channel in channels:
        handle, platform = channel.split("/")
        row = rows.setdefault(
            handle, {"handle": handle, "account_id": account_id, "platforms": [], "status": "active", "backends": {}}
        )
        row["platforms"].append(platform)
        row["backends"][platform] = "zernio"
        if account_id:
            row.setdefault("integrations", {})[platform] = account_id
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": list(rows.values())}))


def post_waits(cfg, pid, *, account="a", platform="instagram", source="src_1", start=0.0, clip=None, **post):
    """A post that waits in Review, with its own clip out of the video `source`. `clip` and the rest of the arguments
    change the rows; a clip on hold gets no post."""
    from fanops.clip import clip_id
    from fanops.models import Clip, ClipState, Moment, MomentState, Post, PostState, Source

    moment = f"m_{pid}"
    video, cut = cfg.sources / f"{source}.mp4", cfg.clips / f"{clip_id(moment)}.mp4"
    for path, seconds in ((video, "120"), (cut, "7")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(seconds)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id=source, source_path=str(video), title=f"About {source}", duration=120, language="en"))
        led.add_moment(
            Moment(
                id=moment,
                parent_id=source,
                content_token=pid,
                start=start,
                end=start + 7,
                reason=f"why {pid}",
                hook=f"HOOK {pid}",
                state=MomentState.clipped,
                affinities=[account],
            )
        )
        row = {"path": str(cut), "state": ClipState.queued, "cut_seconds": 7.0, **(clip or {})}
        led.add_clip(Clip(id=clip_id(moment), parent_id=moment, **row))
        if row.get("held"):
            return
        waits = {
            "state": PostState.awaiting_approval,
            "caption": f"Caption {pid}.",
            "created_at": "2026-01-05T10:00:00Z",
            "cut_seconds": 7.0,
        }
        led.add_post(
            Post(id=pid, parent_id=clip_id(moment), account=account, account_id="1", platform=platform, **waits | post)
        )


def send(cfg, pid: str):
    """The operator sends this queued post now. What it still lacks is there: a picked moment, three tags that qualify, a
    channel that Zernio publishes."""
    with Ledger.transaction(cfg) as led:
        post = led.posts[pid]
        moment = led.clips[post.parent_id].parent_id
        led.add_moment(Moment(id=moment, parent_id="src_1", start=0, end=7, reason="r", state=MomentState.clipped))
        qualify(cfg, led, post, now=cfg.host.now())
    if not cfg.accounts_path.exists():
        on_zernio(cfg, f"{post.account}/{post.platform.value}", account_id=post.account_id)
    return publish_post(cfg, pid)


def at_72h(**counts) -> dict:
    """The fields of a post that had these numbers when it was 72 hours old and has them still: it can be compared."""
    return {"metrics": counts, "metrics_series": [{**counts, "offset": "72h", "captured_at": "2026-01-05T00:00:00Z"}]}


def doctor_report(cfg) -> dict:
    """What `fanops doctor --json` prints: its checks and notes."""
    from fanops.doctor import build_health_report

    return build_health_report(cfg).to_json_dict()


def ingest_drops(led, cfg, *, origin="drop", inbox=None, origin_paths=None):
    """Take what lies in the inbox through both steps of the intake, as a pass does. Returns the ledger and the counts."""
    from fanops.ingest import archive_staged, ingest_staged, stage_inbox_candidates

    staged = stage_inbox_candidates(cfg, origin=origin, inbox=inbox, origin_paths=origin_paths)
    led, counts = ingest_staged(led, cfg, staged)
    archive_staged(cfg, staged)
    return led, counts


# The environment of a test with the real tools: where the programs and their models lie.
TOOLS = {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}


def run_cli(cfg, *argv: str) -> int:
    """The exit code of `fanops <argv>` on this config."""
    return run_command(cfg, build_parser().parse_args(argv))


def migrated(cfg, raw: dict) -> Ledger:
    """The ledger this code makes of rows that an earlier version wrote, saved as the live one."""
    led = Ledger(cfg)
    led._fill(raw)
    led.save()
    return led


def pytest_configure(config):
    # #13: studio tests use pytest.importorskip("flask"), so a flask-less interpreter SKIPS them — fine
    # LOCALLY, but it silently false-greens the whole studio surface for anyone running bare `pytest`
    # without the [studio] extra. CI (and a strict local run) sets FANOPS_REQUIRE_STUDIO=1, which turns a
    # missing flask into a hard SESSION ABORT — the same skip→fail intent as FANOPS_REQUIRE_E2E for the
    # real-tooling suite, implemented here as a collection-time precondition (not a per-test guard).
    if os.getenv("FANOPS_REQUIRE_STUDIO") == "1" and importlib.util.find_spec("flask") is None:
        pytest.exit("FANOPS_REQUIRE_STUDIO=1 but flask is absent — run: pip install -e '.[dev,studio]'", returncode=1)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    from tests._require_e2e import integration_skip_failure_longrepr, require_e2e, skip_reason_from_report

    outcome = yield
    rep = outcome.get_result()
    if not require_e2e():
        return
    if "integration" not in item.keywords:
        return
    if not rep.skipped or getattr(rep, "wasxfail", None):
        return
    reason = skip_reason_from_report(rep)
    rep.outcome = "failed"
    rep.longrepr = integration_skip_failure_longrepr(call.when, reason)


_unit = False
_watching: list[Callable[[str, tuple], None]] = []


def _no_other_server(event: str, args: tuple) -> None:
    """A unit test reaches the servers it starts on this Mac and no other, whatever the code under it tries."""
    asked = {"socket.getaddrinfo": lambda: args[0], "socket.connect": lambda: args[1][0]}.get(event)
    if _unit and asked and isinstance(args[1], (tuple, int, str, type(None))):
        where = asked()
        if isinstance(where, str) and where not in {"127.0.0.1", "::1", "localhost", ""} and not where.startswith("/"):
            raise Undeclared(f"the test tried to reach {where}")
    for watch in _watching:
        watch(event, args)


sys.addaudithook(_no_other_server)


@pytest.fixture(autouse=True)
def _outside_is_closed(request):
    global _unit
    _unit = not (request.node.get_closest_marker("integration") or request.node.get_closest_marker("smoke"))
    yield
    _unit = False


@pytest.fixture
def opened():
    """Every file that this process opens during the test, as (path, flags), and every ledger it connects to, with 0."""
    files: list[tuple[str, int]] = []

    def watch(event: str, args: tuple) -> None:
        if event == "open" and isinstance(args[0], str | os.PathLike):
            files.append((os.fspath(args[0]), args[2]))
        elif event == "sqlite3.connect":
            files.append((os.fspath(args[0]), 0))

    _watching.append(watch)
    yield files
    _watching.remove(watch)


def unhook_run_log():
    """Undo `log.configure`, which is once per process."""
    root = logging.getLogger()
    for h in [h for h in root.handlers if isinstance(getattr(h, "stream", None), _RunLog)]:
        root.removeHandler(h)


@pytest.fixture(autouse=True)
def _hermetic_run_log():
    """`cli.main` and `create_app` hook stdlib logging to that test's run.log; the next test must not write there."""
    yield
    unhook_run_log()


# ── VCR: source external API shapes from the REAL call, never a guess ──────────────────────────────
# pytest-recording/VCR.py records the verbatim request+response of every external HTTP call into a
# cassette (tests/cassettes/), then replays it. The recorded body IS the contract — Meta/Zernio's
# actual shape, not a hand-written classifier. First capture: `pytest --record-mode=once <test>` (hits the
# live endpoint once). Thereafter tests replay the cassette offline. Secrets NEVER hit disk: the token
# (access_token query param + Authorization header) is scrubbed to DUMMY before the cassette
# is written, so cassettes are safe to commit and version alongside the code they pin.
@pytest.fixture(scope="module")
def vcr_config():
    return {
        "filter_query_parameters": [("access_token", "DUMMY"), ("input_token", "DUMMY"), ("user_id", "DUMMY")],
        "filter_headers": [("authorization", "DUMMY"), ("Authorization", "DUMMY")],
        "filter_post_data_parameters": [("access_token", "DUMMY")],
        # MATCH on method + path ONLY — deliberately NOT on the query string. The token rides the query
        # (access_token/input_token); it is scrubbed to DUMMY on write, but a replay in CI carries a
        # DIFFERENT (or absent) token, so matching on query would never match the recorded DUMMY and every
        # replay would miss (the CI `unit` failure: "Matchers failed: query"). Path+method uniquely
        # identifies each recorded Graph edge here, so this is exact without leaking the secret into the key.
        "match_on": ["method", "path"],
        # record_mode is NOT pinned here — it is driven by the CLI `--record-mode` flag (default "none"
        # via pytest-recording, so a missing cassette is an error, not a silent live call). Pinning it to
        # "none" here would (a) override --record-mode=once so recording never happens, and (b) on a
        # replay-miss VCR raises with the UNFILTERED request URI — leaking the real token into the error
        # (filter_query_parameters only scrubs what is WRITTEN to a cassette, not a miss-error). Leaving it
        # unpinned lets `--record-mode=once` actually record, and normal runs still default to none.
        "decode_compressed_response": True,
    }


@pytest.fixture
def zernio():
    with LocalZernio() as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        yield server
        server.shutdown()
        thread.join()
