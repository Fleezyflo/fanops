# tests/conftest.py — hermetic env baseline for the unit suite.
#
# Before Brief 02, Config.__init__ called load_dotenv(self.root / ".env"); a Config() built with
# the default cwd root (as several tests do) loaded the OPERATOR's live repo .env into os.environ.
# After Brief 02, Config() is side-effect-free; load_dotenv runs once in cli.main() at process entry.
# Tests that invoke cli.main() may still hit that path — the leak class is the same: repo .env vars
# persisting in os.environ and silently flipping later tests. This fixture closes that isolation bug.
#
# Strategy: strip the publish-mode/credential vars at the START of every test and restore the real
# process environment AFTER. Tests that want a live backend still set it explicitly via monkeypatch
# (and get their own clean teardown). The suite no longer depends on what FANOPS_LIVE happens to be
# in the repo .env.
import importlib.util
import json
import logging
import os
from threading import Thread

import pytest

import fanops.llm as _fanops_llm
from fanops.cli import build_parser
from fanops.cli_dispatch import dispatch
from fanops.errors import LockBusyError
from fanops.ledger import Ledger
from fanops.ledger_sqlite import SqliteLedgerStore
from fanops.log import _RunLog
from fanops.settings import BOOL_ENV_FIELDS
from tests.fakes import LocalZernio

_REAL_CLAUDE_LOGIN_STATUS = _fanops_llm.claude_login_status  # original probe; autouse stubs the module attr


def ledger_lock_is_free(cfg) -> bool:
    """True iff the ledger store write lock can be acquired right now (i.e. NOT held). Used inside an
    injected network/subprocess closure to assert the lock is NOT held during slow work."""
    try:
        with SqliteLedgerStore(cfg).lock(timeout=0.01):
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


def doctor_report(cfg, **given) -> dict:
    """What `fanops doctor` prints: its checks and notes."""
    from fanops.health_model import build_health_report

    return build_health_report(cfg, **given).as_dict()


def ingest_drops(led, cfg, *, origin="drop", inbox=None, origin_paths=None):
    """Take what lies in the inbox through both steps of the intake, as a pass does. Returns the ledger and the counts."""
    from fanops.ingest import _archive_staged, ingest_staged, stage_inbox_candidates

    staged = stage_inbox_candidates(cfg, origin=origin, inbox=inbox, origin_paths=origin_paths)
    led, counts = ingest_staged(led, cfg, staged)
    _archive_staged(cfg, staged)
    return led, counts


def run_cli(cfg, *argv: str) -> int:
    """`fanops <argv>` on this config, through the real parser and dispatch."""
    return dispatch(build_parser().parse_args(argv), cfg)


def migrated(cfg, raw: dict) -> Ledger:
    """The ledger this code makes of rows that an earlier version wrote, saved as the live one."""
    led = Ledger(cfg)
    led._fill(raw)
    led.save()
    return led


# Vars the repo .env can leak that change publish/auth behavior — neutralized per test so a live .env
# never poisons a unit test. (ZERNIO_API_KEY/ZERNIO_API_URL ride along so a leaked key can't 'connect'
# a backend the test didn't ask for, nor send its doctor probes to the live API.)
# FANOPS_HOOK_JUDGE rides along: it DEFAULTS ON (v2), so a dev's repo .env carrying =off would
# silently flip the critic OFF for every test that doesn't set it explicitly. Stripping it makes each test see the CODE default; opt-out tests set it via
# monkeypatch and get clean teardown.
# META_GRAPH_TOKEN/META_IG_USER_ID/META_GRAPH_URL ride along (insights / deferred Graph hashtag).
# FANOPS_IG_SCRAPE_USER rides along: a login leaking into the session makes
# a test measure through the operator's own logins.
# Stripping it leaves every test without a login; a test about one names it in `Config(root, env=…)`.
# FANOPS_CONCURRENT_SOURCES/FANOPS_CONCURRENT_WORKERS ride along (parallel-source pipeline): the
# concurrency flag DEFAULTS OFF (the byte-identical contract), so an operator's repo .env carrying
# =1 leaking into the session would silently flip every test onto the pooled path (and the worker
# count along with it). Stripping them makes each test see the OFF default; the concurrent tests
# set them explicitly via monkeypatch and get clean teardown.
#
# EVERY registered boolean flag is scrubbed, and that half of the list is DERIVED, not typed: a flag
# whose leak flips a code default is exactly what `settings.BOOL_ENV_FIELDS` enumerates, so a newly
# registered flag is hermetic on the commit that registers it instead of on the commit where someone
# notices. `_NON_FLAG_LEAKY` below is the remainder — vars that are not registered boolean flags
# (credentials, tuning numbers, and the four read directly by config.py with no Settings field).
_NON_FLAG_LEAKY = (
    "FANOPS_ROOT",
    "BLOTATO_API_KEY",
    "ZERNIO_API_KEY",
    "ZERNIO_API_URL",
    "FANOPS_HOOK_JUDGE",
    "FANOPS_LLM_MODEL",  # a repo .env model pin must not leak into the dispatch-default/AUTO tests
    "META_GRAPH_TOKEN",
    "META_IG_USER_ID",
    "FANOPS_IG_SCRAPE_USER",
    "META_GRAPH_URL",
    "FANOPS_GC_KEEP_DAYS",  # content-lifecycle Phase 3: a repo .env value must not leak into the gc-window tests
    "YOUTUBE_API_KEY",  # tag_activity: a leaked key would point a unit test at the live YouTube API
    "YOUTUBE_CLIENT_ID",  # with the secret, a leaked pair makes every YouTube channel one token from live
    "YOUTUBE_CLIENT_SECRET",
    "SENTRY_DSN",  # a leaked DSN would send the suite's deliberate failures to the operator's Sentry project
    "FANOPS_CONCURRENT_SOURCES",
    "FANOPS_CONCURRENT_WORKERS",
    # FANOPS_CREATIVE_VARIATION is a persona/learning flag with NO Settings field (config.py reads
    # it directly), so BOOL_ENV_FIELDS cannot carry it — once the operator persists =1 to the repo
    # .env (the supported "system default") it must not leak into tests that assume the code default.
    "FANOPS_CREATIVE_VARIATION",
    # S03 source sharding: a repo .env value must not leak into tests that assume the code default.
    # FANOPS_AUTO_ADOPT is now a registered BoolEnv (Settings) -> auto-scrubbed via BOOL_ENV_FIELDS
    # (DEFAULTS ON; a repo .env =0/=1 must not leak into test_run_loop.py's `run --loop`).
    # MOL-732: the operator tz decides which CALENDAR DAY (and hour) a stamp buckets into —
    # timeutil.operator_local_day. The operator's live .env DOES set it,
    # set it explicitly via monkeypatch (test_operator_timezone_cadence_window, test_studio_views,
    # test_bulk_approve_spread, test_studio_actions, test_home_rebuild) and are unaffected.
    "FANOPS_OPERATOR_TZ",
)
_LEAKY_ENV = tuple(dict.fromkeys(BOOL_ENV_FIELDS + _NON_FLAG_LEAKY))


@pytest.fixture(autouse=True)
def _unit_requires_faster_whisper(request, mocker):
    """Unit tests assume the [asr] extra is present. Production refuses without it; tests that
    prove the refuse patch `_fw_available` False. Integration tests use the real import."""
    if request.node.get_closest_marker("integration"):
        return
    mocker.patch("fanops.transcribe._fw_available", return_value=True)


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


@pytest.fixture(autouse=True)
def _hermetic_home(tmp_path, monkeypatch):
    """daemon.plist_path() is Path.home()/Library/LaunchAgents. A machine with a real
    com.fanops.daemon plist makes every cwd-fallback cli.main() exit 2. CI has no plist.
    A test that needs a plist sets HOME itself and overrides this."""
    home = tmp_path / "_pytest_home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


@pytest.fixture(autouse=True)
def _no_real_publish_sleep(monkeypatch):
    """The publish retry-backoff (post/run.py `_sleep`) calls a REAL time.sleep. Any test that drives the live
    publish path without stubbing it stalls the whole suite for many seconds (the 48%-stall footgun).
    Neutralize the WAIT globally here — the retry LOGIC still runs, only the wall-clock sleep is a no-op. A
    test that wants to assert the wait duration re-patches run._sleep to capture it."""
    monkeypatch.setattr("fanops.post.run._sleep", lambda *_a, **_k: None)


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


@pytest.fixture(autouse=True)
def _hermetic_publish_env():
    # `saved` covers the force-set var below too: it is a registered bool flag, so BOOL_ENV_FIELDS
    # puts it in _LEAKY_ENV and the restore loop puts the operator's real value back.
    saved = {k: os.environ.get(k) for k in _LEAKY_ENV}
    for k in _LEAKY_ENV:
        os.environ.pop(k, None)
    # Force vocal isolation OFF for the unit suite: it DEFAULTS ON (the music transcription fix), but
    # transcribe_source would then shell real `demucs` on fixture audio — slow + non-hermetic. Tests
    # that exercise the isolation wiring opt back in explicitly (and monkeypatch isolate_vocals).
    os.environ["FANOPS_ISOLATE_VOCALS"] = "0"
    # Gates are answered ONLY by the LLM, so the LLM is MOCKED by the _hermetic_llm fixture below
    # (CLI present + default model raises a transient error).
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(autouse=True)
def _hermetic_llm(monkeypatch):
    """Gates are answered ONLY by the LLM, so the
    suite MOCKS the LLM two ways: (1) make the LLM CLI resolvable so doctor passes without a real
    install (no real binary is ever executed), and (2) make the responder's `claude -p` seam
    (fanops.responder.claude_json_meta) raise a TRANSIENT error so an incidental default answer_pending
    leaves every gate pending WITHOUT bumping the deterministic ceiling (the generic-Exception branch) —
    the same 'nothing gets answered' no-op the old ManualResponder gave, via the REAL llm code path.
    Tests that inject their own model bypass (2); tests that exercise the default model re-patch
    fanops.responder.claude_json_meta themselves (their patch wins, applied after this autouse fixture);
    tests that need the CLI genuinely ABSENT (doctor failure paths) monkeypatch shutil.which
    back to return None for the binary. `_which` pretends `claude` is on PATH, so the claude_login_status
    probe is also stubbed signed in on the plan (claude.ai, no end date) — otherwise a doctor test that
    forgets to mock the probe would shell the live CLI. Tests that must inspect the real probe import
    `_REAL_CLAUDE_LOGIN_STATUS` and mock `fanops.llm.subprocess.run`. (3) the run loop's
    clip-relevance judge (fanops.tag_line._judge) raises the same way; a test injects `judge_fn`.
    A test whose host answers for claude, `FakeHost(run={"claude": …})`, gets the real login probe, seam and judge."""
    import shutil

    import fanops.responder
    import fanops.tag_line

    _real_which = shutil.which
    real_ask, real_judge = fanops.responder.claude_json_meta, fanops.tag_line._judge

    def _host_answers(cfg) -> bool:
        return "claude" in getattr(getattr(cfg, "host", None), "programs", {})

    def _which(name, *a, **k):
        if name in ("claude", "cursor-agent"):
            return f"/usr/bin/{name}"  # pretend the LLM CLI is installed — never actually run
        return _real_which(name, *a, **k)

    monkeypatch.setattr("shutil.which", _which)

    def _login(cfg=None):
        if _host_answers(cfg):
            return _REAL_CLAUDE_LOGIN_STATUS(cfg)
        return {"loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": None}

    def _asks(real):
        def ask(*a, cfg=None, **k):
            if _host_answers(cfg):
                return real(*a, cfg=cfg, **k)
            raise RuntimeError("hermetic unit suite: no live LLM (inject a model, or patch claude_json_meta)")

        return ask

    monkeypatch.setattr(_fanops_llm, "claude_login_status", _login)
    monkeypatch.setattr("fanops.responder.claude_json_meta", _asks(real_ask))
    monkeypatch.setattr("fanops.tag_line._judge", _asks(real_judge))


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
