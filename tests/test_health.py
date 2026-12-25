"""How FanOps says that something is wrong: one report (`doctor.build_health_report`), what Zernio and claude answer
(`health.system_health`), and what the pump writes down for the Studio's pages."""

import ast
import json
from pathlib import Path

import pytest
import requests

from fanops import health
from fanops.config import Config
from fanops.doctor import _check
from fanops.health import DepHealth, HealthReport, Severity, half_live_state, report_is_healthy
from fanops.studio import views
from fanops.studio.app import create_app
from tests.claude_fakes import Claude
from tests.conftest import doctor_report, on_zernio, run_cli
from tests.fakes import FakeHost

ACCOUNTS = ("GET", "http://zernio.test/v2/accounts")
KEY = {"ZERNIO_API_KEY": "sk_test", "ZERNIO_API_URL": "http://zernio.test/v2"}


def _cfg(tmp_path, answer=(200, {"data": []}), claude=None, **env) -> Config:
    """Zernio gives this answer to the list of accounts."""
    host = FakeHost(run={"claude": claude}, http={ACCOUNTS: answer})
    return Config(tmp_path, env=KEY | env, host=host)


# ---- the report ----


@pytest.mark.parametrize(
    ("severity", "healthy"), [("ok", True), ("info", True), ("warn", True), ("fail", False), ("unknown", False)]
)
def test_a_report_is_healthy_until_something_stops(severity, healthy):
    row = _check("x", severity=severity, hint="why")
    for report in (HealthReport([row], []), HealthReport([], [], [DepHealth("x", True, "why", Severity(severity))])):
        assert report_is_healthy(report) is healthy
        assert (report.to_json_dict()["healthy"], report.to_json_dict()["severity"]) == (healthy, severity)
    assert row["ok"] is healthy and row["hint"] == ("" if severity == "ok" else "why")


def test_a_row_without_a_severity_is_fine_or_fails():
    assert [_check("x", ok)["severity"] for ok in (True, False)] == ["ok", "fail"]
    assert [DepHealth("x", ok, "").severity for ok in (True, False)] == [Severity.OK, Severity.FAIL]


def test_the_doctor_says_the_same_in_words_and_as_json(tmp_path, capsys):
    cfg = Config(tmp_path, env={})
    assert run_cli(cfg, "doctor", "--json") == run_cli(cfg, "doctor") == 1
    said, _, words = capsys.readouterr().out.partition("fanops doctor\n")
    report = json.loads(said)
    failed = [c["label"] for c in report["checks"] if not c["ok"]]
    assert report["healthy"] is False and failed and all(f"[FAIL] {label}" in words for label in failed)


def test_one_report_for_the_doctor_and_go_live():
    src = Path(health.__file__).parent
    asked = {
        (path.relative_to(src).as_posix(), f.name)
        for path in src.rglob("*.py")
        for f in ast.walk(ast.parse(path.read_text()))
        if isinstance(f, ast.FunctionDef)
        for n in ast.walk(f)
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "build_health_report"
    }
    assert asked == {("commands/health.py", "cmd_doctor"), ("studio/views_golive.py", "golive_readiness")}


# ---- Zernio and claude ----


def test_without_a_key_zernio_is_not_asked(tmp_path):
    zernio, _ = health.system_health(Config(tmp_path, env={}, host=FakeHost(run={"claude": None})))
    assert (zernio.ok, zernio.detail) == (True, "skipped (not configured)")


@pytest.mark.parametrize(
    ("answer", "detail"),
    [
        ((200, {"data": []}), "reachable"),
        ((401, ""), "check ZERNIO_API_KEY"),
        ((500, ""), "500"),
        (requests.exceptions.ConnectionError("refused"), "unreachable"),
    ],
    ids=["200", "401", "500", "refused"],
)
def test_zernio_is_up_when_it_answers_the_key(tmp_path, answer, detail):
    cfg = _cfg(tmp_path, answer)
    zernio, _ = health.system_health(cfg)
    assert zernio.ok is (detail == "reachable") and detail in zernio.detail
    sent = cfg.host.http.sent[0]
    assert sent.url.startswith(ACCOUNTS[1]) and sent.headers["Authorization"] == "Bearer sk_test"


def test_without_claude_its_row_fails(tmp_path):
    _, claude = health.system_health(_cfg(tmp_path))
    assert claude.severity is Severity.FAIL and claude.detail.startswith("claude CLI not on PATH")


# ---- what the pump writes down for the pages ----


def _dependencies(cfg) -> str:
    """The Studio's section about them. It reads what the pump wrote, and asks nobody."""
    asked = len(cfg.host.http.sent)
    page = create_app(cfg).test_client().get("/golive/health").get_data(as_text=True)
    assert len(cfg.host.http.sent) == asked
    return page


def test_the_studio_shows_what_the_pump_last_heard(tmp_path):
    cfg = _cfg(tmp_path, (502, ""), Claude("a question"))
    assert "Dependencies unknown" in _dependencies(cfg) and "missing" in _dependencies(cfg)
    health.refresh_dep_snapshot(cfg)
    assert "Dependency down" in _dependencies(cfg) and "zernio" in _dependencies(cfg)
    cfg.host.sleep(1801)
    assert "Dependencies unknown" in _dependencies(cfg) and "stale" in _dependencies(cfg)
    cfg.deps_health_path.write_text("{")
    assert "unreadable" in _dependencies(cfg)


def test_only_the_pump_writes_it_down():
    src = Path(health.__file__).parent
    named = {
        path.relative_to(src).as_posix() for path in src.rglob("*.py") if "refresh_dep_snapshot" in path.read_text()
    }
    assert named == {"health.py", "commands/run.py"}


def test_a_ledger_that_cannot_be_read_is_said_above_the_setup_pages(tmp_path):
    """They need no ledger, so they open all the same, and the log says it once."""
    cfg = _cfg(tmp_path)
    cfg.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.ledger_path.write_text("not a ledger")
    studio = create_app(cfg).test_client()
    for page in ("/golive", "/personas", "/golive"):
        shown = studio.get(page)
        assert shown.status_code == 200 and "The ledger cannot be read" in shown.text
    assert cfg.log_path.read_text().count('"outcome":"ledger_unreadable"') == 1


# ---- publishing is on: what sends? ----


def test_publishing_without_a_channel_that_can_send_is_half_live(tmp_path):
    cfg = _cfg(tmp_path, FANOPS_LIVE="1")
    assert half_live_state(cfg).is_half_live and "no channel can publish" in half_live_state(cfg).hint
    assert views.build_system_strip(cfg)["half_live"] is True
    on_zernio(cfg, "ig/instagram")
    assert not half_live_state(cfg).is_half_live
    cfg.accounts_path.write_text("{")  # nobody can tell that a channel publishes
    assert half_live_state(cfg).is_half_live


def test_the_doctor_and_every_page_name_what_sends_and_what_is_wrong_with_it(tmp_path):
    cfg = _cfg(tmp_path, requests.exceptions.ConnectionError("refused"), FANOPS_LIVE="1")
    on_zernio(cfg, "ig/instagram")
    health.refresh_dep_snapshot(cfg)
    said = "zernio (unreachable)"
    assert doctor_report(cfg)["notes"][0] == f"publishing: {said} (LIVE)"
    assert f"· {said}" in create_app(cfg).test_client().get("/review").get_data(as_text=True)
