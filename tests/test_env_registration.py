# tests/test_env_registration.py — MOL-782: the Settings field declaration is THE registration point.
#
# Adding one FANOPS_* bool used to mean editing nine hand-kept sites that each restated the name:
# settings._BOOL_ENV_FIELDS, config_introspect._STUDIO_SETTABLE, the list of names the tests cleared, and so on. Four of those are gone — each is now a projection of the `EnvVar`
# marker on the field. These tests hold that shut from both ends: a PLANTED registration must reach
# every projection, and REMOVING it must drop it from every projection (the negative control — without
# it a projection that returned "everything" would pass the positive half and prove nothing).
from __future__ import annotations

import pytest
from pydantic import ValidationError

from fanops import config_introspect
from fanops.settings import (
    STUDIO_SETTABLE,
    EnvVar,
    LiveSwitch,
    Settings,
    env_registry,
)

PLANTED = "FANOPS_PLANTED_FLAG"


class _WithPlanted(Settings):
    """The two-place cost, one place at a time: THIS is the whole `settings.py` edit a new flag needs
    (the other is its docs/CONFIG.md row, which no code reads). Everything asserted below follows."""

    FANOPS_PLANTED_FLAG: LiveSwitch = ""


class _PlantedUnmarked(Settings):
    """Negative control's control: a field declared with a BARE `str` carries no `EnvVar`, so it must
    land in NO projection. Without this, `bool_word=True` could be the accidental default and every
    positive assertion below would still pass."""

    FANOPS_UNMARKED_FIELD: str = ""


def _bools(model):
    return {n for n, m in env_registry(model).items() if m.bool_word}


def _studio(model):
    return {n for n, m in env_registry(model).items() if m.studio}


# ── the registration reaches every projection ──────────────────────────────────────────────────────
@pytest.mark.parametrize("project", [_bools, _studio], ids=["bool_env_fields", "studio_settable"])
def test_planted_registration_lands_in_every_projection(project):
    assert PLANTED in project(_WithPlanted)


@pytest.mark.parametrize("project", [_bools, _studio], ids=["bool_env_fields", "studio_settable"])
def test_negative_control_removing_the_registration_drops_it_everywhere(project):
    # `Settings` IS `_WithPlanted` minus the planted field — the removal, expressed as the parent class.
    assert PLANTED not in project(Settings)


@pytest.mark.parametrize("project", [_bools, _studio], ids=["bool_env_fields", "studio_settable"])
def test_an_unmarked_field_is_registered_by_nothing(project):
    assert "FANOPS_UNMARKED_FIELD" not in project(_PlantedUnmarked)


def test_a_planted_bool_is_validated_as_a_bool_word_with_no_validator_edit():
    """The bool-word check rides on the annotation, so registering the field IS registering the check."""
    assert _WithPlanted.model_validate({PLANTED: " YES "}).FANOPS_PLANTED_FLAG == "YES"
    with pytest.raises(ValidationError):
        _WithPlanted.model_validate({PLANTED: "maybe"})


def test_every_registered_setting_has_its_row(tmp_path):
    """`fanops config` and the Studio list a setting because its field exists, not because somebody added it there."""
    from fanops.config import Config

    rows = {r["name"]: r for r in config_introspect.config_rows(Config(tmp_path, env={"FANOPS_SMART_FRAMING": "0"}))}
    assert rows.keys() == Settings.model_fields.keys()
    row = rows["FANOPS_SMART_FRAMING"]
    assert (row["effective"], row["source"], row["studio"]) == (
        "0",
        "shell",
        "FANOPS_SMART_FRAMING" in _studio(Settings),
    )


def test_negative_control_the_config_surface_has_no_row_for_the_unregistered_name(tmp_path):
    """The same call UNPATCHED: with the planted field absent from `Settings` the row is gone. Without
    this, the clause above would equally pass a `config_rows` that emitted a row per setting it was given."""
    from fanops.config import Config

    assert not any(r["name"] == PLANTED for r in config_introspect.config_rows(Config(tmp_path, env={PLANTED: "1"})))


# ── each consumer IS the projection (not a copy that happens to agree today) ───────────────────────
def test_config_introspect_reads_the_derived_set_not_a_local_copy():
    assert config_introspect.STUDIO_SETTABLE is STUDIO_SETTABLE
    assert not hasattr(config_introspect, "_STUDIO_SETTABLE")


def test_config_rows_studio_column_is_the_derived_set(tmp_path):
    from fanops.config import Config

    rows = config_introspect.config_rows(Config(tmp_path))
    assert {r["name"] for r in rows if r["studio"]} == set(STUDIO_SETTABLE)


def test_the_marker_defaults_to_registering_nothing():
    """`EnvVar()` opts INTO nothing: a field that carries the marker but sets no facts is not a bool and not
    studio-settable. Widening is always an explicit act."""
    assert EnvVar() == EnvVar(bool_word=False, studio=False, kind="env")


def test_infra_keys_are_registered_bootstrap_or_process():
    reg = env_registry()
    assert reg["FANOPS_ROOT"].kind == "bootstrap"
    assert reg["FANOPS_STUDIO_GENERATION"].kind == "process"
    assert {"FANOPS_ROOT", "FANOPS_STUDIO_GENERATION"}.isdisjoint(STUDIO_SETTABLE)
