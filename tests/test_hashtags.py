"""The reader of the stored tag numbers."""

import json

import pytest

from fanops.errors import ControlFileError
from fanops.hashtags import METRIC_FIELD, load_measurements

# --- the measurement cache reader ---------------------------------------------------------------


def _rec(value, *, gid="id-x", at="2026-07-20T00:00:00+00:00", frm=None):
    r = {"graph_id": gid, METRIC_FIELD: value, "measured_at": at}
    if frm:
        r["from"] = frm
    return r


def test_load_measurements_absent_corrupt_and_mis_shaped(tmp_path):
    from fanops.config import Config

    cfg = Config(root=tmp_path)
    assert load_measurements(cfg) == {}  # absent -> {} (no cache yet)
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text("{ corrupt")
    with pytest.raises(ControlFileError):
        load_measurements(cfg)
    cfg.hashtags_path.write_text(json.dumps(["#a", "#b"]))
    with pytest.raises(ControlFileError):
        load_measurements(cfg)


def test_load_measurements_drops_half_records_and_the_legacy_shape(tmp_path):
    from fanops.config import Config

    cfg = Config(root=tmp_path)
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text(
        json.dumps(
            {
                "#Good": _rec(900.0, gid="id-good", frm={"#Anchor": "2"}),
                "#nogid": {METRIC_FIELD: 5.0, "measured_at": "2026-07-20T00:00:00+00:00"},
                "#nostamp": {"graph_id": "id-x", METRIC_FIELD: 5.0},
                "#legacy": {"graph_id": "id-l", "reach": 4200, "measured_at": "2026-07-20T00:00:00+00:00"},
                "#negative": _rec(-1.0),
            }
        )
    )
    m = load_measurements(cfg)
    assert set(m) == {"#good"}  # key normalized; every half-record dropped
    assert m["#good"][METRIC_FIELD] == 900.0
    assert m["#good"]["from"] == {"#anchor": 2}  # harvest attribution normalized + int-coerced
