"""Every setting is declared once, in `Settings`: what it takes, what it is when nobody sets it, and what it does."""

import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from fanops.commands.run import _tick
from fanops.config import Config
from fanops.config_introspect import settings_table
from fanops.errors import ControlFileError
from fanops.settings import KEYCHAIN, SECRETS, Settings
from scripts.system_map import build
from tests.conftest import doctor_report, run_cli
from tests.fakes import FakeHost

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def mapped():
    """What the map of this repository found out about each name in the environment."""
    return {e.name: e.facts for e in build(ROOT).elements.values() if e.kind == "toggle"}


def test_every_name_the_code_reads_is_declared(mapped):
    assert [name for name, facts in mapped.items() if not facts["declared"]] == []


def test_every_declared_name_is_read(mapped):
    unread = {name for name, facts in mapped.items() if not facts["read"]}
    assert unread == {"CLAUDE_CODE_OAUTH_TOKEN"}  # claude reads it, not we


def test_the_document_holds_the_table():
    said = (ROOT / "docs/CONFIG.md").read_text()
    assert settings_table() in said, "put what `fanops config --table` prints into docs/CONFIG.md"
    assert all(field.description for field in Settings.model_fields.values())


def _outcomes(cfg, stage):
    lines = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    return [line for line in lines if line["stage"] == stage]


def test_an_unknown_name_is_reported(tmp_path):
    """Once per start and whenever the names change, not in every turn; never with what stands behind them."""
    file = tmp_path / ".env"
    file.write_text("FANOPS_LIVE=0\nPOSTIZ_URL=https://old\nFANOPS_CORPUS_TARGET=80\n")
    cfg = Config(tmp_path, host=FakeHost())
    for _ in range(2):
        cfg.read_env_file()
        _tick(cfg)
    file.write_text("FANOPS_CORPUS_TARGET=80\n")
    cfg.read_env_file()
    _tick(cfg)
    file.write_text("")
    cfg.read_env_file()
    _tick(cfg)
    said = _outcomes(cfg, "config")
    assert [(r["outcome"], r["names"]) for r in said] == [
        ("unknown", "FANOPS_CORPUS_TARGET, POSTIZ_URL"),
        ("unknown", "FANOPS_CORPUS_TARGET"),
    ]
    assert "https://old" not in cfg.log_path.read_text()


# ---- what a value may be ----


@pytest.mark.parametrize(
    ("name", "said", "read"),
    [
        *(("FANOPS_LIVE", word, True) for word in ("1", "true", "YES", " on ")),
        *(("FANOPS_ISOLATE_VOCALS", word, False) for word in ("0", "false", "No", "off\n")),
        ("FANOPS_ISOLATE_VOCALS", "   ", True),  # a name with nothing behind it is not set
        ("FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY", "0", 0),
        ("FANOPS_OPERATOR_TZ", "America/New_York", ZoneInfo("America/New_York")),
        ("FANOPS_HASHTAG_SCRAPE_DELAY", " 1.5, 4", (1.5, 4.0)),
        ("FANOPS_HASHTAG_SCRAPE_DELAY", "0", (0.0, 0.0)),
        ("FANOPS_IG_SCRAPE_USER", " one,two , ", ("one", "two")),
        ("ZERNIO_API_KEY", "  abc123\n", "abc123"),
        ("ZERNIO_API_URL", "https://eu.zernio.com/v2/", "https://eu.zernio.com/v2"),
        ("FANOPS_LLM_MODEL", "claude-opus-5-5", "claude-opus-5-5"),
    ],
)
def test_a_value_is_read(tmp_path, name, said, read):
    assert getattr(Config(tmp_path, env={name: said}).settings, name) == read


@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("FANOPS_LIVE", "ture"),
        ("FANOPS_AUTO_ADOPT", "2"),
        ("FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY", "3O"),
        ("FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY", "-1"),
        ("FANOPS_UPLOAD_MAX_MB", "0"),
        ("FANOPS_OPERATOR_TZ", "New York"),
        ("FANOPS_HASHTAG_SCRAPE_DELAY", "5,2"),
        ("FANOPS_HASHTAG_SCRAPE_DELAY", "-1,3"),
        ("FANOPS_HASHTAG_SCRAPE_DELAY", "a while"),
        ("FANOPS_LLM_MODEL", "grok-4.7"),
    ],
)
def test_a_value_that_does_not_fit_is_refused_by_name(tmp_path, name, said):
    """The default does not take its place: a wrong word would go unseen."""
    cfg = Config(tmp_path, env={name: said, "FANOPS_ARTIST_NAME": "x"})
    with pytest.raises(ControlFileError, match=f"^settings invalid: {name}: "):
        _ = cfg.settings
    cfg.env[name] = ""
    assert cfg.settings.FANOPS_ARTIST_NAME == "x"


def test_a_refused_setting_stops_the_pass_and_is_the_doctors_whole_report(tmp_path, capsys):
    (tmp_path / ".env").write_text("FANOPS_LIVE=ture\n")
    cfg = Config(tmp_path, host=FakeHost())
    cfg.read_env_file()
    _tick(cfg)
    failed = {r["unit_id"]: r["err"] for r in _outcomes(cfg, "step") if r["outcome"] == "failed"}
    assert "settings invalid: FANOPS_LIVE: " in failed["pass"]
    assert run_cli(cfg, "run") == 2 and "settings invalid: FANOPS_LIVE: " in capsys.readouterr().err
    (row,) = doctor_report(cfg)["checks"]
    assert row["severity"] == "fail" and "FANOPS_LIVE" in row["hint"] and str(tmp_path / ".env") in row["hint"]


# ---- the keys ----


@pytest.mark.parametrize("name", KEYCHAIN)
def test_a_key_comes_from_the_keychain_before_the_file(tmp_path, name):
    cfg = Config(tmp_path, env={name: "of the file"}, host=FakeHost())
    assert getattr(cfg.settings, name) == "of the file"
    cfg.host.set_secret(name, "of the keychain")
    cfg.read_env_file()  # as the pump does before every turn: the Studio may have stored it
    assert getattr(cfg.settings, name) == "of the keychain"


def test_every_key_is_marked_as_a_secret():
    named = {n for n in Settings.model_fields if n.endswith(("_KEY", "_TOKEN", "_SECRET", "_DSN"))}
    assert named | {"YOUTUBE_CLIENT_ID"} == SECRETS.keys()  # the client's id stands with its secret in the keychain
