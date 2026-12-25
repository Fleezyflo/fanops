# tests/test_controlio.py — MOL-295: fail-LOUD load_validated for control files + atomic write helpers
import json
import stat

import pytest
from pydantic import BaseModel, Field

from fanops.controlio import write_json_atomic, write_text_atomic


class _TuningOverrides(BaseModel):
    offbrand_en: list[str] = Field(default_factory=list)
    offbrand_ar: list[str] = Field(default_factory=list)
    lift_weights: dict[str, float] = Field(default_factory=dict)


def test_write_json_atomic_writes_dict_and_list(tmp_path):
    p = tmp_path / "manifest.json"
    write_json_atomic(p, {"x": 1})
    assert json.loads(p.read_text()) == {"x": 1}
    write_json_atomic(tmp_path / "intaken.json", ["a", "b"])
    assert json.loads((tmp_path / "intaken.json").read_text()) == ["a", "b"]


def test_write_json_atomic_creates_parent_dir(tmp_path):
    target = tmp_path / "sub" / "manifest.json"
    write_json_atomic(target, {"x": 1})
    assert json.loads(target.read_text()) == {"x": 1}


@pytest.mark.parametrize("write", [write_json_atomic, write_text_atomic])
def test_a_full_write_or_the_old_file(tmp_path, write):
    """A folder that takes no file any more: the write says so, and what stood there still stands, alone."""
    (tmp_path / "accounts.json").write_text("before")
    tmp_path.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            write(tmp_path / "accounts.json", "after")
    finally:
        tmp_path.chmod(0o700)
    assert [(p.name, p.read_text()) for p in tmp_path.iterdir()] == [("accounts.json", "before")]


def test_write_text_atomic_writes_content_and_mode(tmp_path):
    p = tmp_path / "note.txt"
    write_text_atomic(p, "hello\n", mode=0o640)
    assert p.read_text() == "hello\n"
    assert stat.S_IMODE(p.stat().st_mode) == 0o640
