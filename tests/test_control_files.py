"""Every file of the control folder is read through a shape, and one that does not fit is refused by file and field."""

import json
from pathlib import Path

import pytest

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.controlio import read_json
from fanops.errors import ControlFileError
from fanops.hashtag_scrape_policy import read_logins
from fanops.hashtags import load_measurements
from fanops.health import _Snapshot
from fanops.llm import Breaker, breaker_path
from fanops.personas import Personas
from fanops.recaption import _Journal, journal_path
from fanops.retention import RULES
from fanops.source_tags_sidecar import load_catalog
from fanops.tag_activity import load_activity
from fanops.tag_line import load_relevance

# File -> (how it is read, a content with one wrong value, the field that is wrong). The functions that read the last three go
# on without the file, so here it is read with their shape.
FILES = {
    "accounts.json": (Accounts.load, {"accounts": 3}, "accounts"),
    "personas.json": (Personas.load, {"personas": 3}, "personas"),
    "hashtags.json": (load_measurements, {"#rap": {"measured_at": 3}}, "#rap.measured_at"),
    "tag_catalogue.json": (load_catalog, {"src_1": {"catalog": "#rap"}}, "src_1.catalog"),
    "clip_tag_relevance.json": (load_relevance, {"clip_1": {"tags": 3}}, "clip_1.tags"),
    "tag_activity.json": (load_activity, {"tiktok": {"#rap": {"views": "many"}}}, "tiktok.#rap.views"),
    ".hashtag_scrape_cooldown.json": (read_logins, {"accounts": {"a": {"used": "x"}}}, "accounts.a.used"),
    "deps_health.json": (
        lambda cfg: read_json(cfg.deps_health_path, _Snapshot),
        {"checked_at": "2026-01-05T12:00:00Z", "deps": [{"name": "zernio", "ok": True, "detail": ""}]},
        "deps.0.severity",
    ),
    "llm_breaker.json": (lambda cfg: read_json(breaker_path(cfg), Breaker), {"until": 3}, "until"),
    ".recaption_progress.json": (
        lambda cfg: read_json(journal_path(cfg), _Journal),
        {"done": [], "prior": {"clip_1": 3}, "notes": {}},
        "prior.clip_1",
    ),
}


def test_every_control_file_has_a_model(tmp_path):
    cfg = Config(tmp_path)
    cfg.control.mkdir(parents=True)
    kept = {Path(where).name for rule in RULES if rule.name == "control" for where in rule.where}
    assert {name for name in kept if name.endswith(".json")} == set(FILES)
    for name, (read, wrong, field) in FILES.items():
        (cfg.control / name).write_text(json.dumps(wrong))
        with pytest.raises(ControlFileError) as refused:
            read(cfg)
        assert name in str(refused.value)
        assert field in str(refused.value)
