"""One run of the keeper (`fanops daemon ensure`, every two minutes) on a fake Mac, judged by how it leaves the Mac."""

import fcntl
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import fanops
from fanops import daemon, doctor, launchd
from fanops.config import Config
from fanops.daemon_siblings import KEEPER_POLL_INTERVAL_S, ensure_keeper_loaded
from fanops.daemon_studio import install_studio
from fanops.errors import ControlFileError
from fanops.health import pump_state
from fanops.launchd import plist_path
from fanops.ledger import SCHEMA_VERSION, Ledger
from fanops.ledger_sqlite import LAYOUT_VERSION, SqliteLedgerStore
from fanops.models import Source
from fanops.pipeline_run import _lock_path
from fanops.studio.app import create_app
from tests.conftest import run_cli
from tests.fakes import FakeHost, FakeMac

OLD, NEW = "1" * 40, "2" * 40
PUMP, STUDIO, KEEPER = launchd.PUMP_LABEL, daemon.STUDIO_LABEL, daemon.KEEPER_LABEL
RESTARTED = [f"start {PUMP}", f"start {STUDIO}"]


def _installed(tmp_path, every: int = 600) -> FakeMac:
    """The pump, its keeper and the Studio, up since yesterday on the commit that is checked out."""
    mac = FakeMac(Config(tmp_path, env={"HOME": str(tmp_path)}), head=OLD)
    daemon.install(mac.cfg, interval=every)
    install_studio(mac.cfg)
    mac.sleep(86400)
    mac.done.clear()
    return mac


@pytest.fixture
def mac(tmp_path) -> FakeMac:
    return _installed(tmp_path)


def _runs(mac: FakeMac, times: int) -> list[str]:
    """What the keeper changes in this many runs from now on."""
    mac.done.clear()
    for _ in range(times):
        daemon.ensure(mac.cfg)
        mac.sleep(KEEPER_POLL_INTERVAL_S)
    return mac.done


def _said(cfg: Config, stage: str) -> list[dict]:
    return [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["stage"] == stage]


def _errors(cfg: Config) -> list[dict]:
    return [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["level"] == "error"]


def _deploy_row(mac: FakeMac) -> dict:
    row = doctor._deploy_code_check(mac.cfg, pump_state(mac.cfg))
    assert row is not None
    return row


# ---- a deploy ----


def test_a_new_commit_is_deployed_migrated_and_restarted(mac):
    before = dict(mac.jobs)
    mac.github = NEW
    assert daemon.ensure(mac.cfg) == {"label": PUMP, "loaded": True, "action": "kickstart_stale_code", "deps": ""}
    assert mac.done == ["merge", "migrate", *RESTARTED]
    assert (mac.head, mac.ledger, mac.studio["sha"]) == (NEW, NEW, NEW)
    [line] = _said(mac.cfg, "deploy")
    assert (line["outcome"], line["was"], line["now"]) == ("done", OLD[:12], NEW[:12])
    assert pump_state(mac.cfg).commit == NEW and mac.jobs[PUMP] != before[PUMP]
    # 19 Dec 2026: the keeper ended a pump in its first pass, which took half an hour. This one said at its first tick
    # which code it runs, so it is left alone for as long as its pass takes.
    assert _runs(mac, 30) == []


def test_a_dirty_checkout_is_refused_and_reported(mac):
    mac.github, mac.merged_at = NEW, mac.clock
    mac.fails["merge"] = (
        "error: Your local changes to the following files would be overwritten by merge:\n"
        "\tdocs/CONFIG.md\n\tdocs/FLAGS.md\nPlease commit your changes or stash them before you merge.\n"
        "error: The following untracked working tree files would be overwritten by merge:\n"
        "\tsrc/fanops/daemon.py\nPlease move or remove them before you merge.\nAborting\n"
    )
    assert run_cli(mac.cfg, "daemon", "ensure") == 2
    assert (mac.head, mac.done) == (OLD, [])
    [line] = _errors(mac.cfg)
    assert (line["stage"], line["outcome"]) == ("deploy", "refused")
    assert line["err"] == "111111111111 -> 222222222222: docs/CONFIG.md, docs/FLAGS.md, src/fanops/daemon.py"
    assert _deploy_row(mac)["ok"]  # a deploy takes the keeper up to two runs
    mac.sleep(2 * KEEPER_POLL_INTERVAL_S + 1)
    row = _deploy_row(mac)
    assert not row["ok"] and row["hint"].startswith("222222222222 is merged but disk is 111111111111")
    page = create_app(mac.cfg).test_client().get("/home/daemon-health").data.decode()
    assert 'data-daemon-warn="deploy"' in page and "222222222222 is merged" in page


@pytest.mark.parametrize(
    ("why", "level", "outcome", "err"),
    [
        ("it has a commit of its own", "error", "refused", "a commit that origin/main does not have"),
        ("no network", "warning", "fetch_failed", "unable to access"),
    ],
)
def test_a_checkout_that_cannot_move_forward_stays_as_it_is(mac, why, level, outcome, err):
    mac.github = NEW
    if why == "no network":
        mac.fails["fetch"] = "fatal: unable to access"
    else:
        mac.diverged = True
    assert _runs(mac, 1) == [] and mac.head == OLD
    [line] = _said(mac.cfg, "deploy")
    assert (line["level"], line["outcome"]) == (level, outcome) and err in line["err"]


@pytest.mark.parametrize("why", ["it is young", "it is in a pass", "its age is unknown", "FANOPS_AUTO_ADOPT=0"])
def test_a_busy_pump_keeps_its_code_and_its_packages(mac, why):
    mac.github, mac.outdated = NEW, True
    pump = mac.jobs[PUMP]
    lock = _lock_path(mac.cfg)
    lock.parent.mkdir(parents=True, exist_ok=True)
    held = os.open(lock, os.O_CREAT | os.O_RDWR)
    try:
        if why == "it is young":
            mac.born[pump] = mac.clock
        elif why == "it is in a pass":
            fcntl.flock(held, fcntl.LOCK_EX)
        elif why == "its age is unknown":
            mac.programs["ps"] = 1
        else:
            mac.cfg.env["FANOPS_AUTO_ADOPT"] = "0"
        assert daemon.ensure(mac.cfg)["action"] == "none"
        assert (mac.head, mac.done) == (OLD, [])  # no new modules under a pump that is not replaced now
        assert [r["outcome"] for r in _said(mac.cfg, "deploy")][:1] == (
            ["deferred"] if mac.cfg.settings.FANOPS_AUTO_ADOPT else []
        )
        assert _deploy_row(mac)["ok"] or not mac.cfg.settings.FANOPS_AUTO_ADOPT  # it waits on purpose
        mac.head = NEW  # moved by hand
        assert daemon.ensure(mac.cfg)["action"] == "none"
        assert mac.jobs[PUMP] == pump and not [step for step in mac.done if step != f"start {STUDIO}"]
    finally:
        os.close(held)


def test_a_wedged_pump_is_restarted(mac):
    """It hangs before its first tick, so it never said which code it runs."""
    mac.cfg.log_path.unlink()
    row = _deploy_row(mac)
    assert row["ok"] is False and "missing pump SHA" in row["hint"]
    assert _runs(mac, 1) == [f"start {PUMP}"]
    row = _deploy_row(mac)
    assert (row["ok"], row["hint"]) == (True, "")


@pytest.mark.parametrize(("every", "restarts"), [(600, 5), (1800, 2)])
def test_a_pump_that_never_reports_gets_time_for_a_pass(tmp_path, every, restarts):
    """16 Jul 2026: the wait was as long as the pause between two runs of the keeper, which then ended the pump every
    two minutes and no pass was ever finished. It is one interval of the pump and one of the keeper: in an hour, 12
    minutes each, or 32."""
    mac = _installed(tmp_path, every)
    mac.mute = True
    mac.cfg.log_path.unlink()
    assert _runs(mac, 30) == [f"start {PUMP}"] * restarts


# ---- the ledger ----

_PYTHON = Path(sys.executable).name
_MIGRATE = [sys.executable, "-m", "fanops.ledger", "migrate"]
_ONE_MORE_STEP = """
SCHEMA_VERSION += 1
_MIGRATIONS[SCHEMA_VERSION] = lambda raw: {**raw, "batches": {"b": {"id": "b", "name": "new"}}}
"""


def test_the_migration_runs_the_new_code(tmp_path):
    """After a fast-forward the keeper still has the previous code in memory, and only the disk has the new step."""
    checkout = tmp_path / "checkout" / "src"
    shutil.copytree(Path(fanops.__file__).parent, checkout / "fanops", ignore=shutil.ignore_patterns("__pycache__"))
    module = checkout / "fanops" / "ledger.py"
    code, entry, main = module.read_text().partition('\nif __name__ == "__main__":')
    module.write_text(code + _ONE_MORE_STEP + entry + main)
    cfg = Config(tmp_path / "data", env={"PYTHONPATH": str(checkout)})
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s", source_path="/v.mp4"))

    daemon._migrate_ledger(cfg)

    now = SqliteLedgerStore(cfg).read_raw()
    assert now is not None and set(now["sources"]) == {"s"}
    assert (now["schema_version"], set(now["batches"])) == (SCHEMA_VERSION + 1, {"b"})
    with pytest.raises(ControlFileError, match="upgrade fanops"):
        Ledger.load(cfg)  # this process has the code from before the deploy
    (line,) = [x for x in map(json.loads, cfg.log_path.read_text().splitlines()) if x["outcome"] == "migrated"]
    assert (line["from_version"], line["to_version"]) == (
        f"{LAYOUT_VERSION}.{SCHEMA_VERSION}",
        f"{LAYOUT_VERSION}.{SCHEMA_VERSION + 1}",
    )
    assert (line["rows_before"], line["rows_after"]) == ("sources 1", "batches 1, sources 1")
    before = SqliteLedgerStore(cfg).read_raw_from(cfg.control / line["copy"])
    assert before is not None and (before["schema_version"], before["batches"]) == (SCHEMA_VERSION, {})


def test_the_command_names_the_data_folder(tmp_path):
    """Left to find it alone, the new process would look in the folder it was started from."""
    given = []

    def python(words, **kw):
        given.append((words, kw["env"]))
        return 0

    host = FakeHost(run={_PYTHON: python})
    daemon._migrate_ledger(Config(tmp_path, env={"PATH": "/bin"}, host=host))
    assert given == [(_MIGRATE, {"PATH": "/bin", "FANOPS_ROOT": str(tmp_path)})]


def test_nothing_restarts_when_the_migration_fails(mac):
    mac.github = NEW
    mac.fails["migrate"] = "Traceback:\nfanops.errors.ControlFileError: ledger.sqlite invalid: clips c1\n"
    with pytest.raises(daemon.DeployRefused, match=r"nothing was restarted: .*clips c1"):
        daemon.ensure(mac.cfg)
    assert mac.done == ["merge"]


def test_a_pump_on_the_deployed_code_gets_its_ledger_migrated_too(mac):
    """The Mac went down between the merge and the migration. The pump started on the new code, so it is not stale."""
    mac.ledger = "an older commit"
    assert _runs(mac, 3) == ["migrate"]


# ---- the packages ----


def test_changed_packages_restart_a_pump_on_current_code_once(mac, capsys):
    """The deploy that changes the sync rule restarts under the previous rule; the next run applies the new one."""
    mac.outdated = True
    for action, steps in (("kickstart_deps; deps synced", ["sync", *RESTARTED]), ("none", [])):
        mac.done.clear()
        assert run_cli(mac.cfg, "daemon", "ensure") == 0
        assert capsys.readouterr().out.strip().endswith(f"action={action}") and mac.done == steps


@pytest.mark.parametrize("has", ["0.0.1", None])
def test_pip_brings_the_pinned_uv_first(mac, has):
    mac.uv, mac.outdated = has, True
    assert _runs(mac, 1) == ["pip", "sync", *RESTARTED] and mac.uv == daemon.uv_pin()


@pytest.mark.parametrize("step", ["pip", "sync"])
def test_a_half_synced_environment_starts_nothing(mac, step):
    mac.uv, mac.outdated = "0.0.1", True
    mac.fails[step] = "error: first\n  cause: ERROR: last\n"
    assert daemon.ensure(mac.cfg)["action"] == "none"
    assert not [s for s in mac.done if s.startswith("start")]
    assert daemon._sync_locked_deps(mac.cfg) == (False, "deps sync failed:   cause: ERROR: last")


def test_the_sync_fills_this_environment_with_the_production_set(mac):
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    extras = project["project"]["optional-dependencies"]
    assert set(daemon._DEPLOY_EXTRAS) <= set(extras) - {"dev"}
    # Dependabot locks with the uv it ships, so only the deploy extra pins one: elsewhere it would stop its updates.
    assert extras["deploy"] == [f"uv=={daemon.uv_pin()}"] and re.fullmatch(r"[\d.]+", daemon.uv_pin())
    assert "==" not in project["tool"]["uv"]["required-version"]
    given = []

    def python(words, *, cwd, env, **_):
        given.append((cwd, env["UV_PROJECT_ENVIRONMENT"]))
        return mac._python(words)

    mac.programs[_PYTHON] = python
    assert daemon._sync_locked_deps(mac.cfg) == (True, "")
    assert set(given) == {(Path(__file__).parents[1], sys.prefix)}
    assert [f"--extra={x}" for x in daemon._DEPLOY_EXTRAS] == [w for w in mac.ran[-1] if w.startswith("--extra")]


# ---- the jobs of launchd ----


def test_the_studio_restarts_when_it_serves_other_code(mac):
    assert mac.studio is not None
    mac.studio["sha"] = "0" * 40
    assert daemon.ensure(mac.cfg)["action"] == "kickstart_studio" and mac.done == [f"start {STUDIO}"]
    mac.studio = None  # no answer is no other code
    assert _runs(mac, 2) == []


def test_a_job_that_launchd_dropped_is_loaded_again(mac):
    del mac.jobs[PUMP], mac.jobs[KEEPER]
    res = daemon.ensure(mac.cfg)
    assert (res["loaded"], res["action"], mac.done) == (True, "bootstrap", [f"start {PUMP}"])
    assert KEEPER in mac.jobs
    del mac.jobs[KEEPER]
    assert ensure_keeper_loaded(mac.cfg) is True and KEEPER in mac.jobs  # the pump asks for it in every tick
    daemon.stop(mac.cfg, remove=True)
    mac.done.clear()
    res = daemon.ensure(mac.cfg)
    assert (res["loaded"], res["action"], mac.done) == (False, "none", [])  # it is not installed any more
    assert ensure_keeper_loaded(mac.cfg) is False


@pytest.mark.parametrize("job", [PUMP, STUDIO, KEEPER])
def test_an_older_job_description_is_written_anew_and_loaded(mac, job):
    """The keeper renews the pump and the Studio, the pump renews the keeper: a reload ends the run that asks for it."""
    path = plist_path(mac.cfg, job)
    now = path.read_bytes()
    path.write_bytes(plistlib.dumps({**plistlib.loads(now), "StandardOutPath": "/an/older.out"}))
    assert daemon.ensure(mac.cfg)["action"] == ("none" if job == KEEPER else "rewrite_plist")
    assert (path.read_bytes() == now) is (job != KEEPER)
    assert ensure_keeper_loaded(mac.cfg) is True
    assert path.read_bytes() == now and mac.plists[job] == plistlib.loads(now)
    assert mac.done == ([] if job == KEEPER else [f"start {job}"])
    assert _runs(mac, 12) == []


# ---- the age of a process ----


@pytest.mark.parametrize(
    ("said", "seconds"),
    [("      05:32", 332), ("01:02:03", 3723), ("2-03:04:05", 183845), ("00:00", 0), ("10-00:00:00", 864000)]
    + [(junk, None) for junk in ("", "   ", "not-a-time", "1:2:3:4", "abc:def", "-", "5")],
)
def test_the_age_as_ps_writes_it(said, seconds):
    assert daemon._parse_etime(said) == seconds


def test_this_computers_ps_knows_what_the_keeper_asks(tmp_path):
    """16 Jul 2026: it asked for `etimes`, which the Mac's ps does not have. Every age was unknown, and no new code was
    ever adopted."""

    def ps(argv, **_):
        return subprocess.run(argv, capture_output=True, text=True, timeout=10)

    me = os.getpid()
    cfg = Config(tmp_path, host=FakeHost(run={"launchctl": f'\t"PID" = {me};\n', "ps": ps}))
    job = daemon.pump_job(cfg)
    assert job.pid == me and job.age_s is not None and job.age_s >= 0
    assert daemon.pump_job(Config(tmp_path, host=FakeHost())) == daemon.PumpJob(loaded=False)
