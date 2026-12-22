"""FANOPS_RESPONDER, FANOPS_LLM_TRANSPORT and ANTHROPIC_API_KEY are deleted: nothing reads them, so a
leftover value in the environment is accepted, names no doctor row, and refuses nothing."""

import pytest

from fanops import doctor
from fanops.cli import _check_preflight
from fanops.config import Config
from fanops.settings import Settings

_GONE = {"FANOPS_RESPONDER": "garbage", "FANOPS_LLM_TRANSPORT": "grok", "ANTHROPIC_API_KEY": "x"}


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name, value in _GONE.items():
        monkeypatch.setenv(name, value)
    return Config(root=tmp_path)


def test_settings_accept_the_leftovers(cfg):
    assert not set(_GONE) & set(Settings.model_fields)
    Settings()
    Settings.strict_validate()


def test_doctor_has_no_row_for_the_leftovers(cfg):
    labels = [c["label"] for c in doctor.doctor_report(cfg)["checks"]]
    assert [lbl for lbl in labels if any(name in lbl for name in _GONE)] == []


def test_preflight_does_not_refuse_the_leftovers(cfg, capsys):
    assert _check_preflight(cfg) == 0
    assert "refusing to run" not in capsys.readouterr().err
