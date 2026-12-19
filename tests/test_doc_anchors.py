"""STD-DOC-01 — a doc cites the symbol (`path.py::symbol`), never a line number.

A `file.py:<n>` anchor rots on the next edit to that file; the symbol does not. Scans the tracked
markdown that agents and the operator read: `docs/` (not the gitignored `docs/superpowers/`),
`AGENTS.md`, `README.md`, every `CLAUDE.md`, `.agents/`, `.cursor/`, `.claude/`, `.codex/`. Refuses:

- a line number, in each form these docs used: `file.py:<n>`, a linked `[file.py](…):<n>`, a bare
  backticked `:<n>` continuing an earlier citation, and `file.py L<n>`;
- a backticked `src/…py` / `fanops/…py` path that does not exist;
- a `path.py::symbol` whose path does not resolve to one tracked file, or whose file does not define
  the symbol (at module level, or as a member of a module-level class).
"""
from __future__ import annotations

import ast
import posixpath
import re
import subprocess
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SCOPE = ("docs/*.md", "AGENTS.md", "README.md", "*CLAUDE.md", ".agents/*.md", ".cursor/*.md", ".claude/*.md",
          ".codex/*.md")
_LINE_NUMBER = (
    re.compile(r"\b[\w/]+\.py:\d+"),
    re.compile(r"\.py\):\d+"),
    re.compile(r"`:\d+(?:[-–]\d+)?`"),
    re.compile(r"\.py`?\s+L\d+"),
)
_SRC_PATH = re.compile(r"`((?:src|fanops)/[^`\s]*?\.py)`")
_ANCHOR = re.compile(r"([\w./-]+\.py)::([A-Za-z_][\w.]*)")


def _git_ls(*specs: str) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z", "--", *specs], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout
    return [p for p in out.split("\0") if p]


@lru_cache(maxsize=None)
def _tracked_py() -> frozenset[str]:
    return frozenset(_git_ls("*.py"))


def _resolve(path: str, doc: str) -> str | None:
    """Repo path, then `fanops/…` under src/, then doc-relative, then src/fanops/…, then a unique suffix."""
    files = _tracked_py()
    for cand in (path, "src/" + path if path.startswith("fanops/") else None,
                 posixpath.normpath(posixpath.join(posixpath.dirname(doc), path)), "src/fanops/" + path):
        if cand in files:
            return cand
    hits = [f for f in files if f.endswith("/" + path)]
    return hits[0] if len(hits) == 1 else None


def _defined(body: list, name: str):
    for n in body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name:
            return n
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets):
            return n
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == name:
            return n
        if isinstance(n, (ast.If, ast.Try)):
            for block in (n.body, n.orelse, getattr(n, "finalbody", []), *(h.body for h in getattr(n, "handlers", []))):
                hit = _defined(block, name)
                if hit is not None:
                    return hit
    return None


@lru_cache(maxsize=None)
def _module_body(file: str) -> list:
    return ast.parse((ROOT / file).read_text()).body


def _defines(file: str, symbol: str) -> bool:
    body = _module_body(file)
    *outer, last = symbol.split(".")
    for part in outer:
        node = _defined(body, part)
        if not isinstance(node, ast.ClassDef):
            return False
        body = node.body
    return _defined(body, last) is not None


def doc_violations(doc: str, text: str) -> list[str]:
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        for rx in _LINE_NUMBER:
            out += [f"{doc}:{i}: line number {m.group(0)!r} — cite path.py::symbol" for m in rx.finditer(line)]
        for m in _SRC_PATH.finditer(line):
            p = m.group(1)
            if not (ROOT / (p if p.startswith("src/") else "src/" + p)).is_file():
                out.append(f"{doc}:{i}: {p} does not exist")
        for m in _ANCHOR.finditer(line):
            path, symbol = m.group(1), m.group(2).rstrip(".")
            file = _resolve(path, doc)
            if file is None:
                out.append(f"{doc}:{i}: {path} does not resolve to one tracked file")
            elif not _defines(file, symbol):
                out.append(f"{doc}:{i}: {file} does not define {symbol}")
    return out


def test_docs_cite_symbols_not_line_numbers():
    docs = [d for d in _git_ls(*_SCOPE) if not d.startswith("docs/superpowers/")]
    assert len(docs) > 40, docs                     # the scan reached the docs, not an empty checkout
    found = [v for d in docs for v in doc_violations(d, (ROOT / d).read_text())]
    assert not found, "\n".join(found)


def test_every_defect_shape_is_caught():
    doc = "docs/EXAMPLE.md"
    for bad in ("see `ledger.py:615`", "see [ledger.py](../src/fanops/ledger.py):615", "then `:615`",
                "see `ledger.py` L615", "see `src/fanops/no_such_module.py`", "see `ledger.py::no_such_symbol`",
                "see `crosspost.py::Ledger.approve_post`", "see `no_such_module.py::advance`"):
        assert doc_violations(doc, bad), bad


def test_a_true_symbol_anchor_passes():
    doc = "docs/EXAMPLE.md"
    for good in ("see `ledger.py::Ledger.approve_post`", "see `src/fanops/pipeline.py::advance`",
                 "see `fanops/moments.py::_MAX_OVERLAP_FRAC`", "see [`post/run.py::publish_due`](../src/fanops/post/run.py)",
                 "see `tests/test_lever_docs.py::test_threshold_docs_matches_committed`"):
        assert doc_violations(doc, good) == [], good
