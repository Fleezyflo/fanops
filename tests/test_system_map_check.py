"""`python -m scripts.system_map --check`: each thing it refuses, on a package that has exactly this fault."""

import json
import subprocess

import pytest

from scripts import system_map

PROJECT = '[project]\nname = "small"\n\n[project.scripts]\nsmall = "small:main"\n'
CODE = '''"""One command."""

import argparse


def cmd_go(args):
    """Go."""


def main(argv=None):
    """Read the command line and call the command."""
    parser = argparse.ArgumentParser(prog="small")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("go", help="go")
    args = parser.parse_args(argv)
    if args.cmd == "go":
        cmd_go(args)
'''


class Small:
    """A repository in which every element has a true entry."""

    def __init__(self, root):
        self.root, self.table = root, root / "entries.json"
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        self.write("pyproject.toml", PROJECT)
        self.write("src/small.py", CODE)
        self.enter()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        subprocess.run(["git", "-C", str(self.root), "add", "--", name], check=True)

    def add_to_go(self, more):
        self.write("src/small.py", CODE.replace('    """Go."""\n', f'    """Go."""\n{more}'))

    def enter(self):
        texts = {"stage": "studio", "meant": "manual", "works": "w", "used": "u", "result": "r", "useful": "Yes."}
        built = system_map.build(self.root)
        self.table.write_text(json.dumps({e.id: {"hash": e.hash, **texts} for e in built.assessed()}))

    def change(self, eid, **fields):
        table = json.loads(self.table.read_text())
        table[eid] = {**table.get(eid, {}), **fields}
        self.table.write_text(json.dumps(table))

    def run(self, *args):
        return system_map.main(["--root", str(self.root), "--assessments", str(self.table), *args])


@pytest.fixture
def small(tmp_path):
    return Small(tmp_path)


def test_a_package_without_a_fault_passes(small, capsys):
    assert small.run("--check") == 0
    assert "0 refused" in capsys.readouterr().out


def _no_entry(small):
    table = json.loads(small.table.read_text())
    del table["cli:go"]
    small.table.write_text(json.dumps(table))


def _a_lead(small):
    small.add_to_go("\n\ndef forgotten():\n    pass\n")
    small.enter()


def _a_patch(small):
    small.write("tests/test_go.py", "def test_go(monkeypatch):\n    monkeypatch.setattr('small.main', None)\n")
    small.enter()


def _a_call_nobody_follows(small):
    small.add_to_go("    args.who.go()\n    who = input\n    who().go.on()\n    [print][0].now()\n    args()\n")
    small.enter()


@pytest.mark.parametrize(
    ("fault", "said"),
    [
        pytest.param(_no_entry, "cli:go: it has no entry", id="an element without an entry"),
        pytest.param(
            lambda s: s.add_to_go("    print(args)\n"),
            "cli:go: its entry is older than its code",
            id="an entry of older code",
        ),
        pytest.param(
            lambda s: s.change("cli:gone", useful="Yes."), "cli:gone: an entry of nothing", id="an entry of nothing"
        ),
        pytest.param(_a_lead, "function:small.forgotten: nothing reaches it", id="a lead"),
        pytest.param(_a_patch, "test:tests.test_go.test_go: it replaces function:small.main", id="a patch"),
        pytest.param(
            _a_call_nobody_follows,
            "function:small.cmd_go: its call of args is not followed",
            id="a call that is not followed",
        ),
        pytest.param(
            lambda s: s.write("tool.rb", "puts 1\n"), "file:tool.rb: code that the map does not read", id="no verdict"
        ),
        pytest.param(
            lambda s: s.change("cli:go", useful="Partly. It walks."), "cli:go: its verdict is not Yes", id="not a Yes"
        ),
        pytest.param(lambda s: s.change("cli:go", used=""), "cli:go: its entry has no used", id="half an entry"),
        pytest.param(
            lambda s: s.change("cli:go", meant=""), "cli:go: its entry has no meant", id="no word how it starts"
        ),
        pytest.param(
            lambda s: s.change("cli:go", used="[[log:go/gone]]"),
            "cli:go: its entry names [[log:go/gone]], which does not exist",
            id="a live number that does not exist",
        ),
    ],
)
def test_each_fault_is_refused_by_name(small, capsys, fault, said):
    fault(small)
    assert small.run("--check") == 1
    assert said in capsys.readouterr().out.splitlines()


def test_a_docstring_is_what_an_entry_needs_not_say(small, capsys):
    small.change("cli:go", works="")
    assert small.run("--check") == 0
    small.write("src/small.py", CODE.replace('    """Go."""\n', "    return args\n").replace(', help="go"', ""))
    small.enter()
    small.change("cli:go", works="")
    assert small.run("--check") == 1
    assert "cli:go: its entry has no works" in capsys.readouterr().out.splitlines()


def test_restamp_renews_the_entry_it_names_and_no_other(small, capsys):
    small.add_to_go("    print(args)\n")
    assert small.run("--restamp", "cli:go") == 0
    assert small.run("--check") == 1
    said = capsys.readouterr().out
    assert "module:small: its entry is older than its code" in said
    assert "cli:go: its entry is older" not in said
    with pytest.raises(SystemExit):
        small.run("--restamp", "cli:gone")
    assert "cli:gone" in capsys.readouterr().err


def test_a_new_version_of_an_action_ages_no_entry(small, capsys):
    flow = "on: push\njobs:\n  go:\n    runs-on: macos\n    steps:\n      - uses: some/tool@{} # v{}\n      - run: {}\n"
    small.write(".github/workflows/go.yml", flow.format("a1", 1, "small go"))
    small.enter()
    small.write(".github/workflows/go.yml", flow.format("b2", 2, "small go"))
    assert small.run("--check") == 0
    small.write(".github/workflows/go.yml", flow.format("b2", 2, "small go --twice"))
    assert small.run("--check") == 1
    assert "job:go.yml/go: its entry is older than its code" in capsys.readouterr().out
