"""`fanops config`: every setting with its value and who set it."""

from fanops.config import Config
from fanops.config_introspect import config_rows
from fanops.settings import SECRETS, Settings
from tests.conftest import run_cli
from tests.fakes import FakeHost


def _rows(cfg):
    return {row.name: (row.value, row.source) for row in config_rows(cfg)}


def test_a_value_says_who_set_it(tmp_path):
    """`.env` is read over what the process was started with."""
    (tmp_path / ".env").write_text("FANOPS_LLM_MODEL=opus\nFANOPS_SMART_FRAMING=0\nFANOPS_IG_SCRAPE_USER=one, two\n")
    cfg = Config(tmp_path, env={"FANOPS_LLM_MODEL": "sonnet", "FANOPS_ARTIST_NAME": "A"})
    cfg.read_env_file()
    rows = _rows(cfg)
    assert rows.keys() == Settings.model_fields.keys()
    assert rows["FANOPS_LLM_MODEL"] == ("opus", ".env")
    assert rows["FANOPS_SMART_FRAMING"] == ("off", ".env")
    assert rows["FANOPS_IG_SCRAPE_USER"] == ("one,two", ".env")
    assert rows["FANOPS_ARTIST_NAME"] == ("A", "environment")
    assert rows["FANOPS_HASHTAG_SCRAPE_DELAY"] == ("1,3", "default")
    assert rows["META_IG_USER_ID"] == ("(none)", "default")


def test_a_secret_is_never_shown(tmp_path, capsys):
    cfg = Config(tmp_path, env={**dict.fromkeys(SECRETS, "LEAK"), "FANOPS_IG_SCRAPE_PASSWORD": "LEAK"}, host=FakeHost())
    assert run_cli(cfg, "config") == 0
    said = capsys.readouterr().out
    assert "LEAK" not in said and said.count("(set)") == len(SECRETS)


def test_a_key_in_the_keychain_says_so_whatever_the_file_holds(tmp_path):
    (tmp_path / ".env").write_text("ZERNIO_API_KEY=stale\n")
    cfg = Config(
        tmp_path, env={"ZERNIO_API_KEY": "stale"}, host=FakeHost(secrets={"ZERNIO_API_KEY": "of the keychain"})
    )
    cfg.read_env_file()
    assert _rows(cfg)["ZERNIO_API_KEY"] == ("(set)", "keychain")


def test_a_refused_value_comes_first_and_does_not_hide_the_rest(tmp_path, capsys):
    bad = {
        "FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY": "x",
        "FANOPS_LIVE": "perhaps",
        "FANOPS_HASHTAG_SCRAPE_DELAY": "5,2",
    }
    cfg = Config(tmp_path, env={**bad, "FANOPS_LLM_MODEL": "opus"})
    rows = config_rows(cfg)
    assert len(rows) == len(Settings.model_fields) and {row.name for row in rows[:3]} == bad.keys()
    assert [row.value.startswith("refused: ") for row in rows] == [True] * 3 + [False] * (len(rows) - 3)
    assert _rows(cfg)["FANOPS_LLM_MODEL"] == ("opus", "environment")
    assert run_cli(cfg, "config") == 1 and "refused: " in capsys.readouterr().out
