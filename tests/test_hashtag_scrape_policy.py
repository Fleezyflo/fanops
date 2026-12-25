"""When an Instagram login may be asked: its count for the day, and its wait after a refusal."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from instagram_fakes import HOME, Safari

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.hashtag_scrape_policy import (
    _SCRAPE_DAY_BUDGET,
    _account_rec,
    _charge_scrape_user,
    _cooldown_path,
    _healthy_scrape_users,
    _load_cooldown_blob,
    _read_active_cooldown,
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
    return _account_rec(_load_cooldown_blob(cfg), login)


def test_each_refusal_in_a_row_waits_longer_and_an_answer_starts_over(tmp_path):
    cfg = _cfg(tmp_path, "one")
    for hours in (0.5, 1, 2, 6, 6):
        _charge_scrape_user(cfg, "one", WebThrottled("please wait"))
        assert scrape_user_blocked(cfg, "one", cfg.host.now()) is True
        cfg.host.sleep(hours * 3600 - 1)
        assert scrape_user_blocked(cfg, "one", cfg.host.now()) is True
        cfg.host.sleep(1)
        assert scrape_user_blocked(cfg, "one", cfg.host.now()) is False
    _charge_scrape_user(cfg, "one")
    assert set(_record(cfg, "one")) == {"day", "used", "last_request_at", "updated_at"}
    _charge_scrape_user(cfg, "one", WebThrottled("please wait"))
    cfg.host.sleep(1800)
    assert scrape_user_blocked(cfg, "one", cfg.host.now()) is False


def test_the_login_that_waited_longest_goes_first(tmp_path):
    cfg = _cfg(tmp_path, "one", "two", "three")
    assert _healthy_scrape_users(cfg, NOW) == ["one", "two", "three"]
    for login in ("two", "one"):
        _charge_scrape_user(cfg, login)
        cfg.host.sleep(60)
    assert _healthy_scrape_users(cfg, cfg.host.now()) == ["three", "two", "one"]
    _charge_scrape_user(cfg, "three", WebThrottled("please wait"))
    assert _healthy_scrape_users(cfg, cfg.host.now()) == ["two", "one"]


def test_the_doctor_hears_why_no_login_is_left_and_nothing_while_one_is(tmp_path):
    cfg = _cfg(tmp_path, "one", "two")
    assert _read_active_cooldown(cfg, NOW) is None
    _charge_scrape_user(cfg, "one", LoginRequired("web 200"))
    assert _read_active_cooldown(cfg, NOW) is None
    for _ in range(_SCRAPE_DAY_BUDGET):
        _charge_scrape_user(cfg, "two")
    assert _read_active_cooldown(cfg, NOW) == {"reason": "budget", "until": "2026-12-25T00:00:00+00:00"}
    _charge_scrape_user(cfg, "two", LoginRequired("web 200"))
    assert _read_active_cooldown(cfg, NOW) == {"reason": "auth_death", "until": None}
    assert _read_active_cooldown(_cfg(tmp_path), NOW) is None  # no login is set up


@pytest.mark.parametrize("torn", ["not-json{{{", "[]", '{"accounts": []}'])
def test_a_torn_file_lets_nobody_through_and_stays_as_it_is(tmp_path, torn):
    cfg = _cfg(tmp_path, "one")
    _cooldown_path(cfg).parent.mkdir(parents=True)
    _cooldown_path(cfg).write_text(torn)
    for read in (_healthy_scrape_users, _read_active_cooldown):
        with pytest.raises(ControlFileError, match="hashtag_scrape_cooldown"):
            read(cfg, NOW)
    with pytest.raises(ControlFileError):
        _charge_scrape_user(cfg, "one")
    assert _cooldown_path(cfg).read_text() == torn


def test_the_login_check_ends_the_wait_of_each_login_that_is_back(tmp_path):
    """After the operator logged in again. The day's count stays, and a login that is still out keeps its hold."""
    safari = Safari("one", "two", answers={})
    safari.windows["two"] = HOME + "accounts/login/"
    cfg = _cfg(tmp_path, "one", "two", safari=safari)
    for login in ("one", "two"):
        _charge_scrape_user(cfg, login, LoginRequired("web 200"))
    cfg.host.sleep(timedelta(days=30).total_seconds())
    assert _healthy_scrape_users(cfg, cfg.host.now()) == []  # no time ends it
    assert run_cli(cfg, "hashtags", "scrape-login") == 0
    assert _healthy_scrape_users(cfg, cfg.host.now()) == ["one"]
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
