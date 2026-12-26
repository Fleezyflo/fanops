# tests/test_config.py
import logging
import os
import subprocess
import sys

import pytest

from fanops.accounts import effective_publish_mode, is_live_backend
from fanops.config import Config
from tests.fakes import FakeHost


def test_llm_model_per_gate_defaults(tmp_path):
    """An alias, which claude takes for its current model, so no retired id is asked for. A question without a kind is the tag
    nominator's or the relevance judge's."""
    c = Config(root=tmp_path)
    assert [c.llm_model_for(k) for k in ("moments", "moment_hooks", "", "captions")] == [
        "opus",
        "opus",
        "opus",
        "sonnet",
    ]


@pytest.mark.parametrize("pin", ["opus", "sonnet", "haiku", "claude-opus-5-5"])
def test_llm_model_claude_override_forces_all_gates(tmp_path, pin):
    c = Config(root=tmp_path, env={"FANOPS_LLM_MODEL": pin})
    assert c.llm_model_for("moments") == pin and c.llm_model_for("captions") == pin


def test_dirs(tmp_path):
    c = Config(root=tmp_path)
    assert c.inbox == tmp_path / "MohFlow-FanOps" / "01_inbox"
    assert c.agent_io == tmp_path / "MohFlow-FanOps" / "04_agent_io"
    assert c.ledger_path == tmp_path / "MohFlow-FanOps" / "00_control" / "ledger.sqlite"
    assert c.reports == tmp_path / "MohFlow-FanOps" / "07_reports"


def test_is_live_backend_logs_when_registry_unreadable(tmp_path, caplog):
    # A TORN accounts.json once froze the learn and reconcile passes with NO signal: the operator saw learning
    # frozen and no reason. It is still not live, and the log says WHY.
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"})
    cfg.accounts_path.parent.mkdir(parents=True)
    cfg.accounts_path.write_text("{")
    with caplog.at_level(logging.WARNING):
        assert is_live_backend(cfg) is False
    assert any("account" in r.getMessage().lower() for r in caplog.records)


def test_effective_publish_mode_logs_on_accounts_error(tmp_path, caplog):
    # Accounts read failure → 'unknown' (never confident 'live').
    cfg = Config(root=tmp_path, env={"FANOPS_LIVE": "1"})
    cfg.accounts_path.parent.mkdir(parents=True)
    cfg.accounts_path.write_text("{")
    with caplog.at_level(logging.WARNING):
        mode = effective_publish_mode(cfg)
    assert mode == "unknown"
    assert any("account" in r.getMessage().lower() for r in caplog.records)


def test_asr_model_for_scales_with_source_duration(tmp_path):
    # MOL-481: timeout-aware selection — short sources upgrade to large-v3 when RTF fits; long sources
    # step down past medium when duration*RTF would blow the whisper timeout budget on CPU.
    cfg = Config(root=tmp_path)
    assert cfg.asr_model_for(60) == "large-v3"  # 1-min source -> accuracy is free
    assert cfg.asr_model_for(3600) == "small"  # 1-hour source -> medium too slow on CPU
    assert cfg.asr_model_for(None) == "small"  # unknown duration -> conservative fit


def test_asr_model_for_no_medium_inversion_on_long_cpu(tmp_path):
    # Incident regression: medium @ RTF~1.6 cannot finish a 30min source within the 1.5x timeout.
    cfg = Config(root=tmp_path)
    for dur in (1801, 2000, 2700):
        assert cfg.asr_model_for(float(dur)) != "medium"


def test_asr_model_for_prefers_large_v3_whenever_it_fits(tmp_path):
    # Subtitle-garbage incident (2026-07-12): the old fixed 300s gate stranded every real source
    # (all >5min) on medium — the proven EN+AR winner (large-v3) was unreachable by construction.
    # The chain now always STARTS at large-v3; only the timeout budget steps it down.
    cfg = Config(root=tmp_path)
    assert cfg.asr_model_for(600.0) == "large-v3"  # 10-min source: 600*2.5 fits the 2640s budget
    assert cfg.asr_model_for(1589.0) == "medium"  # 26.5-min: large-v3 blows the budget -> medium


def test_asr_model_for_downgrades_on_timeout_attempts(tmp_path):
    cfg = Config(root=tmp_path)
    base = cfg.asr_model_for(3600.0)
    assert cfg.asr_model_for(3600.0, timeout_attempts=1) != base
    assert cfg.asr_model_for(3600.0, timeout_attempts=2) == "base"


def test_the_env_file_is_read_when_told_and_stands_over_the_process(tmp_path):
    process = {"FANOPS_ARTIST_NAME": "of the process"}
    file = tmp_path / ".env"
    file.write_text("FANOPS_ARTIST_NAME=of the file\nEMPTY\n")
    cfg = Config(tmp_path, env=process)
    assert cfg.settings.FANOPS_ARTIST_NAME == "of the process"
    cfg.read_env_file()
    assert cfg.settings.FANOPS_ARTIST_NAME == "of the file" and "EMPTY" not in cfg.env
    file.write_text("FANOPS_ARTIST_NAME=changed\n")
    cfg.read_env_file()
    assert (cfg.settings.FANOPS_ARTIST_NAME, process["FANOPS_ARTIST_NAME"]) == ("changed", "of the process")
    file.write_text("")
    cfg.read_env_file()
    assert cfg.settings.FANOPS_ARTIST_NAME == "of the process"  # a line that is taken out counts no longer


def _start(folder, *argv, **env):
    """`fanops <argv>` as a process of its own, started in `folder`."""
    code = "import sys; from fanops.cli import main; sys.exit(main(sys.argv[1:]))"
    said = subprocess.run([sys.executable, "-c", code, *argv], cwd=folder, env=env, capture_output=True, text=True)
    return said.returncode, said.stdout + said.stderr


def test_a_start_in_an_empty_folder_is_refused(tmp_path):
    code, said = _start(tmp_path, "status", HOME=str(tmp_path))
    assert code == 2 and f"no FanOps data in {tmp_path.resolve()}" in said
    assert list(tmp_path.iterdir()) == []


def test_a_start_finds_its_folder(tmp_path):
    """In the folder it was started in, or under the name FANOPS_ROOT gives, which may begin with a tilde."""
    root = tmp_path / "data"
    Config(root).control.mkdir(parents=True)
    for folder, env in ((root, {}), (tmp_path, {"FANOPS_ROOT": "~/data"})):
        code, said = _start(folder, "status", HOME=str(tmp_path), **env)
        assert code == 0, said
    assert [p.name for p in tmp_path.iterdir()] == ["data"]


def test_two_configs_do_not_see_each_others_settings(tmp_path):
    a = Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0", "FANOPS_LLM_MODEL": "haiku", "FANOPS_UPLOAD_MAX_MB": "7"})
    b = Config(tmp_path, env={})
    assert (a.settings.FANOPS_SMART_FRAMING, a.llm_model_for("moments")) == (False, "haiku")
    assert (b.settings.FANOPS_SMART_FRAMING, b.llm_model_for("moments")) == (True, "opus")
    assert (a.settings.FANOPS_UPLOAD_MAX_MB, b.settings.FANOPS_UPLOAD_MAX_MB) == (7, 2048)
    assert "PATH" in os.environ and "PATH" not in a.env  # nor what the process was started with


def test_a_setting_written_later_is_seen(tmp_path):
    """Go-Live writes a switch while the Studio runs."""
    cfg = Config(tmp_path)
    assert cfg.settings.FANOPS_LIVE is False
    cfg.env["FANOPS_LIVE"] = "1"
    assert cfg.settings.FANOPS_LIVE is True


def test_config_carries_the_host_it_is_given(tmp_path):
    from fanops.host import Host

    host = FakeHost()
    assert Config(tmp_path, host=host).host is host
    assert type(Config(tmp_path).host) is Host
