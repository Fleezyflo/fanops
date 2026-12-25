"""FANOPS_RESPONDER, FANOPS_LLM_TRANSPORT and ANTHROPIC_API_KEY are deleted: nothing reads them, so a
leftover value in the environment is accepted and names no doctor row."""

import pytest

from fanops import doctor
from fanops.config import Config
from fanops.settings import Settings

_GONE = {"FANOPS_RESPONDER": "garbage", "FANOPS_LLM_TRANSPORT": "grok", "ANTHROPIC_API_KEY": "x"}


@pytest.fixture
def cfg(tmp_path):
    return Config(tmp_path, env=dict(_GONE))


def test_settings_accept_the_leftovers(cfg):
    assert not set(_GONE) & set(Settings.model_fields)
    assert cfg.settings == Config(cfg.root, env={}).settings


def test_doctor_has_no_row_for_the_leftovers(cfg):
    labels = [c["label"] for c in doctor.doctor_report(cfg)["checks"]]
    assert [lbl for lbl in labels if any(name in lbl for name in _GONE)] == []
