"""When an Instagram login may be asked: its count for the day, and its wait after a refusal."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from instagram_fakes import HOME, Safari

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.hashtag_scrape_policy import (
    SCRAPE_DAY_BUDGET,
    _cooldown_path,
    charge_scrape_user,
    healthy_scrape_users,
    read_active_cooldown,
    read_logins,
    scrape_user_blocked,
)
from fanops.ig_safari_shell import LoginRequired, WebThrottled
from tests.conftest import run_cli
from tests.fakes import FakeHost

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)


def _cfg(root, *logins, now=NOW, safari=None):
    host = FakeHost(run={"osascript": safari} if safari else {}, now=now)
    return Config(root, env={"FANOPS_IG_SCRAPE_USER": ",".join(logins)}, host=host)


def _record(cfg, login):
    return read_logins(cfg).get(login, {})


def test_each_refusal_in_a_row_waits_longer_and_an_answer_starts_over(tmp_path):
    cfg = _cfg(tmp_path, "one")
    for hours in (0.5, 1, 2, 6, 6):
        charge_scrape_user(cfg, "one", WebThrottled("please wait"))
        assert scrape_user_blocked(cfg, "one", cfg.host.now()) is True
        cfg.host.sleep(hours * 3600 - 1)
        assert scrape_user_blocked(cfg, "one", cfg.host.now()) is True
        cfg.host.sleep(1)
        assert scrape_user_blocked(cfg, "one", cfg.host.now()) is False
    charge_scrape_user(cfg, "one")
    assert set(_record(cfg, "one")) == {"day", "used", "last_request_at", "updated_at"}
    charge_scrape_user(cfg, "one", WebThrottled("please wait"))
    cfg.host.sleep(1800)
    assert scrape_user_blocked(cfg, "one", cfg.host.now()) is False


def test_the_login_that_waited_longest_goes_first(tmp_path):
    cfg = _cfg(tmp_path, "one", "two", "three")
    assert healthy_scrape_users(cfg, NOW) == ["one", "two", "three"]
    for login in ("two", "one"):
        charge_scrape_user(cfg, login)
        cfg.host.sleep(60)
    assert healthy_scrape_users(cfg, cfg.host.now()) == ["three", "two", "one"]
    charge_scrape_user(cfg, "three", WebThrottled("please wait"))
    assert healthy_scrape_users(cfg, cfg.host.now()) == ["two", "one"]


def test_the_doctor_hears_why_no_login_is_left_and_nothing_while_one_is(tmp_path):
    cfg = _cfg(tmp_path, "one", "two")
    assert read_active_cooldown(cfg, NOW) is None
    charge_scrape_user(cfg, "one", LoginRequired("web 200"))
    assert read_active_cooldown(cfg, NOW) is None
    for _ in range(SCRAPE_DAY_BUDGET):
        charge_scrape_user(cfg, "two")
    assert read_active_cooldown(cfg, NOW) == {"reason": "budget", "until": "2026-12-25T00:00:00+00:00"}
    charge_scrape_user(cfg, "two", LoginRequired("web 200"))
    assert read_active_cooldown(cfg, NOW) == {"reason": "auth_death", "until": None}
    assert read_active_cooldown(_cfg(tmp_path), NOW) is None  # no login is set up


@pytest.mark.parametrize("torn", ["not-json{{{", "[]", '{"accounts": []}'])
def test_a_torn_file_lets_nobody_through_and_stays_as_it_is(tmp_path, torn):
    cfg = _cfg(tmp_path, "one")
    _cooldown_path(cfg).parent.mkdir(parents=True)
    _cooldown_path(cfg).write_text(torn)
    for read in (healthy_scrape_users, read_active_cooldown):
        with pytest.raises(ControlFileError, match="hashtag_scrape_cooldown"):
            read(cfg, NOW)
    with pytest.raises(ControlFileError):
        charge_scrape_user(cfg, "one")
    assert _cooldown_path(cfg).read_text() == torn


def test_the_login_check_ends_the_wait_of_each_login_that_is_back(tmp_path):
    """After the operator logged in again. The day's count stays, and a login that is still out keeps its hold."""
    safari = Safari("one", "two", answers={})
    safari.windows["two"] = HOME + "accounts/login/"
    cfg = _cfg(tmp_path, "one", "two", safari=safari)
    for login in ("one", "two"):
        charge_scrape_user(cfg, login, LoginRequired("web 200"))
    cfg.host.sleep(timedelta(days=30).total_seconds())
    assert healthy_scrape_users(cfg, cfg.host.now()) == []  # no time ends it
    assert run_cli(cfg, "hashtags", "scrape-login") == 0
    assert healthy_scrape_users(cfg, cfg.host.now()) == ["one"]
    assert _record(cfg, "one")["used"] == 1 and _record(cfg, "two")["reason"] == "auth_death"
    said = {r["user"]: r for r in map(json.loads, cfg.log_path.read_text().splitlines())}
    assert said["one"]["outcome"] == "scrape_login_ok"
    assert said["two"]["outcome"] == "scrape_login_failed" and '"two" window' in said["two"]["reason"]


def test_the_login_check_fails_without_a_login(tmp_path):
    assert run_cli(_cfg(tmp_path), "hashtags", "scrape-login") == 2
    closed = Safari(answers={})
    closed.menu_refuses = "Not authorized to send Apple events to System Events. (-1743)"
    cfg = _cfg(tmp_path, "one", safari=closed)
    assert run_cli(cfg, "hashtags", "scrape-login") == 2
    assert "-1743" in cfg.log_path.read_text()
