"""The keeper brings the ledger to the deployed code's version before anything starts on that code."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import fanops
from fanops import daemon
from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.ledger import SCHEMA_VERSION, Ledger
from fanops.ledger_sqlite import SqliteLedgerStore
from fanops.models import Source
from tests.fakes import FakeHost
from tests.test_self_adopt import _FF, _attest, _behind, _deployed_sha, _fake_ensure_run, _kickstart_argv

_PYTHON = Path(sys.executable).name
_MIGRATE = [sys.executable, "-m", "fanops.ledger", "migrate"]
_ONE_MORE_STEP = """
SCHEMA_VERSION += 1
_MIGRATIONS[SCHEMA_VERSION] = lambda raw: {**raw, "tag_log": {"a|c": "2026-01-01T00:00:00Z"}}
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
    assert (now["schema_version"], now["tag_log"]) == (SCHEMA_VERSION + 1, {"a|c": "2026-01-01T00:00:00Z"})
    with pytest.raises(ControlFileError, match="upgrade fanops"):
        Ledger.load(cfg)  # this process has the code from before the deploy
    (line,) = [x for x in map(json.loads, cfg.log_path.read_text().splitlines()) if x["outcome"] == "migrated"]
    assert (line["from_version"], line["to_version"]) == (f"1.{SCHEMA_VERSION}", f"1.{SCHEMA_VERSION + 1}")
    assert (
        "sources 1" in line["rows_before"]
        and "tag_log" not in line["rows_before"]
        and "tag_log 1" in line["rows_after"]
    )
    before = SqliteLedgerStore(cfg).read_raw_from(cfg.control / line["copy"])
    assert before is not None and (before["schema_version"], before["tag_log"]) == (SCHEMA_VERSION, {})


def test_the_command_names_the_data_folder(tmp_path):
    """Left to find it alone, the new process would look in the folder it was started from."""
    given = []

    def python(words, **kw):
        given.append((words, kw["env"]))
        return 0

    host = FakeHost(run={_PYTHON: python})
    daemon._migrate_ledger(Config(tmp_path, env={"PATH": "/bin"}, host=host))
    assert given == [(_MIGRATE, {"PATH": "/bin", "FANOPS_ROOT": str(tmp_path)})]


def test_a_failed_migration_is_a_refused_deploy(tmp_path):
    said = "Traceback (most recent call last):\nfanops.errors.ControlFileError: ledger.sqlite invalid: clips c1\n"
    for answer in (subprocess.CompletedProcess([], 1, "", said), subprocess.TimeoutExpired(_MIGRATE, 600)):
        cfg = Config(tmp_path, env={}, host=FakeHost(run={_PYTHON: answer}))
        with pytest.raises(daemon.DeployRefused, match=r"nothing was restarted.*(clips c1|TimeoutExpired)"):
            daemon._migrate_ledger(cfg)


def test_the_ledger_is_migrated_before_the_restart(tmp_path, monkeypatch):
    cfg, calls, uid = _behind(monkeypatch, tmp_path)
    daemon.ensure(cfg)
    merge = next(i for i, c in enumerate(calls) if c[:1] == ["git"] and c[3:] == _FF)
    assert merge < calls.index(_MIGRATE) < calls.index(_kickstart_argv(uid))


def test_nothing_restarts_when_the_migration_fails(tmp_path, monkeypatch):
    cfg, calls, _uid = _behind(monkeypatch, tmp_path, migrate_rc=1)
    with pytest.raises(daemon.DeployRefused, match="nothing was restarted"):
        daemon.ensure(cfg)
    assert _MIGRATE in calls and not [c for c in calls if "kickstart" in c]


def test_a_pump_on_the_deployed_code_gets_its_ledger_migrated_too(tmp_path, monkeypatch):
    """The Mac went down between the merge and the migration. The pump started on the new code, so it is not stale."""
    cfg, calls, _uid = _fake_ensure_run(monkeypatch, tmp_path, list_out='\t"PID" = 4321;\n', ps_etime="27:46:39\n")
    monkeypatch.setenv("FANOPS_AUTO_ADOPT", "1")
    _attest(cfg, _deployed_sha() or "")
    daemon.ensure(cfg)
    assert _MIGRATE in calls and not [c for c in calls if "kickstart" in c]
