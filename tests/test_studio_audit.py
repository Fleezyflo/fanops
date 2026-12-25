"""00_control/studio_audit.log: every button of the Studio leaves one line there, a refused one with the reason."""

import json
import re

import pytest

from fanops.audit import write_audit
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import PostState
from fanops.studio.app import create_app
from tests.conftest import on_zernio, post_waits, run_cli
from tests.fakes import FakeHost


def _cfg(tmp_path, **env) -> Config:
    cfg = Config(tmp_path, env=env, host=FakeHost())
    on_zernio(cfg, "a/instagram", account_id="id_1")
    return cfg


def _lines(cfg: Config) -> list[dict]:
    path = cfg.control / "studio_audit.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_every_post_route_leaves_a_line(tmp_path):
    """Each address is pressed once, most of them without what they need, so they refuse and say why."""
    app = create_app(_cfg(tmp_path))
    cfg, client = app.config["FANOPS_CFG"], app.test_client()
    routes = [rule for rule in app.url_map.iter_rules() if "POST" in rule.methods]
    assert len(routes) > 30
    for rule in routes:
        path = re.sub(r"<[^>]+>", "gone", rule.rule)
        assert client.post(path).status_code == 200, path
        line = _lines(cfg)[-1]
        assert (line["action"], len(_lines(cfg))) == (path, routes.index(rule) + 1)
        assert line["ts"] == "2026-01-05T12:00:00Z" and line["ok"] is not bool(line["reason"]), line


def test_the_line_names_every_post_that_changed_and_no_other(tmp_path):
    cfg = _cfg(tmp_path)
    post_waits(cfg, "p1")
    post_waits(cfg, "p2", start=20)
    post_waits(cfg, "p3", start=40, state=PostState.queued, scheduled_time="2026-01-09T12:00:00Z")
    create_app(cfg).test_client().post("/posts/reject", data={"ids": ["p1", "p2", "p3", "gone"]})
    [line] = _lines(cfg)
    assert sorted(line["ids"]) == ["p1", "p2"] and line["ok"] and line["detail"] == {"rejected": 2}


def test_a_failure_inside_a_request_leaves_its_line_too(tmp_path):
    cfg = _cfg(tmp_path)
    post_waits(cfg, "p1")
    cfg.accounts_path.write_text("{")
    create_app(cfg).test_client().post("/schedule/move/p1", data={"new_time": "2026-02-01T12:00"})
    [line] = _lines(cfg)
    assert line["action"] == "/schedule/move/p1" and not line["ok"] and "accounts.json" in line["reason"]


def test_reading_a_page_leaves_no_line(tmp_path):
    cfg = _cfg(tmp_path)
    assert create_app(cfg).test_client().get("/schedule").status_code == 200 and _lines(cfg) == []


def test_a_line_that_cannot_be_written_undoes_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    post_waits(cfg, "p1")
    (cfg.control / "studio_audit.log").mkdir()  # a folder where the file belongs
    answer = create_app(cfg).test_client().post("/posts/approve", data={"ids": ["p1"]})
    assert answer.status_code == 200 and "This request failed" not in answer.text
    assert Ledger.load(cfg).posts["p1"].state is PostState.queued
    [line] = [r for r in map(json.loads, cfg.log_path.read_text().splitlines()) if r["stage"] == "audit"]
    assert (line["level"], line["outcome"], line["action"], line["ids"]) == (
        "warning",
        "write_failed",
        "/posts/approve",
        "1",
    )


def test_audit_tail_prints_the_last_lines(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    for i in range(3):
        write_audit(cfg, f"/schedule/move/p{i}", [f"p{i}"])
    assert run_cli(cfg, "audit", "tail", "-n", "2") == 0
    said = [json.loads(line)["ids"] for line in capsys.readouterr().out.splitlines()]
    assert said == [["p1"], ["p2"]]
    assert (cfg.control / "studio_audit.log").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("post", "moved"), [("p1", ["p1"]), ("gone", [])])
def test_the_command_that_sends_posts_back_says_why(tmp_path, post, moved):
    cfg = _cfg(tmp_path)
    post_waits(cfg, "p1", state=PostState.queued, scheduled_time="2026-01-09T12:00:00Z")
    assert run_cli(cfg, "bulk-send-to-review", post, "--reason", "wrong hooks") == 0
    [line] = _lines(cfg)
    assert (line["action"], line["ids"], line["reason"]) == ("bulk-send-to-review", moved, "wrong hooks")
