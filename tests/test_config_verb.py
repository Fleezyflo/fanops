"""MOL-294: fanops config introspection verb."""

from fanops.config import Config
from fanops.config_introspect import config_rows, format_config_report
from fanops.settings import Settings
from tests.conftest import run_cli
from tests.fakes import FakeHost


def test_config_rows_from_settings_model_fields(tmp_path):
    (tmp_path / ".env").write_text("FANOPS_LLM_MODEL=opus\n")
    cfg = Config(root=tmp_path)
    rows = config_rows(cfg)
    names = {r["name"] for r in rows}
    assert "FANOPS_LLM_MODEL" in names
    assert "ZERNIO_API_KEY" in names
    assert len(rows) == len(Settings.model_fields)


def test_a_value_from_the_file_says_so(tmp_path):
    """`.env` is read over what the shell set, and the key that the Studio's launchd job carries is nobody's setting."""
    (tmp_path / ".env").write_text("FANOPS_LLM_MODEL=opus\nFANOPS_SMART_FRAMING=0\n")
    shell = {"FANOPS_LLM_MODEL": "sonnet", "FANOPS_ARTIST_NAME": "A", "FANOPS_STUDIO_GENERATION": "g"}
    cfg = Config(tmp_path, env=shell)
    cfg.read_env_file()
    rows = {r["name"]: (r["effective"], r["source"]) for r in config_rows(cfg)}
    assert rows["FANOPS_LLM_MODEL"] == ("opus", ".env")
    assert rows["FANOPS_SMART_FRAMING"] == ("0", ".env")
    assert rows["FANOPS_ARTIST_NAME"] == ("A", "shell")
    assert rows["FANOPS_STUDIO_GENERATION"] == ("g", "plist")
    assert rows["FANOPS_UPLOAD_MAX_MB"] == ("2048", "default")


def test_one_bad_value_does_not_hide_the_rest(tmp_path):
    bad = {
        "FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY": "x",
        "FANOPS_LIVE": "perhaps",
        "FANOPS_HASHTAG_SCRAPE_DELAY": "5,2",
    }
    rows = config_rows(Config(tmp_path, env={**bad, "FANOPS_LLM_MODEL": "opus"}))
    assert len(rows) == len(Settings.model_fields)
    assert {r["name"] for r in rows[:3]} == bad.keys()
    assert [r["effective"].startswith("invalid: ") for r in rows] == [True] * 3 + [False] * (len(rows) - 3)
    assert next(r for r in rows if r["name"] == "FANOPS_LLM_MODEL")["effective"] == "opus"


def test_config_row_shows_env_source_and_masks_secret(tmp_path):
    cfg = Config(root=tmp_path, env={"ZERNIO_API_KEY": "sekret"})
    row = next(r for r in config_rows(cfg) if r["name"] == "ZERNIO_API_KEY")
    assert row["source"] == "shell"
    assert row["effective"] == "(set)"
    assert row["studio"] is True


def test_config_row_studio_settable_flag(tmp_path):
    cfg = Config(root=tmp_path)
    font = next(r for r in config_rows(cfg) if r["name"] == "FANOPS_SUBTITLE_FONT")
    assert font["studio"] is False


def test_format_config_report_header(tmp_path):
    out = format_config_report(Config(root=tmp_path))
    lines = out.splitlines()
    assert lines[0] == "fanops config"
    assert "STUDIO" in lines[1]
    assert "DEPRECATED" not in lines[1]


def test_config_row_shows_keychain_source_for_keyring_secret(tmp_path):
    cfg = Config(root=tmp_path, host=FakeHost(secrets={"ZERNIO_API_KEY": "from-keyring"}))
    row = next(r for r in config_rows(cfg) if r["name"] == "ZERNIO_API_KEY")
    assert row["source"] == "keychain"


def test_config_keychain_source_wins_over_stale_dotenv_plaintext(tmp_path):
    (tmp_path / ".env").write_text("ZERNIO_API_KEY=stale-plaintext\n")
    cfg = Config(root=tmp_path, host=FakeHost(secrets={"ZERNIO_API_KEY": "from-keyring"}))
    row = next(r for r in config_rows(cfg) if r["name"] == "ZERNIO_API_KEY")
    assert row["source"] == "keychain"


def test_config_validation_error_returns_1(tmp_path, capsys):
    """An invalid setting is a row of the table, and the command exits 1."""
    rc = run_cli(Config(tmp_path, env={"FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY": "x"}), "config")
    assert rc == 1
    out = capsys.readouterr().out
    assert "FANOPS_MAX_POSTS_PER_ACCOUNT_PER_DAY" in out
    assert "invalid" in out.lower() or "int" in out.lower()


def test_config_keychain_source_wins_over_the_environment(tmp_path):
    host = FakeHost(secrets={"ZERNIO_API_KEY": "from-keyring"})
    cfg = Config(root=tmp_path, env={"ZERNIO_API_KEY": "stale-shell"}, host=host)
    row = next(r for r in config_rows(cfg) if r["name"] == "ZERNIO_API_KEY")
    assert row["source"] == "keychain"


def test_config_row_infra_keys_non_studio_with_kind(tmp_path):
    rows = {r["name"]: r for r in config_rows(Config(root=tmp_path))}
    assert rows["FANOPS_ROOT"]["kind"] == "bootstrap" and rows["FANOPS_ROOT"]["studio"] is False
    assert rows["FANOPS_STUDIO_GENERATION"]["kind"] == "process" and rows["FANOPS_STUDIO_GENERATION"]["studio"] is False


def test_format_config_report_never_shows_a_leftover_ig_scrape_password(tmp_path):
    """Instagram measurement is each account's Safari profile; FanOps reads no scrape password. A
    FANOPS_IG_SCRAPE_PASSWORD still in an operator's .env is not a Settings row and never reaches the report."""
    marker = "marker-ig-scrape-absent-from-report"
    cfg = Config(
        root=tmp_path,
        env={
            "FANOPS_IG_SCRAPE_PASSWORD": marker,
            "FANOPS_IG_SCRAPE_PASSWORD_PERCA_LATE": marker,
            "FANOPS_IG_SCRAPE_USER": "visible-scrape-user",
        },
    )
    assert not [r for r in config_rows(cfg) if r["name"].startswith("FANOPS_IG_SCRAPE_PASSWORD")]
    report = format_config_report(cfg)
    assert marker not in report
    assert "visible-scrape-user" in report
