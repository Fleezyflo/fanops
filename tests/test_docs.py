"""What the documents say of the code is looked up in the map of the code. The records in docs/design are of their day."""

import re
import subprocess
from pathlib import Path

import pytest

from scripts import system_map

ROOT = Path(__file__).resolve().parent.parent
FILE = r"[\w.-]+\.(?:py|md|json|ya?ml|toml|html|css|js|sh|sqlite|log|lock)\b"


def _listed(*patterns):
    listed = ["git", "-C", str(ROOT), "ls-files", *patterns]
    return subprocess.run(listed, capture_output=True, text=True, check=True).stdout.splitlines()


DOCS = _listed("README.md", "AGENTS.md", "*CLAUDE.md", "docs/*.md", ".claude/skills/*.md", ":!docs/design")


@pytest.fixture(scope="module")
def code():
    return system_map.build(ROOT)


def _symbols(spans, code):
    """`file.py::symbol`; `module.symbol` of a module in src; and `Class.member`, which its class has to write."""
    names = {(e.file, e.name) for e in code.elements.values()}
    modules = {e.file for e in code.elements.values() if e.kind == "module" and e.file.startswith("src/")}
    classes = {e.name: e.source for e in code.elements.values() if e.id.startswith("class:fanops.")}
    for span in spans:
        for path, symbol in re.findall(r"([\w/.-]+\.py)::([\w.]+)", span):
            if not any(f.endswith(path) and (n == symbol or n.endswith(f".{symbol}")) for f, n in names):
                yield f"{path}::{symbol}"
        called = re.match(r"(\w+)\.(\w+)(?:\(.*\))?$", span)
        homes = {f for f in modules if called and Path(f).stem == called[1]}
        if called and homes and not re.fullmatch(FILE, span) and not any((f, called[2]) in names for f in homes):
            yield span
        if called and called[1] in classes and not re.search(rf"\b{called[2]}\b", classes[called[1]]):
            yield span


def _files(doc, text, spans, code):
    """A path in the repository, beside the document, in the package or in the data folder; and what a link leads to."""
    files, beside = set(_listed()), (ROOT / doc).parent
    for path in {p for span in spans for p in re.findall(rf"(?<![\w/.<~$*{{])(?:[\w.-]+/)+{FILE}", span)}:
        near = {path, f"src/fanops/{path}", str((beside / path).resolve().relative_to(ROOT))}
        if not near & files and f"store:{path}" not in code.elements:
            yield path
    yield from (t for t in re.findall(r"\]\(([^)#\s:]+)[)#]", text) if not (beside / t).exists())


def _commands_and_settings(code_in_doc, code):
    commands = {e.name for e in code.elements.values() if e.kind == "cli command"}
    settings = {e.name for e in code.elements.values() if e.kind == "toggle"} | {"FANOPS_REQUIRE_E2E"}  # of the tests
    for words in re.findall(r"(?<![\w/.-])fanops ((?:[a-z][a-z-]*\b ?)+)", code_in_doc):
        first = words.split()
        if first[0] not in commands and " ".join(first[:2]) not in commands:
            yield f"fanops {words.strip()}"
    yield from set(re.findall(r"\bFANOPS_[A-Z_]+\b", code_in_doc)) - settings


@pytest.mark.parametrize("doc", DOCS)
def test_every_name_in_the_docs_exists(doc, code):
    text = (ROOT / doc).read_text(encoding="utf-8")
    blocks = re.findall(r"```.*?```", text, flags=re.S)
    spans = re.findall(r"`([^`\n]+)`", re.sub(r"```.*?```", "", text, flags=re.S))
    found = [*_symbols(spans, code), *_files(doc, text, spans, code)]
    assert [*found, *_commands_and_settings("\n".join([*spans, *blocks]), code)] == []


def test_the_module_glob_finds_every_module(code):
    """The command that src/fanops/CLAUDE.md gives for the list of modules."""
    glob = re.search(r"git ls-files '(\S+)'", (ROOT / "src/fanops/CLAUDE.md").read_text(encoding="utf-8"))
    modules = {e.file for e in code.elements.values() if e.kind == "module" and e.file.startswith("src/fanops/")}
    assert glob and set(_listed(glob[1])) == modules
