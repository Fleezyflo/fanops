# tests/test_ledger_models_forward_compat.py — no model in models.py may set extra="forbid".
# Older code must load a newer ledger and drop the fields it doesn't know; "forbid" refuses the whole ledger.
from __future__ import annotations

import ast
from pathlib import Path

import pytest

_MODELS = Path(__file__).resolve().parents[1] / "src" / "fanops" / "models.py"


def _forbid_lines(source: str) -> list[int]:
    """Lines that set extra="forbid": a keyword (ConfigDict or class statement) or a model_config dict entry."""
    pairs: list[tuple[object, ast.expr]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.keyword):
            pairs.append((node.arg, node.value))
        elif isinstance(node, ast.Dict):
            pairs += [(getattr(k, "value", None), v) for k, v in zip(node.keys, node.values, strict=True)]
    return [v.lineno for name, v in pairs if name == "extra" and isinstance(v, ast.Constant) and v.value == "forbid"]


def test_no_ledger_model_forbids_unknown_fields():
    assert _forbid_lines(_MODELS.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "bad",
    [
        'class _Bad(BaseModel):\n    model_config = ConfigDict(extra="forbid")\n',
        'class _Bad(BaseModel):\n    model_config = {"extra": "forbid"}\n',
        'class _Bad(BaseModel, extra="forbid"):\n    pass\n',
    ],
)
def test_the_check_fires_on_a_model_that_forbids(bad):
    source = _MODELS.read_text(encoding="utf-8")
    assert len(_forbid_lines(f"{source}\n\n{bad}")) == 1
