#!/usr/bin/env python3
"""Map every element of FanOps, and what connects them, into one self-contained HTML file.

Static analysis only: files are parsed with `ast` or read as text, and `fanops` is never imported, so nothing here can touch
live data. The inputs are the git-tracked tree and four live files, opened read-only. `--out` is the only file written.

    uv run python scripts/system_map.py --run-log RUN_LOG --ledger LEDGER --env ENV --launch-agents DIR --out MAP.html
    uv run python -m scripts.system_map --check
    uv run python -m scripts.system_map --restamp cli:run

The judgement on each process, entry point, module, class, toggle, store and external call outside the tests is written by
hand in system_map_assessments.json: how it works, where no docstring says so, how it is used, what it contributes and
whether it is worth having. What starts the program also says whether it is meant to run by itself (`live`) or by hand
(`manual`). The text holds no live number: it names one as `[[log:publish/paused]]`, `[[toggle:FANOPS_LIVE]]` or
`[[rows:posts]]`, and this script fills it in.

Each run names what is wrong and then exits 1 (`refused`). `--check` is that alone, and CI runs it. An entry belongs to the
code it was written for: when the code changes, read the entry again, correct it, and `--restamp` it.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import contextlib
import fnmatch
import hashlib
import itertools
import json
import plistlib
import re
import sqlite3
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
STAGES = (
    "ingest", "transcribe", "moments", "clip-render", "caption-tags", "review", "schedule", "publish", "reconcile", "metrics",
    "learning", "studio", "daemon-ops", "health", "config", "ledger", "infra-ci",
)  # fmt: skip
VERDICTS = ("live", "gated-off", "manual", "test-only", "unreached")
# Kinds whose elements carry a written assessment, by the group the brief names them under.
PROCESS = ("launchd agent", "workflow", "workflow job", "git hook", "agent hook", "make target")
ENTRY = ("cli command", "route", "tick stage")
CLASSES = ("class", "pydantic model", "enum", "exception")
STORES = ("ledger table", "control file", "log file", "data file")
EXTERNAL = ("http call", "subprocess")
ASSESSED = (*PROCESS, *ENTRY, "module", *CLASSES, "toggle", *STORES, *EXTERNAL, "import contract")
# Files that nothing runs. Any other file the map does not read is code without a verdict.
DOCUMENTS = (
    ".md",
    ".mdc",
    ".log",
    ".json",
    ".yml",
    ".yaml",
    ".toml",
    ".lock",
    ".txt",
    ".onnx",
    ".png",
    ".ico",
    ".example",
)
FIXTURES_FOLDER = "tests/fixtures/"  # data that the tests read
# pytest-recording asks for this fixture by name, for each test with its mark.
PLUGIN_FIXTURES = {"pytest.mark.vcr": "vcr_config"}
LOG_WINDOW_DAYS = 30

# What one daemon tick runs through: functions, and the lists of steps they give to `runner.run_steps`. Each function
# they list is a tick stage, and each one they call, except plumbing.
TICK_SPINE = (
    "commands.run._tick",
    "commands.run._pass",
    "cli_run.cmd_run_pass",
    "cli_run.STEPS",
    "pipeline.FIRST_STEPS",
    "cli_run._answer_and_make",
    "pipeline.make_clips",
    "cli_run._numbers",
    "pipeline.run_pass",
)
TICK_PLUMBING_MODULES = {"log", "errors", "runner", "ledger", "accounts", "config", "timeutil"}
TICK_PLUMBING = {
    "note_stage",
    "gates_blocked_note",
    "_gates_blocked_note",
    "get_responder",
    "pending_gate_count",
}

# Hosts and programs, by the system they belong to.
HOSTS = (
    ("zernio.com", "Zernio"),
    ("graph.facebook.com", "Meta Graph"),
    ("googleapis.com", "YouTube Data API"),
    ("youtube.com", "YouTube Data API"),
    ("accounts.google.com", "Google OAuth"),
    ("tiktok.com", "TikTok"),
    ("instagram.com", "Instagram"),
    ("127.0.0.1", "Studio (this Mac)"),
    ("localhost", "Studio (this Mac)"),
)
BRIEF_WORDS = {
    "Zernio": "zernio",
    "Meta Graph": "graph.facebook|meta graph|meta_graph",
    "YouTube Data API": "youtube",
    "TikTok": "tiktok",
    "Instagram": "instagram",
}

SAFARI_XHR = re.compile(r"XMLHttpRequest\(\)[\s\S]*?\.open\(")  # JavaScript handed to Safari to make a request there

Type = tuple[Any, ...] | None
Given = tuple[str, ast.expr, tuple[Any, ...] | None]  # an argument: the parameter, its expression, its Type
Guard = tuple[Any, ...]  # a condition, compiled by `Walker.cond`
UNKNOWN = object()
PASSES_ARGS, PASSES_LEDGER = 1, 2
# Edges reachability follows. `imports` loads a module without calling what it defines.
REACH = {
    "calls", "uses", "types", "raises", "catches", "handles", "renders", "includes", "loads", "registers", "reads", "mutates",
    "writes", "locks", "logs", "external", "implements", "defines", "runs", "imports", "stamps", "matches",
}  # fmt: skip


@dataclass
class Element:
    id: str
    kind: str
    name: str
    file: str = ""
    line: int = 0
    end: int = 0
    doc: str = ""
    module: str = ""
    source: str = ""  # the text its assessment's hash covers
    facts: dict[str, Any] = field(default_factory=dict)
    verdict: str = ""

    @property
    def hash(self) -> str:
        return hashlib.sha256(self.source.encode()).hexdigest()


@dataclass
class Edge:
    src: str
    kind: str
    dst: str
    line: int
    guard: Guard = ()
    flags: int = 0
    count: int = 1


def _utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Live:
    """What the four live inputs hold. Every one is optional; a missing one reads as not given."""

    env: Path | None = None
    launch_agents: Path | None = None
    run_log: Path | None = None
    ledger: Path | None = None
    values: dict[str, str] = field(default_factory=dict)
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    # (stage, outcome) -> [count in the window, last seen]
    events: dict[tuple[str, str], list[Any]] = field(default_factory=dict)
    log_lines: int = 0
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    read_at: str = ""

    def read(self) -> Live:
        self.read_at = _utc(datetime.now(UTC).timestamp())
        if self.launch_agents:
            for path in sorted(self.launch_agents.glob("com.fanops.*.plist")):
                plist = plistlib.loads(path.read_bytes())
                self.agents[plist.get("Label", path.stem)] = plist
                self.values.update(plist.get("EnvironmentVariables") or {})
        if self.env:
            for line in self.env.read_text(encoding="utf-8").splitlines():
                name, sep, value = line.strip().removeprefix("export ").partition("=")
                if sep and not name.startswith("#"):
                    self.values[name.strip()] = value.strip().strip("'\"")
        if self.run_log:
            self._read_log(self.run_log)
        if self.ledger:
            self._read_ledger(self.ledger)
        return self

    def _read_log(self, path: Path) -> None:
        since = (datetime.now(UTC) - timedelta(days=LOG_WINDOW_DAYS)).isoformat()
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                self.log_lines += 1
                with contextlib.suppress(ValueError, AttributeError):
                    record = json.loads(line)
                    ts, key = record.get("ts") or "", (str(record.get("stage")), str(record.get("outcome")))
                    seen = self.events.setdefault(key, [0, ""])
                    seen[0] += ts >= since
                    seen[1] = max(seen[1], ts)

    def _read_ledger(self, path: Path) -> None:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            tables = [
                name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
            ]
            for table in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                total = conn.execute("SELECT COUNT(*) FROM " + quoted).fetchone()[0]  # noqa: S608  the db's own table names
                states = {}
                if "payload" in {row[1] for row in conn.execute("PRAGMA table_xinfo(" + quoted + ")")} and total:
                    query = "SELECT json_extract(payload, '$.state'), COUNT(*) FROM " + quoted + " GROUP BY 1"  # noqa: S608
                    states = {s: n for s, n in conn.execute(query) if s is not None}
                self.rows[table] = {"total": total, "states": states}


@dataclass
class Module:
    name: str
    file: str
    text: str
    tree: ast.Module
    names: dict[str, tuple[Any, ...]] = field(default_factory=dict)  # top-level name -> ("import", dotted) or a Type
    test: bool = False

    @property
    def id(self) -> str:
        return f"module:{self.name}"


@dataclass
class Func:
    id: str
    node: ast.FunctionDef | ast.AsyncFunctionDef
    module: Module
    cls: str = ""  # the class it is a method of
    parent: str = ""  # the function it is nested in


@dataclass
class Cls:
    id: str
    node: ast.ClassDef
    module: Module
    parent: str = ""
    methods: dict[str, str] = field(default_factory=dict)
    bases: list[Type] = field(default_factory=list)
    members: list[str] = field(default_factory=list)  # an enum's
    attrs: dict[str, Type] | None = None


def _doc(node: ast.stmt | ast.Module, lines: list[str]) -> str:
    """The docstring; without one, the comment the body opens with, or the one above a constant."""
    if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        if doc := ast.get_docstring(node):
            return doc
        body = node.body[0].lineno - 1 if node.body else 0
        start = getattr(node, "lineno", 0)
        block = [s[1:].strip() for x in lines[start:body] if (s := x.strip()).startswith("#")]
        return "# " + " ".join(block) if block else ""
    above: list[str] = []
    i = node.lineno - 2
    while i >= 0 and lines[i].lstrip().startswith("#"):
        above.insert(0, lines[i].strip().lstrip("#").strip())
        i -= 1
    trailing = lines[node.end_lineno - 1][node.end_col_offset :].strip()
    if trailing.startswith("#"):
        above.append(trailing.lstrip("#").strip())
    return "# " + " ".join(above) if above else ""


def _string(stmt: ast.stmt) -> str:
    """The text of a statement that is nothing else: the sentence below a setting."""
    text = stmt.value if isinstance(stmt, ast.Expr) else None
    return " ".join(text.value.split()) if isinstance(text, ast.Constant) and isinstance(text.value, str) else ""


def _source(node: ast.stmt, lines: list[str]) -> str:
    first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", ()))])
    return "\n".join(lines[first - 1 : node.end_lineno])


def _short(node: ast.AST, limit: int = 90) -> str:
    text = " ".join(ast.unparse(node).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _ends(body: list[ast.stmt]) -> bool:
    """True when control never falls out of the end of this block."""
    if not body:
        return False
    last = body[-1]
    if isinstance(last, ast.If):
        return _ends(last.body) and _ends(last.orelse)
    return isinstance(last, ast.Return | ast.Raise | ast.Continue | ast.Break)


def _word(raw: str) -> bool | None:
    return {
        "1": True,
        "true": True,
        "yes": True,
        "on": True,
        "0": False,
        "false": False,
        "no": False,
        "off": False,
    }.get(raw.strip().lower())


def truth(g: Guard, env: dict[str, str], args: dict[str, Any] | None) -> object:
    """The value of a compiled condition, or UNKNOWN. `env` is the live environment, `args` the parsed command line."""
    op = g[0]
    if op == "const":
        return g[1]
    if op == "env":  # a FANOPS_* boolean word: unset means its default
        raw = (env.get(g[1]) or "").strip()
        value = _word(raw) if raw else g[2]
        return UNKNOWN if value is None else value
    if op == "raw":
        return env.get(g[1]) or None
    if op == "arg":
        return UNKNOWN if args is None else args.get(g[1], UNKNOWN)
    if op == "main":
        return args is not None and args.get("__main__", False)
    if op == "not":
        value = truth(g[1], env, args)
        return UNKNOWN if value is UNKNOWN else not value
    if op in ("and", "or"):
        values = [truth(x, env, args) for x in g[1:]]
        for value in values:
            if value is not UNKNOWN and bool(value) == (op == "or"):
                return value
        return UNKNOWN if any(v is UNKNOWN for v in values) else values[-1]
    if op == "cmp":
        left, right = truth(g[2], env, args), truth(g[3], env, args)
        if left is UNKNOWN or right is UNKNOWN:
            return UNKNOWN
        same = left in right if g[1] in ("In", "NotIn") and isinstance(right, tuple) else left == right
        return same == (g[1] in ("Eq", "Is", "In"))
    return UNKNOWN


def _names_in(g: Guard, op: str) -> set[str]:
    found = {g[1]} if g and g[0] == op else set()
    return found.union(*(_names_in(part, op) for part in g[1:] if isinstance(part, tuple)))


def is_open(edge: Edge, env: dict[str, str], args: dict[str, Any] | None) -> bool:
    """False when a condition on the way to this edge is settled the other way."""
    for g, wanted in edge.guard:
        value = truth(g, env, args)
        if value is not UNKNOWN and bool(value) != wanted:
            return False
    return True


def closing_toggles(edge: Edge, env: dict[str, str]) -> set[str]:
    out = set()
    for g, wanted in edge.guard:
        value = truth(g, env, None)
        if value is not UNKNOWN and bool(value) != wanted:
            out |= _names_in(g, "env") | _names_in(g, "raw")
    return out


class Map:
    """Every element and edge of one tracked tree."""

    def __init__(self, root: Path, live: Live | None = None) -> None:
        self.root, self.live = root, live or Live()
        self.elements: dict[str, Element] = {}
        self._edges: dict[tuple[Any, ...], Edge] = {}
        self.transactions: list[dict[str, Any]] = []
        self.transitions: list[dict[str, Any]] = []
        self.modules: dict[str, Module] = {}
        self.funcs: dict[str, Func] = {}
        self.classes: dict[str, Cls] = {}
        self.consts: dict[str, tuple[ast.stmt, Module]] = {}
        self.texts: dict[str, str] = {}
        self.templates: dict[str, str] = {}  # name -> file
        self.endpoints: dict[str, list[str]] = defaultdict(list)
        # (function, "/picture/{pid}", line, module): addresses built in code
        self.addresses: list[tuple[str, str, int, str]] = []
        self.jinja: dict[str, list[str]] = {}
        self.reach: dict[str, dict[str, str]] = {}  # entry point -> {element: the element it was reached from}
        self.beside: dict[
            str, str
        ] = {}  # a script's or a test's folder is on the path when it runs: bare name -> module
        self.tap: list[tuple[str, str]] | None = None  # what a lambda's body records, while one is being read
        self.files: list[str] = []
        self._consts: dict[str, Type] = {}
        self._returns: dict[str, Type] = {}
        self._effects: dict[str, set[tuple[str, str]]] = {}
        self.by_node: dict[ast.AST, str] = {}
        self.nested: dict[str, dict[str, Type]] = defaultdict(dict)
        self.later: list[tuple[Func, dict[str, Type]]] = []
        self.usual: dict[str, Type] = {}
        self.fixtures: dict[str, dict[str, str]] = defaultdict(dict)
        # What the walk leaves for the passes after it.
        self.passed: dict[str, list[dict[str, Type]]] = defaultdict(list)
        self.pending: list[tuple[str, str, str]] = []
        self.regions: list[dict[str, Any]] = []
        self.path_defs: dict[str, tuple[str, ast.stmt]] = {}
        self.env_names: dict[str, tuple[str, int]] = {}
        self.dynamic_env: list[tuple[str, str, int]] = []
        self.cli_calls: list[tuple[str, list[str], int]] = []
        self.set_by_tests: list[tuple[str, str, int]] = []
        self.named_only: list[tuple[str, str, int, Guard]] = []  # (who, attribute, line, guard) on an unknown type
        # The classes the map knows by name.
        self.ledger = self.post_state = self.config_init = self.settings = self.door = ""
        self.maps: dict[str, Type] = {}
        self.units: dict[str, str] = {}
        self.transaction: Type = None
        self.post_states: list[str] = []
        self.switches: dict[str, bool] = {}
        self.secret_words = ("_API_KEY", "_SECRET", "_TOKEN", "_ACCESS_KEY", "_PASSWORD", "_DSN")
        # What the last passes find.
        self._calls_from: dict[str, list[Edge]] = defaultdict(list)
        self.command_args: dict[str, dict[str, Any]] = {}
        self.agent_args: dict[str, dict[str, Any]] = {}
        self.contracts: list[Element] = []
        self.leftover_env: list[str] = []
        self.history = 0  # events in run.log that no code writes any more
        self.starts: set[str] = set()  # what somebody or something can start
        self.out: dict[str, list[Edge]] = defaultdict(list)
        self.ways: dict[str, dict[str, str]] = {}

    # ---- the graph ----
    @property
    def edges(self) -> list[Edge]:
        return list(self._edges.values())

    def edge(self, src: str, kind: str, dst: str, line: int = 0, guard: Guard = (), flags: int = 0) -> None:
        if self.tap is not None:
            self.tap.append((kind, dst))
        key = (src, kind, dst, guard, flags)
        if key in self._edges:
            self._edges[key].count += 1
        else:
            self._edges[key] = Edge(src, kind, dst, line, guard, flags)

    def add(self, element: Element) -> Element:
        base, n = element.id, 2
        while element.id in self.elements:
            element.id, n = f"{base}#{n}", n + 1
        self.elements[element.id] = element
        return element

    def assessed(self) -> list[Element]:
        """What needs a written entry. Of a test the map itself says whether it runs and what it reaches."""
        return [e for e in self.elements.values() if e.kind in ASSESSED and not e.facts.get("test")]

    # ---- names and types ----
    # A Type is a tuple: ("module", name), ("func", id), ("class", id), ("const", id), ("inst", class id),
    # ("member", class id, names), ("list", T), ("dict", T), ("seq", [T]), ("str", text), ("path", text), ("map", table, T),
    # ("ext", dotted name), ("args",), ("argval", dest), ("ctx", T), ("prop", id).
    def canonical(self, dotted: str) -> str:
        head, dot, rest = dotted.partition(".")
        return self.beside.get(head, head) + dot + rest if head not in self.modules else dotted

    def resolve(self, dotted: str, depth: int = 0) -> Type:
        dotted = self.canonical(dotted)
        parts = dotted.split(".")
        for i in range(len(parts), 0, -1):
            name = ".".join(parts[:i])
            if name in self.modules:
                t: Type = ("module", name)
                for attr in parts[i:]:
                    t = self.attr(t, attr, depth + 1)
                return t
        return ("ext", dotted)

    def attr(self, t: Type, name: str, depth: int = 0) -> Type:
        if t is None or depth > 20:
            return None
        kind = t[0]
        if kind == "module":
            bound = self.modules[t[1]].names.get(name)
            if bound is None:
                sub = f"{t[1]}.{name}"
                return ("module", sub) if sub in self.modules else self._forwarded(t[1], name, depth)
            return self.resolve(bound[1], depth) if bound[0] == "import" else bound
        if kind == "const":
            return self.attr(self.const_type(t[1]), name, depth)
        if kind == "alts":
            found = [self.attr(x, name, depth) for x in t[1]]
            return ("alts", found) if all(x and x[0] == "func" for x in found) else None
        if kind in ("inst", "class"):
            return self.class_attr(t[1], name)
        if kind == "member":
            return ("str", "|".join(t[2])) if name in ("value", "name") else self.class_attr(t[1], name)
        if kind == "args":
            return ("argval", name)
        if kind == "argval":
            return ("ext", f"argparse.Namespace.{t[1]}.{name}")
        if kind == "ext":
            return ("ext", f"{t[1]}.{name}")
        if kind in ("list", "seq", "dict", "dictlit", "map", "str", "path"):
            return ("bound", t, name)
        return None

    def starting(self, t: Type, stem: str) -> Type:
        """What `getattr(x, f"stem_{...}")` may find: every name of `x` with that stem."""
        if not stem or not t or t[0] not in ("module", "inst", "class"):
            return None
        names = self.modules[t[1]].names if t[0] == "module" else self.classes[t[1]].methods
        found = [x for name in names if name.startswith(stem) and (x := self.attr(t, name))]
        return ("alts", found) if found else None

    def _forwarded(self, module: str, name: str, depth: int) -> Type:
        """A name a module's own `__getattr__` fetches from another module."""
        hook = self.modules[module].names.get("__getattr__")
        if not hook or hook[0] != "func" or name.startswith("__"):
            return None
        for stmt in ast.walk(self.funcs[hook[1]].node):
            if isinstance(stmt, ast.Import | ast.ImportFrom):
                for _, dotted in imported(stmt, self.modules[module]).values():
                    if dotted in self.modules and name in self.modules[dotted].names:
                        return self.attr(("module", dotted), name, depth + 1)
        return None

    def class_attr(self, cid: str, name: str, seen: frozenset[str] = frozenset()) -> Type:
        cls = self.classes[cid]
        if name in cls.members:
            return ("member", cid, (name,))
        if name in cls.methods:
            fid = cls.methods[name]
            decorators = {_short(d).rsplit(".", 1)[-1] for d in self.funcs[fid].node.decorator_list}
            return ("prop", fid) if decorators & {"property", "cached_property"} else ("func", fid)
        attrs = self.class_attrs(cid)
        if name in attrs:
            return attrs[name]
        for base in cls.bases:
            if (
                base
                and base[0] == "class"
                and base[1] not in seen
                and (found := self.class_attr(base[1], name, seen | {cid}))
            ):
                return found
        if name in ("_replace", "_asdict") and "typing.NamedTuple" in self.ancestors(cid):
            return ("ext", f"typing.NamedTuple.{name}")
        for base in cls.bases:
            if base and base[0] == "ext" and not base[1].startswith("typing."):  # Protocol and Generic add no methods
                return ("ext", f"{base[1]}.{name}")
        return None

    def made(self, cid: str) -> Type:
        """A value of this class. A `TypedDict` is a dict whose keys are known."""
        if "typing.TypedDict" not in self.ancestors(cid):
            return ("inst", cid)
        known = self.keys_of(cid)
        return ("dictlit", known, next(iter(known.values()), None))

    def keys_of(self, cid: str) -> dict[str, Type]:
        known: dict[str, Type] = {}
        for base in self.classes[cid].bases:
            if base and base[0] == "class":
                known |= self.keys_of(base[1])
        return known | self.class_attrs(cid)

    def class_attrs(self, cid: str) -> dict[str, Type]:
        """Attribute types: the annotations in the class body, then what `__init__` assigns to self."""
        cls = self.classes[cid]
        if cls.attrs is None:
            cls.attrs, some_path = {}, {}
            for stmt in cls.node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    said = self.annotation(stmt.annotation, cls.module) or ("ext", "builtins.object")
                    vague = said == ("ext", "pathlib.Path") and stmt.value is None  # `__init__` may say which path
                    (some_path if vague else cls.attrs)[stmt.target.id] = said
                elif isinstance(stmt, ast.Assign) and not cls.members:
                    for target in stmt.targets:
                        if isinstance(target, ast.Name):
                            cls.attrs[target.id] = Walker(self, cls.module, cid, quiet=True).expr(stmt.value)
            if cls.node.name == "Config":
                cls.attrs["root"] = ("path", "")  # every file of the data tree is named from here
            if init := cls.methods.get("__init__"):
                walker = Walker(self, cls.module, init, quiet=True)
                walker.self_attrs = cls.attrs
                walker.function(self.funcs[init], {})
            cls.attrs = some_path | cls.attrs
        return cls.attrs

    def const_type(self, cid: str) -> Type:
        cached = self._consts.get(cid, UNKNOWN)
        if cached is not UNKNOWN:
            return cached
        self._consts[cid] = None
        stmt, module = self.consts[cid]
        value = Walker(self, module, cid, quiet=True).expr(stmt.value) if stmt.value is not None else None
        if value is None and isinstance(stmt, ast.AnnAssign):
            value = self.annotation(stmt.annotation, module)
        self._consts[cid] = value
        return value

    def returns(self, fid: str) -> Type:
        """What a call to this function gives: its annotation when that names our own types, else what its body returns."""
        cached = self._returns.get(fid, UNKNOWN)
        if cached is not UNKNOWN:
            return cached
        self._returns[fid] = None
        func = self.funcs[fid]
        said = self.annotation(func.node.returns, func.module) if func.node.returns else None
        context = any("contextmanager" in _short(d) for d in func.node.decorator_list)
        if context and said and said[0] == "list":
            said = said[1]
        if said is None or not _ours(said):
            walker = Walker(self, func.module, fid, quiet=True)
            walker.function(func, {})
            found = [t for t in (walker.yields if context or walker.yields else walker.returned) if t is not None]
            best = next((t for t in found if _ours(t)), None) or (found[0] if found else None)
            said = best if said is None or _tells_more(best, said) else said
        self._returns[fid] = ("ctx", said) if context else said
        return self._returns[fid]

    def annotation(self, node: ast.expr | None, module: Module) -> Type:
        """The Type an annotation names; records nothing."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(node, ast.BinOp):
            return self.annotation(node.left, module) or self.annotation(node.right, module)
        if isinstance(node, ast.Subscript):
            return self._generic(node, module)
        if isinstance(node, ast.Name | ast.Attribute):
            t = self.named(_short(node), module)
            if t is None or t[0] == "const":
                stmt, home = self.consts[t[1]] if t else (None, module)
                return self.annotation(stmt.value, home) if stmt else None
            if t[0] == "class":
                return self.made(t[1])
            if t in (("ext", "builtins.list"), ("ext", "builtins.set"), ("ext", "builtins.tuple")):
                return ("list", None)
            return ("dict", None) if t == ("ext", "builtins.dict") else t if t[0] == "ext" else None
        return None

    def _generic(self, node: ast.Subscript, module: Module) -> Type:
        """The Type of `head[inner]`."""
        head = _short(node.value).rsplit(".", 1)[-1]
        inner = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        if head in ("dict", "Dict", "Mapping", "MutableMapping", "defaultdict", "OrderedDict"):
            return ("dict", self.annotation(inner[-1], module))
        if head == "Counter":
            return ("dict", ("ext", "builtins.int"))
        if head in ("TypeGuard", "TypeIs"):
            return ("ext", "builtins.bool")
        if head == "Callable":
            return ("returns", self.annotation(inner[-1], module))
        if head in ("Optional", "Annotated", "Final", "ClassVar", "Required", "NotRequired", "Unpack"):
            return self.annotation(inner[0], module)
        if head in ("tuple", "Tuple") and not (len(inner) == 2 and isinstance(inner[1], ast.Constant)):
            return ("seq", [self.annotation(x, module) for x in inner])
        if head == "type":
            t = self.annotation(inner[0], module)
            return ("class", t[1]) if t and t[0] == "inst" else t
        if head in LISTS:
            return ("list", self.annotation(inner[0], module))
        return self.annotation(node.value, module)

    def given_shape(self, func: Func, given: list[Given], module: Module) -> Type:
        """`def read[T](path, shape: type[T]) -> T` gives a value of the shape it is handed."""
        said = func.node.returns.left if isinstance(func.node.returns, ast.BinOp) else func.node.returns
        if isinstance(said, ast.Name) and said.id in {p.name for p in func.node.type_params}:
            args = func.node.args
            for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                if a.annotation is not None and _short(a.annotation) == f"type[{said.id}]":
                    return next((self.annotation(node, module) for param, node, _ in given if param == a.arg), None)
        return None

    def named(self, dotted: str, module: Module) -> Type:
        """A dotted name as module-level code sees it."""
        head, _, rest = dotted.partition(".")
        bound = module.names.get(head)
        if bound is None:
            t: Type = ("ext", f"builtins.{head}") if hasattr(builtins, head) else None
        else:
            t = self.resolve(bound[1]) if bound[0] == "import" else bound
        for attr in rest.split(".") if rest else ():
            t = self.attr(t, attr)
        return t

    # ---- pass 1: files, modules, symbols ----
    def index(self) -> None:
        listed = subprocess.run(
            ["git", "-C", str(self.root), "ls-files", "-z"], check=True, capture_output=True, text=True
        )
        found = [f for f in listed.stdout.split("\0") if f and not f.startswith(FIXTURES_FOLDER)]
        self.files = [f for f in found if (self.root / f).is_file()]
        for f in self.files:
            path = self.root / f
            if path.suffix in (".onnx", ".lock", ".png", ".ico"):
                continue
            self.texts[f] = path.read_text(encoding="utf-8", errors="replace")
        for f in self.files:
            if f.endswith(".py"):
                self._index_module(f)
        for m in self.modules.values():
            loose = m.test and f"{m.file.rpartition('/')[0]}/__init__.py" not in self.texts
            if (loose or m.file.startswith(("scripts/", ".claude/"))) and not m.file.endswith("__init__.py"):
                self.beside.setdefault(m.name.rpartition(".")[2], m.name)
        for cls in self.classes.values():
            cls.bases = [self._base(b, cls.module) for b in cls.node.bases]
        for cls in self.classes.values():
            self._classify(cls)

    def _index_module(self, f: str) -> None:
        text = self.texts[f]
        parts = f.removesuffix(".py").split("/")
        if parts[0] == "src":
            parts = parts[1:]
        package = parts[-1] == "__init__"
        name = ".".join(parts[:-1] if package else parts)
        tree = ast.parse(text, filename=f)
        module = Module(name, f, text, tree, test="tests" in f.split("/")[:-1])
        self.modules[name] = module
        lines = text.splitlines()
        facts = {"lines": len(lines), "package": ".".join(name.split(".")[:-1]) or name}
        if package:
            facts["package"] = name
        if module.test:
            facts["test"] = True
        self.add(Element(module.id, "module", name, f, 1, len(lines), _doc(tree, lines), module.id, text, facts))
        self._index_body(module, tree, "", lines, None, "")
        self._index_names(module, tree.body, lines)

    def _index_body(
        self, module: Module, node: ast.AST, prefix: str, lines: list[str], cls: Cls | None, parent: str
    ) -> None:
        """An element for every def and class, however deeply nested."""
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                kind = "method" if cls else "function"
                pytest_name = child.name.startswith("test") and module.test
                facts = {"signature": f"({_short(child.args, 400)})", "lines": child.end_lineno - child.lineno + 1}
                if child.returns:
                    facts["signature"] += f" -> {_short(child.returns, 200)}"
                if child.decorator_list:
                    facts["decorators"] = [_short(d) for d in child.decorator_list]
                if module.test:
                    facts["test"] = True
                e = Element(
                    f"{'test' if pytest_name else kind}:{module.name}.{prefix}{child.name}",
                    "test" if pytest_name else kind,
                    prefix + child.name,
                    module.file,
                    child.lineno,
                    child.end_lineno,
                    _doc(child, lines),
                    module.id,
                    _source(child, lines),
                    facts,
                )
                self.add(e)
                self.funcs[e.id] = Func(e.id, child, module, cls.id if cls else "", parent)
                if cls:
                    cls.methods.setdefault(child.name, e.id)
                self._index_body(module, child, f"{prefix}{child.name}.", lines, None, e.id)
            elif isinstance(child, ast.ClassDef):
                facts = {"lines": child.end_lineno - child.lineno + 1, "bases": [_short(b) for b in child.bases]}
                if module.test:
                    facts["test"] = True
                e = Element(
                    f"class:{module.name}.{prefix}{child.name}",
                    "class",
                    prefix + child.name,
                    module.file,
                    child.lineno,
                    child.end_lineno,
                    _doc(child, lines),
                    module.id,
                    _source(child, lines),
                    facts,
                )
                self.add(e)
                found = Cls(e.id, child, module, parent)
                self.classes[e.id] = found
                self._index_body(module, child, f"{prefix}{child.name}.", lines, found, parent)
            else:
                self._index_body(module, child, prefix, lines, cls, parent)

    def _index_names(self, module: Module, body: list[ast.stmt], lines: list[str]) -> None:
        """What each top-level name is bound to."""
        by_node = {f.node: ("func", f.id) for f in self.funcs.values() if f.module is module}
        by_node |= {c.node: ("class", c.id) for c in self.classes.values() if c.module is module}

        def visit(stmts: list[ast.stmt]) -> None:
            for stmt in stmts:
                if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    module.names[stmt.name] = by_node[stmt]
                elif isinstance(stmt, ast.Import | ast.ImportFrom):
                    module.names.update(imported(stmt, module))
                elif isinstance(stmt, ast.Assign | ast.AnnAssign | ast.TypeAlias):
                    targets = getattr(stmt, "targets", None) or [getattr(stmt, "target", None) or stmt.name]
                    names = [n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)]
                    for name in names:
                        if name in module.names and module.names[name][0] == "const":
                            continue
                        facts = {"value": _short(stmt.value, 300) if stmt.value is not None else ""}
                        if module.test:
                            facts["test"] = True
                        e = Element(
                            f"constant:{module.name}.{name}",
                            "constant",
                            name,
                            module.file,
                            stmt.lineno,
                            stmt.end_lineno,
                            _doc(stmt, lines),
                            module.id,
                            _source(stmt, lines),
                            facts,
                        )
                        self.add(e)
                        self.consts[e.id] = (stmt, module)
                        module.names[name] = ("const", e.id)
                for part in ("body", "orelse", "finalbody"):
                    if not isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                        visit(getattr(stmt, part, None) or [])
                for handler in getattr(stmt, "handlers", ()):
                    visit(handler.body)

        visit(body)

    def _base(self, node: ast.expr, module: Module) -> Type:
        if isinstance(node, ast.Subscript):
            node = node.value
        return self.named(_short(node), module) if isinstance(node, ast.Name | ast.Attribute) else None

    def ancestors(self, cid: str) -> set[str]:
        """Every base a class has, ours by id and others by dotted name."""
        out: set[str] = set()
        todo = [cid]
        while todo:
            for base in self.classes[todo.pop()].bases:
                if base and base[1] not in out:
                    out.add(base[1])
                    if base[0] == "class":
                        todo.append(base[1])
        return out

    def _classify(self, cls: Cls) -> None:
        e, above = self.elements[cls.id], self.ancestors(cls.id)
        names = {a.rsplit(".", 1)[-1] for a in above}
        fields = [
            {
                "name": s.target.id,
                "type": _short(s.annotation, 160),
                "default": _short(s.value, 160) if s.value is not None else "",
                "line": s.lineno,
            }
            for s in cls.node.body
            if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
        ]
        if names & {"BaseModel", "BaseSettings"}:
            e.kind = "pydantic model"
        elif names & {"StrEnum", "Enum", "IntEnum"}:
            e.kind = "enum"
            for s in cls.node.body:
                if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name):
                    cls.members.append(s.targets[0].id)
            e.facts["members"] = cls.members
        elif any(
            isinstance(getattr(builtins, n, None), type) and issubclass(getattr(builtins, n), BaseException)
            for n in names
        ):
            e.kind = "exception"
        elif names & {"NamedTuple", "TypedDict", "Protocol"}:
            e.facts["flavour"] = next(iter(names & {"NamedTuple", "TypedDict", "Protocol"}))
        if fields:
            e.facts["fields"] = fields

    # ---- pass 2: what each body does ----
    def walk(self) -> None:
        self.by_node = {f.node: f.id for f in self.funcs.values()} | {c.node: c.id for c in self.classes.values()}
        for f in self.funcs.values():
            if f.parent and not f.cls:
                held, other = ("func", f.id), self.nested[f.parent].get(f.node.name)
                self.nested[f.parent][f.node.name] = (
                    ("alts", [*(other[1] if other[0] == "alts" else [other]), held]) if other else held
                )
        for c in self.classes.values():
            if c.parent:
                self.nested[c.parent][c.node.name] = ("class", c.id)
        self._conventions()
        self._find_ledger()
        for module in self.modules.values():
            walker = Walker(self, module, module.id)
            for stmt in module.tree.body:
                walker.stmt(stmt)
        while self.later:
            func, env = self.later.pop(0)
            Walker(self, func.module, func.id).function(func, env)
        self._dispatch_through_bases()

    def _conventions(self) -> None:
        """What a bare `cfg` or `led` is, learnt from the parameters that are annotated."""
        said: dict[str, Counter[Type]] = defaultdict(Counter)
        for f in self.funcs.values():
            args = f.node.args
            for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                if a.annotation is not None and not f.module.test and (t := self.annotation(a.annotation, f.module)):
                    said[a.arg][t if t[0] == "inst" else None] += 1
            decorators = {
                _short(d.func if isinstance(d, ast.Call) else d).rsplit(".", 1)[-1] for d in f.node.decorator_list
            }
            if f.module.test and "fixture" in decorators:
                self.fixtures[f.module.name][f.node.name] = f.id
        for name, counts in said.items():
            t, n = counts.most_common(1)[0]
            if t is not None and n >= 3 and n >= 0.9 * counts.total():
                self.usual[name] = t

    def _find_ledger(self) -> None:
        ours = {c.node.name: c for c in self.classes.values() if not c.module.test and not c.parent}
        self.post_state = ours["PostState"].id if "PostState" in ours else ""
        self.post_states = ours["PostState"].members if "PostState" in ours else []
        self.config_init = ours["Config"].methods.get("__init__", "") if "Config" in ours else ""
        self.settings = ours["Settings"].id if "Settings" in ours else ""
        self.switches = self._switches(ours["Settings"].node) if "Settings" in ours else {}
        self.door = ours["Host"].methods.get("run", "") if "Host" in ours else ""  # every program starts through it
        if "Ledger" not in ours:
            return
        self.ledger = ours["Ledger"].id
        for name, t in list(self.class_attrs(self.ledger).items()):
            if t and t[0] == "dict" and not name.startswith("_"):
                self.maps[name] = t[1]
                ours["Ledger"].attrs[name] = ("map", name, t[1])
                if t[1] and t[1][0] == "inst":
                    self.units[t[1][1]] = name
        self.transaction = self.class_attr(self.ledger, "transaction")

    @staticmethod
    def _switches(node: ast.ClassDef) -> dict[str, bool]:
        """The settings declared as on or off, with what they are when nobody sets them."""
        return {
            s.target.id: s.value.value
            for s in node.body
            if isinstance(s, ast.AnnAssign)
            and isinstance(s.target, ast.Name)
            and isinstance(s.value, ast.Constant)
            and isinstance(s.value.value, bool)
        }

    def fields_of(self, cid: str) -> set[str]:
        body = self.classes[cid].node.body if cid in self.classes else []
        return {s.target.id for s in body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)}

    def is_post_state(self, t: Type) -> bool:
        if t is None:
            return False
        if t[0] == "member":
            return t[1] == self.post_state
        return t[0] in ("seq", "alts") and bool(t[1]) and all(self.is_post_state(x) for x in t[1])

    def is_post(self, cid: str) -> bool:
        return self.units.get(cid) == "posts"

    def is_error(self, t: Type) -> bool:
        if t and t[0] == "class":
            return self.elements[t[1]].kind == "exception"
        return bool(t) and t[0] == "ext" and t[1].endswith(("Error", "Exception", "Warning", "Expired"))

    def fixture(self, name: str, module: Module) -> str:
        """The pytest fixture a test's parameter names: its own module's, else the nearest conftest's."""
        parts = module.name.split(".")
        homes = [module.name, *(".".join([*parts[:i], "conftest"]) for i in range(len(parts) - 1, -1, -1))]
        return next((self.fixtures[h][name] for h in homes if name in self.fixtures.get(h, {})), "")

    def effects_of(self, fid: str) -> set[tuple[str, str]]:
        """What a function does to the files its parameters name: {(parameter, "writes"), ...}."""
        if fid not in self._effects:
            self._effects[fid] = set()
            walker = Walker(self, self.funcs[fid].module, fid, quiet=True)
            walker.effects = set()
            walker.function(self.funcs[fid], {})
            self._effects[fid] = walker.effects
        return self._effects[fid]

    def _match_by_name(self) -> None:
        """`client.hashtag_info(...)` on a value of unknown type, or `post.label` in a template, may be our method of that name.
        The call stays unresolved; where nothing else calls the method, the two are joined as `matches`, so that it does not read
        as unreached for want of a type. The caller must be able to hold such an object: its module imports the method's within
        two steps, or some module imports both, or it is a page of the package that holds the method."""
        known = {
            n for t in (str, bytes, list, dict, set, tuple, int, float, Path, re.Match, re.Pattern) for n in dir(t)
        }
        near: dict[str, set[str]] = defaultdict(set)
        called: set[str] = set()
        for e in self.edges:
            src = self.elements[e.src]
            if e.kind == "imports":
                near[src.module].add(e.dst)
            elif e.kind in ("calls", "uses", "implements", "defines") and not src.facts.get("test"):
                called.add(e.dst)
        named: dict[str, list[str]] = defaultdict(list)
        for cls in self.classes.values():
            for name, fid in cls.methods.items():
                if not cls.module.test and not name.startswith("__") and fid not in called:
                    named[name].append(fid)
        for e in self.edges:
            if e.kind == "unresolved" and "." in e.dst:
                self.named_only.append((e.src, e.dst.rpartition(".")[2] + "()", e.line, e.guard))
        for src, name, line, guard in self.named_only:
            who, called_it = self.elements[src], name.endswith("()")
            for fid in named.get(name.removesuffix("()"), ()):
                its = self.elements[fid].module
                if who.kind == "template":
                    fits = self.elements[fid].file.startswith(who.file.partition("templates/")[0])
                else:
                    first = near[who.module] | {who.module}
                    fits = its in first or any(its in near[m] for m in first)
                    fits = fits or any(who.module in got and its in got for got in near.values())
                    fits = fits and name.removesuffix("()") not in known and called_it != self._is_property(fid)
                if fits:
                    self.edge(src, "matches", fid, line, guard)

    def _is_property(self, fid: str) -> bool:
        return any(_short(d).endswith("property") for d in self.funcs[fid].node.decorator_list)

    def _dispatch_through_bases(self) -> None:
        """A call to a base class's or a protocol's method runs the one that overrides it. A class runs its dunder methods, its
        validators, and any method a library base calls. The code under test calls the methods of a test's stand-in."""
        for cls in self.classes.values():
            above = self.ancestors(cls.id)
            foreign = any(a not in self.classes and not a.startswith(("builtins.", "typing.", "enum.")) for a in above)
            for name, fid in cls.methods.items():
                decorators = " ".join(self.elements[fid].facts.get("decorators", ()))
                implicit = name.startswith("__") or "validator" in decorators or "serializer" in decorators
                if implicit or cls.module.test or (foreign and not name.startswith("_")):
                    self.edge(cls.id, "defines", fid)
                for base in above:
                    if base in self.classes and name in self.classes[base].methods:
                        self.edge(self.classes[base].methods[name], "implements", fid)
        for m in self.modules.values():
            # Python itself and pytest read these
            for name in (
                "__getattr__",
                "__all__",
                "__version__",
                *(("pytestmark", "pytest_plugins") if m.test else ()),
            ):
                if (held := m.names.get(name)) and held[0] in ("func", "const"):
                    self.edge(m.id, "defines", held[1])
        protocols = [
            c for c in self.classes.values() if self.elements[c.id].facts.get("flavour") == "Protocol" and c.methods
        ]
        for p in protocols:
            for cls in self.classes.values():
                if cls is not p and not cls.module.test and p.methods.keys() <= cls.methods.keys():
                    for name, fid in p.methods.items():
                        self.edge(fid, "implements", cls.methods[name])

    # ---- files the code names ----
    def defined(self, path: str, walker: Walker) -> None:
        outside = path.startswith(("§", "repo:"))
        path, first = _store_name(path), walker.owner == self.config_init
        if outside or not path or walker.module.test:
            return
        if path not in self.path_defs or (first and self.path_defs[path][0] != self.config_init):
            self.path_defs[path] = (walker.owner, walker.stmt_node)

    def store(self, path: str, owner: str, line: int) -> None:
        eid = f"store:{path}"
        if eid not in self.elements:
            top = path.partition("/")[0]
            kind = "control file" if top == "00_control" else "log file" if top == "07_reports" else "data file"
            home = self.elements[owner]
            self.elements[eid] = Element(eid, kind, path, home.file, line, line, "", home.module, home.source)

    def program(self, t: Type) -> str:
        """The program an argv starts, as a short name."""
        if t is None or t[0] not in ("seq", "list"):
            return ""
        parts = t[1] if t[0] == "seq" else [t[1]]
        words = [p[1] if p and p[0] == "path" else (_strings(p) or [""])[0] for p in parts[:3]]
        if parts and parts[0] == ("ext", "sys.executable"):
            return f"python -m {words[2]}" if words[1:2] == ["-m"] and len(words) > 2 and words[2] else "python"
        return words[0].rsplit("/", 1)[-1] if words else ""

    # ---- routes ----
    def route(self, walker: Walker, method: str, path: str, fid: str, line: int) -> None:
        """`("POST", "/x", do_x)` in a table of routes: the address calls the function beside it."""
        if walker.quiet or walker.module.test:
            return
        handler = self.elements[fid]
        facts = {"method": method, "path": path, "handler": fid, "endpoint": self.funcs[fid].node.name}
        name = f"{method} {path}"
        e = self.add(
            Element(
                f"route:{name}",
                "route",
                name,
                handler.file,
                handler.line,
                handler.end,
                handler.doc,
                handler.module,
                handler.source,
                facts,
            )
        )
        self.endpoints[facts["endpoint"]].append(e.id)
        self.edge(walker.owner, "registers", e.id, line)
        self.edge(e.id, "calls", fid, line)

    def match_route(self, method: str, path: str) -> list[str]:
        """The routes a literal URL reaches. `{...}` in it is a value filled in at run time."""
        parts = path.partition("?")[0].partition("#")[0].rstrip("/").split("/")
        out = []
        for e in self.elements.values():
            if e.kind == "route" and method in (e.facts["method"], "*"):
                want = e.facts["path"].rstrip("/").split("/")
                if len(want) == len(parts) and all(
                    a == b or a.startswith("<") or "{" in b for a, b in zip(want, parts, strict=True)
                ):
                    out.append(e.id)
        exact = [r for r in out if self.elements[r].facts["path"].count("<") == path.count("{")]
        return exact or out

    # ---- pass 3: everything that is not a Python body ----
    def surround(self) -> None:
        self._pages()
        self._match_by_name()
        self._accessor_reads()
        self._settings()
        self._tables()
        self._states()
        self._commands()
        self._agents()
        self._sites()
        self._processes()
        self._contracts()
        self._tick()
        self._tests()
        self._packages()
        self._leftover_files()
        self._transactions()
        for edge in self.edges:
            if edge.kind in ("calls", "renders"):
                self._calls_from[edge.src].append(edge)
        for key in [k for k in self._edges if k[2].startswith("file:") and k[2] not in self.elements]:
            del self._edges[key]
        for e in self.elements.values():
            if e.file.startswith("tests/"):
                e.facts["test"] = True
            if e.kind == "route":
                e.facts["templates"] = self._rendered(e.id)

    def _pages(self) -> None:
        for owner, url, line, module in self.addresses:  # the views build these for the pages of their own package
            for route in self.match_route("GET", url):
                home = self.elements[self.elements[route].module]
                if home.facts["package"] == self.elements[module].facts["package"]:
                    self.edge(owner, "links", route, line)
        given = {  # macros that hand their first argument to url_for: `{{ rail_link('review', ...) }}`
            name
            for f in self.templates.values()
            for name, first in re.findall(r"\{%-?\s*macro\s+(\w+)\(\s*(\w+)", self.texts[f])
            if re.search(rf"url_for\(\s*{first}\b", self.texts[f])
        }
        named = re.compile(rf"""(?:{"|".join(["url_for", *sorted(given)])})\(\s*["'](\w+)["']""")
        for f, text in self.texts.items():
            if f.endswith((".js", ".css")) and "/static/" in f:
                self._asset(f, text)
        for name, f in self.templates.items():
            self._template(name, f, named)

    def _asset(self, f: str, text: str) -> None:
        """A script or a stylesheet. One of a library (`.min.`) is not read any further."""
        kind = "script" if f.endswith(".js") else "stylesheet"
        name = f.partition("/static/")[2]
        lines = text.splitlines()
        doc = next((ln.strip(" /*") for ln in lines[:3] if ln.strip().startswith(("//", "/*"))), "")
        ours = ".min." not in f
        facts: dict[str, Any] = {"lines": len(lines)}
        if kind == "script":
            facts["functions"] = sorted(set(re.findall(r"\bfunction\s+(\w+)\s*\(", text)))[:80] if ours else []
        e = self.add(Element(f"{kind}:{name}", kind, name, f, 1, len(lines), doc, "", text, facts))
        for i, line in enumerate(lines if ours else (), 1):
            for url in re.findall(r"""["'`](/[A-Za-z][^"'`\s]*)["'`]""", line):
                for route in self.match_route("*", re.sub(r"\$\{[^}]*\}", "{x}", url)):
                    self.edge(e.id, "requests", route, i)

    def _template(self, name: str, f: str, named: re.Pattern[str]) -> None:
        text = self.texts[f]
        found = re.search(r"\{#-?\s*(.*?)\s*-?#\}", text, re.S)
        lines = text.splitlines()
        doc = " ".join(found[1].split()) if found else ""
        facts = {"lines": len(lines)}
        e = self.add(Element(f"template:{name}", "template", name, f, 1, len(lines), doc, "", text, facts))
        for i, line in enumerate(lines, 1):
            for other in re.findall(r"""\{%-?\s*(?:include|extends|import|from)\s+["']([^"']+)["']""", line):
                self.edge(e.id, "includes", f"template:{other}", i)
            for asset in re.findall(r"""filename=["']([^"']+)["']""", line):
                self.edge(e.id, "loads", f"{'script' if asset.endswith('.js') else 'stylesheet'}:{asset}", i)
            asked = [route for endpoint in named.findall(line) for route in self.endpoints.get(endpoint, ())]
            for url in re.findall(r"""(?:href|action|src|hx-\w+)=["'](/[a-z][^"'{]*)["']""", line):
                asked += self.match_route("*", url)
            for route in asked:
                self.edge(e.id, "requests", route, i)
            self._expressions(e, line, i)

    def _expressions(self, e: Element, line: str, i: int) -> None:
        """What a line of a template calls and reads."""
        words = {*re.findall(r"\|\s*(\w+)", line), *re.findall(r"\b(\w+)\s*\(", line)}
        for word in words & self.jinja.keys():
            for fid in self.jinja[word]:
                self.edge(e.id, "calls", fid, i)
        for part in re.findall(r"\{[{%](.+?)[}%]\}", line):
            for attr in re.findall(r"\.([a-z_]\w*)", re.sub(r"'[^']*'|\"[^\"]*\"", "", part)):
                self.named_only.append((e.id, attr, i, ()))
        for attr in re.findall(r"\bcfg\.(\w+)", line):
            t = self.attr(self.usual.get("cfg"), attr)
            if t and t[0] in ("prop", "func"):
                self.edge(e.id, "calls", t[1], i)

    def _settings(self) -> None:
        """Every field of the settings class, then every name the code reads that it does not declare."""
        for cls in self.classes.values():
            if cls.id != self.settings:
                continue
            lines = cls.module.text.splitlines()
            for s, says in itertools.pairwise([*cls.node.body, ast.Pass()]):
                if not (isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.target.id.isupper()):
                    continue
                default = _short(s.value, 80) if s.value is not None else ""
                facts = {"type": _short(s.annotation, 80), "default": default, "declared": True}
                facts["secret"] = self._secret(s.annotation, cls.module)
                self.add(
                    Element(
                        f"toggle:{s.target.id}",
                        "toggle",
                        s.target.id,
                        cls.module.file,
                        s.lineno,
                        s.end_lineno,
                        _string(says),
                        cls.module.id,
                        _source(s, lines),
                        facts,
                    )
                )
        read = {k[2] for k in self._edges if k[1] == "reads" and not self.elements[k[0]].facts.get("test")}
        for name, (owner, line) in self.env_names.items():
            home = self.elements[owner]
            if f"toggle:{name}" not in self.elements and f"toggle:{name}" in read:
                self.add(
                    Element(
                        f"toggle:{name}",
                        "toggle",
                        name,
                        home.file,
                        line,
                        line,
                        "",
                        home.module,
                        home.source,
                        {"declared": False, "type": "str", "default": ""},
                    )
                )
        for key in [k for k in self._edges if k[2].startswith("toggle:") and k[2] not in self.elements]:
            del self._edges[key]
        for e in [e for e in self.elements.values() if e.kind == "toggle"]:
            if e.name in self.switches:
                e.facts["on_by_default"] = self.switches[e.name]
            e.facts["read"] = any(
                k[1] == "reads" and k[2] == e.id and not self.elements[k[0]].facts.get("test") for k in self._edges
            )
        for owner, expression, line in self.dynamic_env:
            self.elements[owner].facts.setdefault("reads_env_by", []).append(f"{expression} (line {line})")
        for owner, name, line in self.set_by_tests:
            if f"toggle:{name}" in self.elements:
                self.edge(owner, "sets", f"toggle:{name}", line)

    def _secret(self, annotation: ast.expr, module: Module) -> bool:
        """Whether a setting's type is marked as a secret, directly or through an alias such as Key."""
        if isinstance(annotation, ast.Name) and (bound := module.names.get(annotation.id)) and bound[0] == "const":
            annotation = self.consts[bound[1]][0].value
        return any(isinstance(x, ast.Call) and _short(x.func) == "Secret" for x in ast.walk(annotation))

    def _tables(self) -> None:
        if not self.ledger:
            return
        init = self.funcs[self.classes[self.ledger].methods["__init__"]]
        lines = init.module.text.splitlines()
        columns = {}
        for cid in self.consts:
            if cid.endswith(".ledger_sqlite._COLUMNS") and (t := self.const_type(cid)):
                columns = {k: _strings(v) for k, v in t[1].items()}
        for s in ast.walk(init.node):
            if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Attribute) and s.target.attr in self.maps:
                name, unit = s.target.attr, self.maps[s.target.attr]
                facts = {"columns": ["id", "payload", *columns.get(name, ())]}
                if unit and unit[0] == "inst":
                    facts["model"] = unit[1]
                self.add(
                    Element(
                        f"table:{name}",
                        "ledger table",
                        name,
                        init.module.file,
                        s.lineno,
                        s.end_lineno,
                        _doc(s, lines),
                        init.module.id,
                        _source(s, lines),
                        facts,
                    )
                )
        for f in self.funcs.values():
            if f.module.name.endswith("ledger_sqlite") and not f.module.test:
                text = _source(f.node, f.module.text.splitlines())
                for name in re.findall(r"CREATE (?:TABLE|VIEW) (?:IF NOT EXISTS )?(\w+) (?:AS|\()", text):
                    if f"table:{name}" not in self.elements:
                        self.add(
                            Element(
                                f"table:{name}",
                                "ledger table",
                                name,
                                f.module.file,
                                f.node.lineno,
                                f.node.end_lineno,
                                "",
                                f.module.id,
                                text,
                                {},
                            )
                        )

        for f in self.funcs.values():
            text = _source(f.node, f.module.text.splitlines()) if not f.module.test else ""
            for verb, name in re.findall(r"\b(FROM|INTO|TABLE|VIEW|UPDATE) (\w+)", text):
                if f"table:{name}" in self.elements:
                    self.edge(f.id, "reads" if verb == "FROM" else "mutates", f"table:{name}", f.node.lineno)

    def _accessor_reads(self) -> None:
        """Asking `cfg.backend_has_creds` reads the keys that it reads."""
        home = self.config_init.rpartition(".")[0]
        named: dict[str, list[str]] = defaultdict(list)
        for e in self.edges:
            if e.kind == "reads" and e.dst.startswith("toggle:") and e.src.startswith(f"{home}."):
                named[e.src].append(e.dst)
        for e in self.edges:
            if e.kind == "calls" and e.dst in named and e.src not in named:
                for toggle in named[e.dst]:
                    self.edge(e.src, "reads", toggle, e.line, e.guard)

    def _states(self) -> None:
        if self.post_state:
            cls = self.classes[self.post_state]
            lines = cls.module.text.splitlines()
            for s in cls.node.body:
                if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name):
                    name = s.targets[0].id
                    self.add(
                        Element(
                            f"state:{name}",
                            "post state",
                            name,
                            cls.module.file,
                            s.lineno,
                            s.end_lineno,
                            _doc(s, lines),
                            cls.module.id,
                        )
                    )
        within = {
            t["function"]: t
            for t in self.transitions
            if self.funcs.get(t["function"]) and self.funcs[t["function"]].cls == self.ledger
        }
        for e in self.edges:
            if (
                e.kind == "calls"
                and e.dst in within
                and e.src not in within
                and not self.elements[e.src].facts.get("test")
            ):
                inner = within[e.dst]
                self.transitions.append({**inner, "function": e.src, "line": e.line, "via": e.dst.rpartition(".")[2]})
        for t in self.transitions:
            for name in {*t["from"], *t["to"]} & {"any", "new"}:
                if f"state:{name}" not in self.elements:
                    text = (
                        "The guards around this change do not name a state."
                        if name == "any"
                        else "Not a state: the post is created here."
                    )
                    self.add(Element(f"state:{name}", "post state", name, doc=text, facts={"pseudo": True}))
            for a in t["from"]:
                for b in t["to"]:
                    self.edge(f"state:{a}", "transitions", f"state:{b}", t["line"])

    def _sites(self) -> None:
        """Fill in what a call site alone could not say: its URL or program, and each file's definition."""
        for eid, fid, param in self.pending:
            e = self.elements[eid]
            values = self._handed(fid, param)
            if e.kind == "subprocess":
                found = sorted({p for t in values if (p := self.program(t))})
                if found:
                    e.name = ", ".join(found)
            else:
                urls = sorted({_glob(s) for t in values for s in _strings(t) if "/" in s})
                if urls:
                    e.facts["urls"] = urls[:12]
        for e in self.elements.values():
            if e.kind in EXTERNAL:
                self._name_external(e)
        self._place_stores()

    def _handed(self, fid: str, param: str, seen: frozenset[tuple[str, str]] = frozenset()) -> list[Type]:
        """What the callers hand to this parameter, through any number of functions that only pass it on."""
        out: list[Type] = []
        for passed in self.passed.get(fid, ()):
            t = passed.get(param)
            if t and t[0] == "param" and (fid, param) not in seen:
                out += self._handed(t[1], t[2], seen | {(fid, param)})
            elif t and t[0] != "param":
                out.append(t)
        return out

    def _name_external(self, e: Element) -> None:
        """The outside system behind a call, and the briefs and documents that write about it."""
        if e.kind == "http call":
            urls = e.facts.get("urls") or [_glob(e.facts["url"])]
            found = {system for host, system in HOSTS for u in urls if host in u}
            e.facts["system"] = ", ".join(sorted(found)) or (
                "Sentry" if "SENTRY" in e.facts["url"] else "chosen at run time"
            )
            e.facts["url"] = " · ".join(urls)
            e.name = f"{e.facts['method']} {e.facts['system']}"
        else:
            e.facts["system"] = e.name
        words = [w for system, w in BRIEF_WORDS.items() if system in e.facts["system"]] or [
            re.escape(e.facts["system"].split(",")[0].split()[-1])
        ]
        pattern = re.compile(rf"\b(?:{'|'.join(words)})", re.I)
        for key, folder, most in (("briefs", ".orchestration/briefs/", 99), ("docs", "docs/", 3)):
            said = {
                f: len(pattern.findall(t)) for f, t in self.texts.items() if f.startswith(folder) and f.endswith(".md")
            }
            e.facts[key] = [f for f, n in sorted(said.items(), key=lambda x: (-x[1], x[0])) if n][:most]

    def _place_stores(self) -> None:
        """Each file's element stands where its path is defined."""
        for path, (owner, stmt) in self.path_defs.items():
            inner = any(other.startswith(f"{path}/") for other in self.path_defs)
            if not inner and f"store:{path}" not in self.elements:  # opened through a value we lost track of
                self.store(path, owner, stmt.lineno)
                self.edge(owner, "reads", f"store:{path}", stmt.lineno)
        for eid, e in self.elements.items():
            if e.kind in STORES and eid.startswith("store:") and (found := self.path_defs.get(e.name)):
                owner, stmt = found
                home = self.elements[owner]
                lines = self.texts[home.file].splitlines()
                e.file, e.line, e.end, e.module = home.file, stmt.lineno, stmt.end_lineno, home.module
                e.doc = _doc(stmt, lines)
                e.source = (
                    home.source
                    if owner != self.config_init and home.kind in ("function", "method")
                    else _source(stmt, lines)
                )

    # ---- the command line ----
    def _commands(self) -> None:
        for f in [f for f in self.funcs.values() if not f.module.test]:
            if "add_parser" in {
                x.func.attr for x in ast.walk(f.node) if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute)
            }:
                self._parser(f)
        scripts = (
            tomllib.loads(self.texts["pyproject.toml"]).get("project", {}).get("scripts", {})
            if "pyproject.toml" in self.texts
            else {}
        )
        mains = [
            t[1] for target in scripts.values() if (t := self.resolve(target.replace(":", "."))) and t[0] == "func"
        ]
        commands = [e for e in self.elements.values() if e.kind == "cli command"]
        top = {next(iter(a)) for a in self.command_args.values() if a}
        chooses = [
            e
            for e in self.edges
            if e.kind == "calls" and any(w and g[0] == "cmp" and _names_in(g, "arg") & top for g, w in e.guard)
        ]
        for e in commands:
            args = self.command_args[e.id]
            handlers = [e.facts.pop("func")] if "func" in e.facts else []
            handlers = handlers or [
                c.dst for c in chooses if self.elements[c.dst].kind == "function" and is_open(c, {}, args)
            ]
            if handlers:
                e.facts["handler"] = handlers[0]
                e.source = self.elements[handlers[0]].source
                e.doc = e.doc or self.elements[handlers[0]].doc
            for fid in [*handlers[:1], *mains]:
                self.edge(e.id, "calls", fid, e.line, (), PASSES_ARGS)
        for owner, words, line in self.cli_calls:
            if found := self._command_for(words):
                self.edge(owner, "runs", found[0], line)

    def _parser(self, f: Func) -> None:
        """One function's `add_parser` tree, read statement by statement."""
        tree = CommandTree(self, f)
        for s in ast.walk(f.node):
            call = s.value if isinstance(s, ast.Assign | ast.Expr) else None
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
                var = s.targets[0].id if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name) else ""
                tree.read(call, var, _short(call.func.value))
        for path in tree.group - {()}:  # `fanops daemon` alone only prints usage: its subcommands are the commands
            del self.elements[f"cli:{' '.join(path)}"]
            del self.command_args[f"cli:{' '.join(path)}"]

    def _command_for(self, words: list[str]) -> tuple[str, dict[str, Any]] | None:
        """The subcommand an argument list runs, with what its flags settle."""
        path: list[str] = []
        for w in words:
            if not w.startswith("-") and any(c.startswith("cli:" + " ".join([*path, w])) for c in self.command_args):
                path.append(w)
        eid = f"cli:{' '.join(path)}"
        if eid not in self.command_args:
            return None
        switches = [o for o in self.elements[eid].facts["options"] if o["action"] == "store_true"]
        return eid, {
            **self.command_args[eid],
            **{o["dest"]: any(w in o["name"].split() for w in words) for o in switches},
        }

    # ---- processes ----
    def _agents(self) -> None:
        """The launchd agents: the dict each plist is written from, and the command it starts."""
        for f in [f for f in self.funcs.values() if not f.module.test]:
            for d in ast.walk(f.node):
                keys = (
                    {k.value: v for k, v in zip(d.keys, d.values, strict=True) if isinstance(k, ast.Constant)}
                    if isinstance(d, ast.Dict)
                    else {}
                )
                if not {"Label", "ProgramArguments"} <= keys.keys():
                    continue
                walker = Walker(self, f.module, f.id, quiet=True)
                walker.function(f, {})
                label = (_strings(walker.typeof(keys["Label"])) or ["?"])[0]
                words = [s for x in keys["ProgramArguments"].elts for s in _strings(walker.typeof(x))]
                home = self.elements[f.id]
                facts = {
                    "writer": f.id,
                    "program": _short(keys["ProgramArguments"], 200),
                    "keep_alive": _short(keys["KeepAlive"]) if "KeepAlive" in keys else "",
                    "interval": _short(keys["StartInterval"]) if "StartInterval" in keys else "",
                }
                if plist := self.live.agents.get(label):
                    env = {k: self.shown(k, str(v)) for k, v in (plist.get("EnvironmentVariables") or {}).items()}
                    facts["installed"] = {
                        "program": " ".join(plist.get("ProgramArguments", [])),
                        "interval": f"every {plist['StartInterval']} s" if "StartInterval" in plist else "kept alive",
                        "env": env,
                    }
                e = self.add(
                    Element(
                        f"launchd:{label}",
                        "launchd agent",
                        label,
                        home.file,
                        f.node.lineno,
                        f.node.end_lineno,
                        home.doc,
                        home.module,
                        home.source,
                        facts,
                    )
                )
                for key in ("StandardOutPath", "StandardErrorPath"):
                    if key in keys and (t := walker.typeof(keys[key])) and t[0] == "path":
                        self.store(_store_name(t[1]), f.id, keys[key].lineno)
                        self.edge(e.id, "writes", f"store:{_store_name(t[1])}", keys[key].lineno)
                if found := self._command_for(words):
                    self.edge(e.id, "runs", found[0], d.lineno, (), PASSES_ARGS)
                    self.agent_args[e.id] = found[1]

    def _processes(self) -> None:
        for f, text in self.texts.items():
            lines = text.splitlines()
            if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", f):
                self._workflow(f, text, lines)
            elif f.endswith(".sh"):
                doc = " ".join(ln.lstrip("# ").strip() for ln in lines[1:8] if ln.startswith("#"))
                facts = {"lines": len(lines)}
                e = self.add(Element(f"shell:{f}", "shell script", f, f, 1, len(lines), doc, "", text, facts))
                self._runs(e.id, text, 1)
        self._git_hooks(".pre-commit-config.yaml")
        self._make_targets("Makefile")
        self._agent_hooks(".claude/settings.json")

    def _git_hooks(self, f: str) -> None:
        if f in self.texts:
            root = yaml.compose(self.texts[f])
            for hook in [h for repo in _get(root, "repos").value for h in _get(repo, "hooks").value]:
                self._block(hook, f, "hook", "git hook", _get(hook, "id").value)

    def _make_targets(self, f: str) -> None:
        lines = self.texts.get(f, "").splitlines()
        for i, line in enumerate(lines):
            found = re.match(r"([a-z][\w-]*):(?!=)", line)
            if not found:
                continue
            end = next((j for j in range(i + 1, len(lines)) if not lines[j].startswith("\t")), len(lines))
            recipe = "\n".join(lines[i:end])
            above = i
            while above and lines[above - 1].startswith("#"):
                above -= 1
            e = self.add(
                Element(
                    f"make:{found[1]}",
                    "make target",
                    found[1],
                    f,
                    i + 1,
                    end,
                    " ".join(ln.lstrip("# ") for ln in lines[above:i]),
                    "",
                    recipe,
                    {"command": recipe.partition("\n")[2].strip()},
                )
            )
            self._runs(e.id, recipe, i + 1)

    def _agent_hooks(self, f: str) -> None:
        text = self.texts.get(f, "{}")
        for event, entries in json.loads(text).get("hooks", {}).items():
            line = next((i for i, ln in enumerate(text.splitlines(), 1) if f'"{event}"' in ln), 1)
            for entry, hook in [(e, h) for e in entries for h in e["hooks"]]:
                name = f"{event} {entry.get('matcher', '*')}"
                e = self.add(
                    Element(
                        f"agent-hook:{name}",
                        "agent hook",
                        name,
                        f,
                        line,
                        line,
                        hook.get("description", ""),
                        "",
                        json.dumps(entry, sort_keys=True),
                        {"command": hook["command"], "timeout": hook.get("timeout")},
                    )
                )
                self._runs(e.id, hook["command"], line)

    def _block(self, node: yaml.Node, f: str, prefix: str, kind: str, name: str) -> Element:
        """A mapping in a YAML file as an element: its own lines are its source."""
        lines = self.texts[f].splitlines()
        first, last = node.start_mark.line, node.end_mark.line
        source = "\n".join(lines[first:last]).rstrip()
        plain = yaml.safe_load(yaml.serialize(node))
        entry = plain.get("entry") or ""
        facts = {k: plain[k] for k in ("name", "entry", "files", "stages", "types_or", "types") if plain.get(k)}
        above = lines[first].partition("#")[2].strip()
        e = self.add(Element(f"{prefix}:{name}", kind, name, f, first + 1, last, above, "", source, facts))
        self._runs(e.id, entry, first + 1)
        return e

    def _workflow(self, f: str, text: str, lines: list[str]) -> None:
        root = yaml.compose(text)
        plain = yaml.safe_load(text)
        triggers = plain.get("on", plain.get(True, {}))  # YAML 1.1 reads a bare `on` as true
        name = f.rpartition("/")[2]
        facts = {
            "title": plain.get("name", ""),
            "triggers": sorted(triggers) if isinstance(triggers, dict | list) else [triggers],
        }
        if isinstance(triggers, dict) and triggers.get("schedule"):
            facts["schedule"] = [x["cron"] + " UTC" for x in triggers["schedule"]]
        doc = " ".join(ln.lstrip("# ").strip() for ln in lines[:12] if ln.startswith("#"))
        source = _unpinned(text)
        flow = self.add(Element(f"workflow:{name}", "workflow", name, f, 1, len(lines), doc, "", source, facts))
        for key, node in _get(root, "jobs").value:
            job = plain["jobs"][key.value]
            first, last = key.start_mark.line, node.end_mark.line
            steps = [s.get("name") or s.get("uses") or s.get("run", "") for s in job.get("steps", ())]
            facts = {
                "title": job.get("name", ""),
                "runs_on": job.get("runs-on", ""),
                "timeout": job.get("timeout-minutes"),
                "steps": steps,
            }
            if job.get("continue-on-error"):
                facts["advisory"] = True
            source = _unpinned("\n".join(lines[first:last]).rstrip())
            e = self.add(
                Element(
                    f"job:{name}/{key.value}",
                    "workflow job",
                    f"{name} / {key.value}",
                    f,
                    first + 1,
                    last,
                    "",
                    "",
                    source,
                    facts,
                )
            )
            self.edge(flow.id, "runs", e.id, first + 1)
            self._runs(e.id, "\n".join(ln for ln in lines[first:last] if not ln.lstrip().startswith("#")), first + 1)

    def _runs(self, src: str, command: str, line: int) -> None:
        """What a shell command starts that the map knows."""
        for f in re.findall(r"[\w./-]+\.(?:py|sh)\b", command):
            f = f.removeprefix("./").removeprefix("CLAUDE_PROJECT_DIR/").lstrip("/")
            module = next(
                (m for m in self.modules.values() if m.file == f or (f.startswith(".") and m.file.endswith(f))), None
            )
            if module and module.test:
                self.edge(src, "tests", module.id, line)
            elif module:
                self.edge(src, "runs", module.id, line)
            elif f in self.texts:
                self.edge(src, "runs", f"shell:{f}", line)
        for words in re.findall(r"\bfanops ([a-z][\w-]*(?: [a-z][\w-]*)?)", command):
            if found := self._command_for(words.split()):
                self.edge(src, "runs", found[0], line)
        if "pre-commit run" in command:
            for e in self.elements.values():
                if e.kind == "git hook":
                    self.edge(src, "runs", e.id, line)
        if "lint-imports" in command:
            self.edge(src, "runs", "contracts", line)

    def _contracts(self) -> None:
        text = self.texts.get("pyproject.toml", "")
        blocks = re.findall(r"^\[\[tool\.importlinter\.contracts\]\]\n(?:(?!^\[).*\n?)*", text, re.M)
        listed = tomllib.loads(text).get("tool", {}).get("importlinter", {}).get("contracts", []) if text else []
        for contract, block in zip(listed, blocks, strict=True):
            line = text[: text.index(block)].count("\n") + 1
            facts = {k: v for k, v in contract.items() if k != "name"}
            e = self.add(
                Element(
                    f"contract:{contract['name']}",
                    "import contract",
                    contract["name"],
                    "pyproject.toml",
                    line,
                    line + block.count("\n"),
                    "",
                    "",
                    block.rstrip(),
                    facts,
                )
            )
            self.contracts.append(e)
        for key in [k for k in self._edges if k[2] == "contracts"]:
            edge = self._edges.pop(key)
            for e in self.contracts:
                self.edge(edge.src, "runs", e.id, edge.line)

    def rule_for(self, src: str, dst: str) -> tuple[str, str] | None:
        """How the import contracts judge one module importing another: (contract, allowed | exception | breaks it)."""

        def covers(pattern: str, name: str) -> bool:
            return re.fullmatch(re.escape(pattern).replace(r"\*\*", r".+").replace(r"\*", r"[^.]+"), name) is not None

        for e in self.contracts:
            f = e.facts
            forbidden = any(dst == m or dst.startswith(f"{m}.") for m in f.get("forbidden_modules", ()))
            within = any(src == m or src.startswith(f"{m}.") for m in f.get("source_modules", ()))
            if (
                forbidden
                and within
                and not any(src == m or src.startswith(f"{m}.") for m in f.get("forbidden_modules", ()))
            ):
                pairs = {k: [x.split(" -> ") for x in f.get(k, ())] for k in ("allowed_imports", "ignored_imports")}
                if any(
                    covers(a, src) and (covers(b, dst) or covers(b.removesuffix(".**"), dst))
                    for a, b in pairs["allowed_imports"]
                ):
                    return e.id, "allowed"
                if any(
                    covers(a, src) and (covers(b, dst) or dst.startswith(f"{b}.")) for a, b in pairs["ignored_imports"]
                ):
                    return e.id, "exception"
                return e.id, "breaks it"
        return None

    # ---- the daemon tick ----
    def _tick(self) -> None:
        homes = {f.id: f.module for f in self.funcs.values()} | {i: module for i, (_, module) in self.consts.items()}
        by_name = {i.partition(":")[2].partition(".")[2]: i for i, module in homes.items() if not module.test}
        spine = [by_name[n] for n in TICK_SPINE if n in by_name]
        if len(spine) != len(TICK_SPINE):
            return
        order = 0

        def expand(fid: str) -> None:
            nonlocal order
            calls = [e for e in self.edges if e.src == fid and e.kind in ("calls", "uses")]
            for e in sorted(calls, key=lambda e: e.line):
                target = self.elements[e.dst]
                if e.dst in spine:
                    expand(e.dst)
                    continue
                home = target.module.rpartition(".")[2]
                plain = target.name.rpartition(".")[2]
                if target.kind not in ("function", "method"):
                    continue
                if fid not in self.consts and (home in TICK_PLUMBING_MODULES or plain in TICK_PLUMBING):
                    continue
                order += 1
                switches = sorted(
                    set().union(*(_names_in(g, "env") | _names_in(g, "raw") for g, _ in e.guard)) if e.guard else ()
                )
                facts = {"order": order, "called_from": fid, "line": e.line, "calls": e.dst, "switches": switches}
                stage = self.add(
                    Element(
                        f"tick:{plain}",
                        "tick stage",
                        plain,
                        target.file,
                        target.line,
                        target.end,
                        target.doc,
                        target.module,
                        target.source,
                        facts,
                    )
                )
                self.edge(fid, "runs", stage.id, e.line, e.guard)
                self.edge(stage.id, "calls", e.dst, e.line)

        expand(spine[0])

    # ---- tests, packages, everything else that is tracked ----
    def _tests(self) -> None:
        for f in self.funcs.values():
            for mark, name in PLUGIN_FIXTURES.items():
                marked = any(d.startswith(mark) for d in self.elements[f.id].facts.get("decorators", ()))
                if marked and (fixture := self.fixture(name, f.module)):
                    self.edge(f.id, "uses", fixture, f.node.lineno)
        for module in self.modules.values():
            if module.test:
                for f in self.funcs.values():
                    if (
                        f.module is module
                        and f.id in self.elements
                        and "autouse=True" in " ".join(self.elements[f.id].facts.get("decorators", ()))
                    ):
                        self.elements[f.id].facts["autouse"] = True

    def _packages(self) -> None:
        held: dict[str, list[str]] = defaultdict(list)
        for m in self.modules.values():
            held[self.elements[m.id].facts["package"]].append(m.id)
        for name, ids in held.items():
            init = self.elements.get(f"module:{name}")
            file = str(Path(self.elements[ids[0]].file).parent)
            facts = {"modules": len(ids), "lines": sum(self.elements[i].facts["lines"] for i in ids)}
            if self.elements[ids[0]].facts.get("test"):
                facts["test"] = True
            self.add(
                Element(
                    f"package:{name}",
                    "package",
                    name,
                    init.file if init else file,
                    1,
                    1,
                    init.doc if init else "",
                    "",
                    "",
                    facts,
                )
            )

    def _leftover_files(self) -> None:
        held = {e.file for e in self.elements.values() if e.kind not in ("package",)}
        for f in self.files:
            if f not in held or f in ("pyproject.toml", ".claude/settings.json"):
                text = self.texts.get(f, "")
                first = next(
                    (ln.strip("#<!-> ").strip() for ln in text.splitlines()[:5] if ln.strip("#<!-> ").strip()), ""
                )
                self.add(
                    Element(
                        f"file:{f}",
                        "file",
                        f,
                        f,
                        1,
                        text.count("\n") + 1,
                        first[:300] if not f.endswith(".json") else "",
                        "",
                        "",
                        {"lines": text.count("\n") + 1},
                    )
                )

    def _rendered(self, route: str) -> list[str]:
        """The templates a route renders: the nearest ones along its handler's calls."""
        calls: dict[str, list[Edge]] = self._calls_from
        level, seen = {route}, {route}
        for _ in range(4):
            found = sorted({e.dst for src in level for e in calls.get(src, ()) if e.kind == "renders"})
            if found:
                return found
            level = {e.dst for src in level for e in calls.get(src, ()) if e.kind == "calls"} - seen
            seen |= level
        return []

    def _transactions(self) -> None:
        """Which maps each ledger site reads and changes, its own body's and those of the functions it hands the ledger to."""
        own: dict[str, dict[str, set]] = defaultdict(lambda: {"reads": set(), "mutates": set()})
        passes: dict[str, set[str]] = defaultdict(set)
        for e in self.edges:
            if e.dst.startswith("table:") and e.kind in ("reads", "mutates"):
                own[e.src][e.kind].add(e.dst.removeprefix("table:"))
            elif e.kind == "calls" and e.flags & PASSES_LEDGER:
                passes[e.src].add(e.dst)
        changed = True
        while changed:
            changed = False
            for src, callees in passes.items():
                for callee in callees:
                    for kind in ("reads", "mutates"):
                        new = own[callee][kind] - own[src][kind] if callee in own else set()
                        if new:
                            own[src][kind] |= new
                            changed = True
        regions = {(r["function"], r["line"]): r for r in self.regions}
        for t in self.transactions:
            if region := regions.get((t["function"], t["line"])):
                for kind in ("reads", "mutates"):
                    t[kind] = sorted(region[kind].union(*(own[c][kind] for c in region["callees"] if c in own)))
            elif t["call"] == "Ledger.load":
                t["reads"] = sorted(own[t["function"]]["reads"])

    # ---- live values ----
    def is_secret(self, name: str) -> bool:
        """By its name, in any case; and any name that no code of ours declares or reads."""
        known = f"toggle:{name}" in self.elements or name in ("PATH", "HOME")
        return not known or any(w in name.upper() or name.upper().endswith(w) for w in self.secret_words)

    def shown(self, name: str, value: str) -> str:
        return "set" if self.is_secret(name) or re.search(r"://[^/\s]*@", value) else value

    def _live(self) -> None:
        values = self.live.values
        for e in self.elements.values():
            if e.kind == "toggle":
                raw = values.get(e.name, "")
                e.facts["live"] = self.shown(e.name, raw) if raw else "unset"
                if "on_by_default" in e.facts:
                    value = truth(("env", e.name, e.facts["on_by_default"]), values, None)
                    e.facts["effective"] = "on" if value is True else "off" if value is False else "unknown"
            elif e.kind == "ledger table" and e.name in self.live.rows:
                e.facts["rows"] = self.live.rows[e.name]
            elif e.kind == "post state" and not e.facts.get("pseudo") and "posts" in self.live.rows:
                e.facts["posts"] = self.live.rows["posts"]["states"].get(e.name, 0)
        declared = {e.name for e in self.elements.values() if e.kind == "toggle"}
        named = " ".join(m.text for m in self.modules.values() if m.file.startswith("src/"))
        unread = (n for n in values if n not in declared and n not in ("PATH", "HOME"))
        self.leftover_env = sorted(n for n in unread if not re.search(rf"\b{re.escape(n)}\b", named))
        exact = {(e.facts["stage"], e.facts["outcome"]): e for e in self.elements.values() if e.kind == "log event"}
        patterns = [
            e
            for e in self.elements.values()
            if e.kind == "log event"
            and "*" in e.name
            and re.sub(r"[*:\s]", "", e.facts["outcome"].replace("_failed", ""))
        ]
        for (stage, outcome), (n, last) in self.live.events.items():
            name, written = f"{stage}/{outcome}", self.elements.get(f"log:{stage}/*")
            e = exact.get((stage, outcome)) or next(
                (
                    p
                    for p in patterns
                    if fnmatch.fnmatchcase(stage, p.facts["stage"]) and fnmatch.fnmatchcase(outcome, p.facts["outcome"])
                ),
                None,
            )
            if e is None and written is None:
                self.history += 1  # no code writes it any more
                continue
            if e is None:  # one word of an event whose word comes from a variable: the same line writes it
                facts = {"stage": stage, "outcome": outcome}
                home = (written.file, written.line, written.end, "", written.module)
                e = self.add(Element(f"log:{name}", "log event", name, *home, facts=facts))
                for w in [w for w in self.edges if w.kind == "logs" and w.dst == written.id]:
                    self.edge(w.src, "logs", e.id, w.line, w.guard)
            elif e.name != name:
                e.facts.setdefault("seen_as", []).append(f"{name}: {n:,} in {LOG_WINDOW_DAYS} days, last {last[:10]}")
            e.facts["count"] = e.facts.get("count", 0) + n
            e.facts["last"] = max(e.facts.get("last", ""), last)

    # ---- reachability and verdicts ----
    def is_off(self, name: str) -> bool:
        """The toggle does nothing today: a switch that reads as off, or a key that is missing. A text or a number that
        is not set is not off: the code that reads it has a default."""
        facts = self.elements[f"toggle:{name}"].facts
        if "effective" in facts:
            return facts["effective"] == "off"
        return facts["live"] == "unset" and facts.get("secret", False)

    def is_on(self, name: str, env: dict[str, str]) -> bool:
        toggle = self.elements.get(f"toggle:{name}")
        said = toggle.facts.get("effective") if toggle else None
        return said == "on" if said else bool(env.get(name))

    def judge(self) -> None:
        self._live()
        for e in self._edges.values():
            if e.kind in REACH and e.dst in self.elements:
                self.out[e.src].append(e)
        env = self.live.values if self.live.env else None  # without the live settings, no switch is known to be off
        entries = [e.id for e in self.elements.values() if e.kind in ("launchd agent", *ENTRY)]
        for eid in entries:
            args = self.agent_args.get(eid) or self.command_args.get(eid)
            self.reach[eid] = self._search([eid], args, env)
        production = [i for i in entries if self.elements[i].kind in ("launchd agent", "route")]
        live = set().union(*(self.reach[i] for i in production)) if production else set()
        started = [
            m.id
            for m in self.modules.values()
            if not m.test and re.search(r'^if __name__ == "__main__":', m.text, re.M)
        ]
        by_hand = [
            e.id
            for e in self.elements.values()
            if (e.kind in PROCESS and e.kind != "launchd agent") or e.kind == "shell script"
        ]
        commands = [i for i in entries if self.elements[i].kind == "cli command"]
        self.starts = {*production, *commands, *by_hand, *started}
        manual = set().union(
            *(self.reach[i] for i in commands), self._search([*by_hand, *started], {"__main__": True}, env)
        )
        ungated: set[str] = set()
        for eid in [*production, *commands]:
            ungated |= self._search([eid], self.agent_args.get(eid) or self.command_args.get(eid), None).keys()
        ungated |= self._search([*by_hand, *started], {"__main__": True}, None).keys()
        roots = [
            e.id
            for e in self.elements.values()
            if e.kind == "test" or e.facts.get("autouse") or (e.facts.get("test") and e.name.startswith("pytest_"))
        ]
        tested = self._search([*roots, *(m.id for m in self.modules.values() if m.test)], None, None)
        reads_off = {
            k[0]
            for k in self._edges
            if k[1] == "reads" and k[2].startswith("toggle:") and k[2] in self.elements and self.is_off(k[2][7:])
        }
        for e in self.elements.values():
            if e.kind == "file" or not e.file or e.facts.get("pseudo"):
                continue
            if e.facts.get("test"):  # the first three rules are about the product; a test helper can still be dead
                helper = e.kind in ("function", "method", "constant", *CLASSES)
                e.verdict = "unreached" if helper and e.id not in tested else "test-only"
            elif e.id in live:
                e.verdict = "live"
            elif e.id in ungated and (e.id in reads_off or e.id not in manual):
                e.verdict = "gated-off"  # with no entry point at all, a toggle is not what keeps it off
            elif e.id in manual:
                e.verdict = "manual"
            else:
                e.verdict = "test-only" if e.id in tested else "unreached"
        self._name_gates([*production, *commands, *by_hand, *started], self.live.values)
        self._roll_up()
        self.ways = {i.partition(":")[2]: self.reach[i] for i in entries if self.elements[i].kind == "launchd agent"}
        self.ways["route"] = self._search([i for i in entries if self.elements[i].kind == "route"], None, env)
        self.ways["command"] = {}
        for i in commands:
            for eid, came in self.reach[i].items():
                self.ways["command"].setdefault(eid, came)
        self.ways["test"] = tested

    def _search(self, starts: list[str], args: dict[str, Any] | None, env: dict[str, str] | None) -> dict[str, str]:
        """Breadth first over what each element calls and touches. `env` None ignores every toggle."""
        came = {s: s for s in starts}
        todo = deque((s, args) for s in starts)
        seen = {(s, args is not None) for s in starts}
        started = {"__main__": True}
        while todo:
            node, given = todo.popleft()
            for e in self.out.get(node, ()):
                if e.guard and not self._lets_through(e, given, env):
                    continue
                then = (
                    started
                    if e.kind == "runs" and e.dst.startswith("module:")
                    else given
                    if e.flags & PASSES_ARGS
                    else None
                )
                if (e.dst, then is not None) in seen:
                    continue
                seen.add((e.dst, then is not None))
                came.setdefault(e.dst, node)
                todo.append((e.dst, then))
                touched = self.elements[e.dst]
                home = "" if touched.kind in ("toggle", "log event", *STORES) else touched.module
                if home and home != e.dst and home not in came:
                    came[home] = e.dst
                    seen.add((home, False))
                    todo.append((home, None))
        return came

    def _lets_through(self, edge: Edge, args: dict[str, Any] | None, env: dict[str, str] | None) -> bool:
        """A switch that is off closes what waits for it. One that is on closes nothing: it can be turned off again."""
        if env is not None:
            if is_open(edge, env, args):
                return True
            shut = closing_toggles(edge, env)
            if not shut or not all(self.is_on(n, env) for n in shut):
                return False
        return self._open_without_env(edge, args)

    @staticmethod
    def _open_without_env(edge: Edge, args: dict[str, Any] | None) -> bool:
        for g, wanted in edge.guard:
            if not _names_in(g, "env") and not _names_in(g, "raw"):
                value = truth(g, {}, args)
                if value is not UNKNOWN and bool(value) != wanted:
                    return False
        return True

    def _name_gates(self, entries: list[str], env: dict[str, str]) -> None:
        """The toggles between each gated-off element and the entry point it is fewest closed switches away from."""
        best: dict[str, frozenset] = {eid: frozenset() for eid in entries}
        todo = deque(entries)
        while todo:
            node = todo.popleft()
            for e in self.out.get(node, ()):
                gates = best[node] | closing_toggles(e, env)
                if e.dst not in best or len(gates) < len(best[e.dst]):
                    best[e.dst] = gates
                    todo.append(e.dst) if gates != best[node] else todo.appendleft(e.dst)
        for k in self._edges:
            if k[1] == "reads" and k[2].startswith("toggle:") and k[2] in self.elements and self.is_off(k[2][7:]):
                best[k[0]] = best.get(k[0], frozenset()) | {k[2][7:]}
        for eid, gates in best.items():
            if self.elements[eid].verdict == "gated-off":
                self.elements[eid].facts["gates"] = sorted(gates)

    def _roll_up(self) -> None:
        """A class is as alive as its liveliest method, a module as its liveliest member, a package as its liveliest module."""
        best: dict[str, int] = {}

        def note(eid: str, verdict: str) -> None:
            if verdict:
                best[eid] = min(best.get(eid, 9), VERDICTS.index(verdict))

        for f in self.funcs.values():
            if f.cls:
                note(f.cls, self.elements[f.id].verdict)
        for cid in self.classes:
            note(cid, self.elements[cid].verdict)
            self.elements[cid].verdict = VERDICTS[best[cid]]
        for e in self.elements.values():
            if e.kind in ("function", "method", "test", "constant", "error set", *CLASSES):
                note(e.module, e.verdict)
        for m in self.modules.values():
            e = self.elements[m.id]
            e.verdict = VERDICTS[best.get(m.id, VERDICTS.index(e.verdict))]
            note(f"package:{e.facts['package']}", e.verdict)
        for e in self.elements.values():
            if e.kind == "package":
                e.verdict = VERDICTS[best[e.id]]


def _ours(t: Type) -> bool:
    if t is None:
        return False
    if t[0] in ("list", "dict", "ctx"):
        return _ours(t[1])
    if t[0] == "seq":
        return any(_ours(x) for x in t[1])
    return t[0] in ("inst", "class", "func", "path", "member")


def _bounded(node: ast.expr, bounds: dict[str, ast.expr]) -> ast.expr:
    """An annotation with the bound of each type parameter in its place."""
    if isinstance(node, ast.Name):
        return bounds.get(node.id, node)
    if bounds and isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Name):
        return ast.Subscript(node.value, _bounded(node.slice, bounds), node.ctx)
    return node


def _tells_more(found: Type, said: Type) -> bool:
    """Whether a function's body settles its result better than its annotation: a path, a text, one of our own things."""
    if found is None or said is None:
        return found is not None
    if _ours(found) or found[0] in ("str", "alts", "returns"):
        return True
    if found[0] in ("seq", "list", "dictlit", "dict") and said[0] in ("list", "dict", "seq"):
        return bool(found[1]) and None not in found[1] and _tells_more(_elem(found), _elem(said))
    return found[0] != "ext" and said[0] == "ext"


def imported(stmt: ast.Import | ast.ImportFrom, module: Module) -> dict[str, tuple[str, str]]:
    if isinstance(stmt, ast.Import):
        return {
            a.asname or a.name.split(".")[0]: ("import", a.name if a.asname else a.name.split(".")[0])
            for a in stmt.names
        }
    base = stmt.module or ""
    if stmt.level:
        parts = module.name.split(".")
        parts = parts[: len(parts) - stmt.level + module.file.endswith("__init__.py")]
        base = ".".join([*parts, *([base] if base else [])])
    return {a.asname or a.name: ("import", f"{base}.{a.name}") for a in stmt.names}


# Decorators that do not hand the function to somebody else to call.
# Annotations that hold one kind of thing, and the calls that give their first argument, or a part of it, back.
LISTS = {
    "Collection",
    "Generator",
    "Iterable",
    "Iterator",
    "List",
    "Sequence",
    "Tuple",
    "frozenset",
    "list",
    "set",
    "tuple",
}
COLLECTS = {
    *(
        f"builtins.{f}"
        for f in [
            "list",
            "tuple",
            "set",
            "frozenset",
            "sorted",
            "reversed",
            "iter",
            "next",
            "max",
            "min",
            "enumerate",
            "zip",
        ]
    ),
    "random.choice",
    "itertools.zip_longest",
}
PASS_ON = {
    "builtins.dict",
    "copy.copy",
    "copy.deepcopy",
    "dataclasses.replace",
    "typing.cast",
    "functools.partial",
    "importlib.reload",
}
PURE_DECORATORS = {
    "property", "cached_property", "setter", "deleter", "staticmethod", "classmethod", "contextmanager", "overload", "override",
    "abstractmethod", "wraps", "lru_cache", "cache", "dataclass", "runtime_checkable", "field_validator", "model_validator",
    "field_serializer", "total_ordering", "final", "fixture",
}  # fmt: skip
VERBS = ("get", "post", "put", "delete", "patch", "head")
# What pytest's `monkeypatch` and `unittest.mock` are called for: another thing in the place of the real one.
REPLACES = re.compile(
    r"(?:.+\.)?patch(?:\.object|\.dict|\.multiple)?|.+\.(?:setattr|delattr|setitem|delitem|setenv|delenv)"
    r"|(?!os\.|contextlib\.).+\.chdir"
)
MUTATORS = {"pop", "setdefault", "update", "clear", "popitem"}
PATH_READS = {
    "read_text",
    "read_bytes",
    "exists",
    "is_file",
    "is_dir",
    "stat",
    "iterdir",
    "glob",
    "rglob",
    "is_symlink",
}
PATH_WRITES = {"write_text", "write_bytes", "unlink", "touch", "rename", "replace", "rmdir"}
# Library calls that touch the file named by an argument: {name: ((argument index, what it does), ...)}.
FILE_CALLS = {
    "os.replace": ((0, "reads"), (1, "writes")),
    "os.rename": ((0, "reads"), (1, "writes")),
    "os.remove": ((0, "writes"),),
    "os.unlink": ((0, "writes"),),
    "os.truncate": ((0, "writes"),),
    "os.open": ((0, "writes"),),
    "os.path.exists": ((0, "reads"),),
    "os.path.getmtime": ((0, "reads"),),
    "os.path.getsize": ((0, "reads"),),
    "shutil.copy": ((0, "reads"), (1, "writes")),
    "shutil.copy2": ((0, "reads"), (1, "writes")),
    "shutil.copyfile": ((0, "reads"), (1, "writes")),
    "shutil.move": ((0, "writes"), (1, "writes")),
    "shutil.rmtree": ((0, "writes"),),
    "sqlite3.connect": ((0, "reads"), (0, "writes")),
    "dotenv.load_dotenv": ((0, "reads"),),
}
ATOMIC_WRITERS = {"write_json_atomic", "write_text_atomic", "write_bytes_atomic"}
FIXTURES = {
    "monkeypatch": "pytest.MonkeyPatch",
    "mocker": "pytest_mock.MockerFixture",
    "tmp_path": "pathlib.Path",
    "tmp_path_factory": "pytest.TempPathFactory",
    "capsys": "pytest.CaptureFixture",
    "capfd": "pytest.CaptureFixture",
    "caplog": "pytest.LogCaptureFixture",
    "request": "pytest.FixtureRequest",
    "recwarn": "pytest.WarningsRecorder",
}


def _of_text(method: str) -> Type:
    """What a string's method gives."""
    text = ("ext", "builtins.str")
    if method in ("split", "splitlines", "rsplit", "partition", "rpartition"):
        return ("list", text)
    return ("ext", "builtins.bool") if method.startswith(("is", "starts", "ends")) else text


def _each(t: Type) -> Type:
    """What a loop over this gives: of a dict its keys."""
    return ("ext", "builtins.str") if t and t[0] in ("dict", "dictlit", "map") else _elem(t)


def _elem(t: Type) -> Type:
    """What indexing this gives."""
    if t is None:
        return None
    if t[0] in ("str", "alts") or t == ("ext", "builtins.str"):
        return ("ext", "builtins.str")
    if t[0] == "ext":
        return ("ext", f"{t[1]}[]")
    if t[0] == "bound" and t[1][0] == "path" and t[2] == "parents":
        return ("ext", "pathlib.Path")
    if t[0] == "map":
        return t[2]
    if t[0] == "list":
        return t[1]
    if t[0] == "dictlit":
        return t[2]
    if t[0] == "seq":
        if t[1] and all(x and x[0] == "module" for x in t[1]):
            return ("alts", t[1])
        return next((x for x in t[1] if x is not None), None)
    return None


def _glob(text: str) -> str:
    """An f-string's text with its fields as `*`."""
    return re.sub(r"\*+", "*", re.sub(r"\{[^{}]*\}", "*", text))


def _store_name(path: str) -> str:
    """A path of the data tree as one name: fields read as `{}`, and a temporary file as the file it is about to replace."""
    path = re.sub(r"\{[^{}]*\}|%\(\w+\)[.\d]*s", "{}", path).removeprefix("MohFlow-FanOps").strip("/")
    path = re.sub(r"\.(tmp|part|importing|uploadpart)$", "", path)
    path = re.sub(r"\{\}(?:[_.-]*\{\})+", "{}", path)
    return path if re.search(r"\w", path) else ""


def _strings(t: Type) -> list[str]:
    if t is None:
        return []
    if t[0] == "str":
        return [t[1]]
    return [s for x in t[1] for s in _strings(x)] if t[0] in ("alts", "seq") else []


def _members(t: Type) -> set[str] | None:
    """The enum members a value can be, or None when that is not settled."""
    if t is None:
        return None
    if t[0] == "member":
        return set(t[2])
    if t[0] in ("seq", "alts"):
        parts = [_members(x) for x in t[1]]
        return set().union(*parts) if parts and None not in parts else None
    return None


class CommandTree:
    """The commands and options that one function gives to argparse."""

    def __init__(self, m: Map, f: Func) -> None:
        self.m, self.f = m, f
        self.at: dict[str, tuple[str, ...]] = {}  # parser variable -> its command path
        # add_subparsers variable -> (command path, dest). A function that is handed one adds its commands to it.
        self.subs: dict[str, tuple[tuple[str, ...], str]] = {a.arg: ((), "cmd") for a in f.node.args.args}
        self.dests: dict[tuple[str, ...], dict[str, Any]] = {(): {}}
        self.group: set[tuple[str, ...]] = set()  # commands that are nothing without one of their own
        self.source = _source(f.node, f.module.text.splitlines())

    def read(self, call: ast.Call, var: str, on: str) -> None:
        """`var = on.<method>(...)`."""
        method = call.func.attr
        if method == "ArgumentParser":
            self.at[var] = ()
        elif method == "add_subparsers":
            self.subs[var] = (self.at.get(on, ()), self.constant(call, "dest", "cmd"))
            if self.constant(call, "required", False):
                self.group.add(self.at.get(on, ()))
        elif method in ("add_mutually_exclusive_group", "add_argument_group"):
            self.at[var] = self.at.get(on, ())
        elif method == "add_parser" and on in self.subs and isinstance(call.args[0], ast.Constant):
            self.command(call, var, on)
        elif method == "add_argument" and self.at.get(on):
            self.option(call, on)
        elif method == "set_defaults" and self.at.get(on):
            for k in call.keywords:
                if k.arg == "func" and (t := self.m.named(_short(k.value), self.f.module)) and t[0] == "func":
                    self.m.elements[f"cli:{' '.join(self.at[on])}"].facts["func"] = t[1]

    @staticmethod
    def constant(call: ast.Call, name: str, default: Any = None) -> Any:
        return next(
            (k.value.value for k in call.keywords if k.arg == name and isinstance(k.value, ast.Constant)), default
        )

    def command(self, call: ast.Call, var: str, on: str) -> None:
        parent, dest = self.subs[on]
        path = self.at[var] = (*parent, call.args[0].value)
        self.dests[path] = {**self.dests[parent], dest: call.args[0].value}
        name = " ".join(path)
        e = Element(
            f"cli:{name}",
            "cli command",
            name,
            self.f.module.file,
            call.lineno,
            call.end_lineno,
            self.constant(call, "help", ""),
            self.f.module.id,
            self.source,
            {"options": []},
        )
        self.m.add(e)
        self.m.command_args[e.id] = self.dests[path]

    def option(self, call: ast.Call, on: str) -> None:
        e = self.m.elements[f"cli:{' '.join(self.at[on])}"]
        names = [a.value for a in call.args if isinstance(a, ast.Constant)]
        told, action = self.constant(call, "help", "") or "", self.constant(call, "action", "")
        option = {"name": " ".join(names), "help": told, "action": action}
        for k in call.keywords:
            if k.arg in ("default", "type", "choices"):
                option[k.arg] = _short(k.value, 80)
            if k.arg == "type" and (t := self.m.named(_short(k.value), self.f.module)) and t[0] == "func":
                self.m.edge(e.id, "calls", t[1], call.lineno)
        option["dest"] = self.constant(call, "dest") or names[-1].lstrip("-").replace("-", "_")
        e.facts["options"].append(option)


def _collected(name: str, args: list[Type]) -> Type:
    """What `list(x)`, `next(x)`, `enumerate(x)` or `zip(x, y)` give."""
    first = args[0] if args else None
    if name in ("builtins.next", "builtins.max", "builtins.min", "random.choice"):
        return _each(first)
    if name == "builtins.enumerate":
        return ("list", ("seq", [("ext", "builtins.int"), _each(first)]))
    if name in ("builtins.zip", "itertools.zip_longest"):
        return ("list", ("seq", [_each(a) for a in args]))
    return first if first and first[0] == "seq" else ("list", _each(first))


class Walker:
    """Reads one body in order: infers types as it goes and records what each expression calls, reads and writes.

    `quiet` records nothing; it is how a return value, an attribute or a constant gets its type."""

    def __init__(self, m: Map, module: Module, owner: str, quiet: bool = False) -> None:
        self.m, self.module, self.owner, self.quiet = m, module, owner, quiet
        self.env: dict[str, Type] = {}
        self.alias: dict[str, Guard] = {}  # local name -> the condition it stands for
        self.params: set[str] = set()
        self.guards: list[Guard | None] = []
        self.states: list[frozenset[str] | None] = []
        self.regions: list[dict[str, Any]] = []  # open `with Ledger.transaction(...)` bodies
        self.returned: list[Type] = []
        self.yields: list[Type] = []
        self.self_attrs: dict[str, Type] | None = None
        self.effects: set[tuple[str, str]] | None = None  # (parameter, what the body does to the file it names)
        self.also = ""
        self.in_lambda = False
        self.sorts: Type = None  # what a library call goes through, for the `key=lambda x: ...` handed to it
        self.lambda_calls: list[str] = []
        self.stmt_node: ast.stmt | None = None

    # ---- recording ----
    def add(self, kind: str, dst: str, line: int, flags: int = 0) -> None:
        for region in self.regions:
            if dst.startswith("table:"):
                region[kind].add(dst.removeprefix("table:"))
            elif kind == "calls" and flags & PASSES_LEDGER:
                region["callees"].add(dst)
        if self.quiet:
            return
        guard = self.guard()
        self.m.edge(self.owner, kind, dst, line, guard, flags)
        if self.also and not self.in_lambda and kind in ("calls", "imports"):
            self.m.edge(self.also, kind, dst, line, guard, flags)

    def guard(self) -> Guard:
        return tuple(g for g in self.guards if g is not None)

    def typeof(self, node: ast.expr | None) -> Type:
        was, self.quiet = self.quiet, True
        regions, self.regions = self.regions, []
        effects, self.effects = self.effects, None
        try:
            return self.expr(node)
        finally:
            self.quiet, self.regions, self.effects = was, regions, effects

    def element(self, prefix: str, kind: str, name: str, line: int, **facts: Any) -> Element:
        """An element that is a site inside the owner: a call, a handler."""
        home = self.m.elements[self.owner]
        site = f"{prefix}:{self.owner.partition(':')[2]}"
        if home.facts.get("test"):
            facts["test"] = True
        return self.m.add(Element(site, kind, name, home.file, line, line, "", home.module, home.source, facts))

    # ---- scopes ----
    def look(self, name: str) -> Type:
        if name in self.env:
            return self.env[name]
        if name == "__name__":
            return ("str", self.module.name)
        if name == "__file__":
            return ("path", f"repo:/{self.module.file}")
        return self.m.named(name, self.module)

    def bind(self, target: ast.expr, t: Type) -> None:
        if isinstance(target, ast.Name):
            self.env[target.id] = t
            self.params.discard(target.id)
        elif isinstance(target, ast.Tuple | ast.List):
            if t and t[0] == "inst" and "typing.NamedTuple" in self.m.ancestors(t[1]):
                t = ("seq", list(self.m.class_attrs(t[1]).values()))
            parts = t[1] if t and t[0] == "seq" and len(t[1]) == len(target.elts) else [_elem(t)] * len(target.elts)
            for x, part in zip(target.elts, parts, strict=True):
                self.bind(x.value if isinstance(x, ast.Starred) else x, part)
        elif isinstance(target, ast.Attribute):
            self.store_attribute(target, t)
        elif isinstance(target, ast.Subscript):
            self.store_item(target, t)

    def store_attribute(self, target: ast.Attribute, t: Type) -> None:
        base = self.expr(target.value)
        if self.self_attrs is not None and isinstance(target.value, ast.Name) and target.value.id == "self":
            self.self_attrs.setdefault(target.attr, t)
        if base and base[0] == "inst":
            if base[1] == self.m.ledger and target.attr in self.m.maps:
                self.table(target.attr, "mutates", target.lineno)
            elif base[1] in self.m.units:
                self.table(self.m.units[base[1]], "mutates", target.lineno)
        if target.attr == "error_reason":
            self.token(t, target.lineno)
        if self.module.test and self.is_module(base):
            self.replaced([target.value], [base, ("str", target.attr)], target.lineno)

    def store_item(self, target: ast.Subscript, t: Type) -> None:
        base = self.expr(target.value)
        key = self.expr(target.slice)
        if base and base[0] == "map":
            self.table(base[1], "mutates", target.lineno)
        elif base == ("ext", "os.environ"):
            for name in _strings(key):
                self.toggle(name, "writes", target.lineno)
        else:
            self.unit_changed(target.value)
        registry = target.value.attr if isinstance(target.value, ast.Attribute) else ""
        if registry in ("filters", "globals") and "jinja_env" in _short(target.value) and not self.quiet:
            for name in _strings(key):
                self.m.jinja.setdefault(name, []).extend([t[1]] if t and t[0] == "func" else self.lambda_calls)

    def unit_changed(self, node: ast.expr) -> None:
        """`s.meta["x"] = 1`, `s.meta.pop("x")`: the row that holds the container changed."""
        while isinstance(node, ast.Attribute | ast.Subscript):
            node = node.value
            t = self.typeof(node)
            if t and t[0] == "inst" and t[1] in self.m.units:
                self.table(self.m.units[t[1]], "mutates", node.lineno)
                return

    # ---- things a body touches ----
    def table(self, name: str, kind: str, line: int) -> None:
        self.add(kind, f"table:{name}", line)

    def toggle(self, name: str, kind: str, line: int) -> None:
        if self.quiet or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(__\*)?", name):
            return
        self.m.env_names.setdefault(name, (self.owner, line))
        self.add(kind, f"toggle:{name}", line)

    def touch(self, path: str, kind: str, line: int) -> None:
        """The body reads or writes a file of the data tree."""
        if path.startswith("§"):
            if self.effects is not None:
                self.effects.add((path[1:].partition("/")[0], kind))
            return
        if path.startswith("repo:"):
            if (f := path.removeprefix("repo:/")) in self.m.files and not f.endswith(".py"):
                self.add(kind, f"file:{f}", line)
            return
        path = _store_name(path)
        if self.quiet or not path or self.m.elements[self.owner].facts.get("test"):
            return
        self.m.store(path, self.owner, line)
        self.add(kind, f"store:{path}", line)

    def token(self, t: Type, line: int) -> None:
        for text in _strings(t):
            if text and not self.quiet and not self.module.test:
                name = _glob(text)
                eid = f"error:{name[:80]}"
                if eid not in self.m.elements:
                    home = self.m.elements[self.owner]
                    self.m.elements[eid] = Element(eid, "error token", name, home.file, line, line, "", home.module)
                self.add("stamps", eid, line)

    def log_event(self, stage: Type, outcome: Type, line: int) -> None:
        if self.quiet or self.module.test:
            return
        for s in _strings(stage) or ["*"]:
            for o in _strings(outcome) or ["*"]:
                name = f"{_glob(s)}/{_glob(o)}"
                eid = f"log:{name}"
                if eid not in self.m.elements:
                    home = self.m.elements[self.owner]
                    facts = {"stage": _glob(s), "outcome": _glob(o)}
                    self.m.elements[eid] = Element(
                        eid, "log event", name, home.file, line, line, "", home.module, "", facts
                    )
                self.add("logs", eid, line)

    def is_setting(self, base: Type, name: str) -> bool:
        return bool(self.m.settings) and base == ("inst", self.m.settings) and name.isupper()

    # ---- conditions ----
    def cond(self, node: ast.expr) -> Guard | None:
        """This test as a condition on toggles or on the command line; None when it depends on neither."""
        g = self._cond(node)
        return g if any(_names_in(g, op) for op in ("env", "raw", "arg", "main")) else None

    def _cond(self, n: ast.expr) -> Guard:
        if isinstance(n, ast.Constant):
            return ("const", n.value)
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            return ("not", self._cond(n.operand))
        if isinstance(n, ast.BoolOp):
            return ("and" if isinstance(n.op, ast.And) else "or", *(self._cond(v) for v in n.values))
        if isinstance(n, ast.Compare) and len(n.ops) == 1:
            if isinstance(n.left, ast.Name) and n.left.id == "__name__":
                return ("main", "__main__")
            op = type(n.ops[0]).__name__
            if op in ("Eq", "NotEq", "Is", "IsNot", "In", "NotIn"):
                return ("cmp", op, self._cond(n.left), self._cond(n.comparators[0]))
        if isinstance(n, ast.Tuple | ast.List | ast.Set):
            parts = [self._cond(x) for x in n.elts]
            return ("const", tuple(p[1] for p in parts)) if all(p[0] == "const" for p in parts) else ("unknown",)
        if isinstance(n, ast.Name) and n.id in self.alias:
            return self.alias[n.id]
        if isinstance(n, ast.NamedExpr):
            return self._cond(n.value)
        if isinstance(n, ast.Attribute):
            base = self.typeof(n.value)
            if self.is_setting(base, n.attr):
                default = self.m.switches.get(n.attr)
                return ("raw", n.attr) if default is None else ("env", n.attr, default)
            t = self.m.attr(base, n.attr) if base else None
            return ("arg", t[1]) if t and t[0] == "argval" else ("unknown",)
        if isinstance(n, ast.Call):
            name = self.typeof(n.func) if isinstance(n.func, ast.Name | ast.Attribute) else None
            if (
                name in (("ext", "os.getenv"), ("ext", "os.environ.get"))
                and n.args
                and isinstance(n.args[0], ast.Constant)
            ):
                return ("raw", n.args[0].value)
            if name == ("ext", "builtins.bool") and n.args:
                return self._cond(n.args[0])
            t = self.typeof(n) if name == ("ext", "builtins.getattr") else None
            return ("arg", t[1]) if t and t[0] == "argval" else ("unknown",)
        return ("unknown",)

    def allowed(self, n: ast.expr, wanted: bool) -> frozenset[str] | None:
        """The post states this test leaves possible; None when it says nothing about the state."""
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            return self.allowed(n.operand, not wanted)
        if isinstance(n, ast.BoolOp):
            parts = [self.allowed(v, wanted) for v in n.values]
            known = [p for p in parts if p is not None]
            if isinstance(n.op, ast.And) == wanted:
                return frozenset.intersection(*known) if known else None
            return frozenset.union(*known) if known and len(known) == len(parts) else None
        if (
            isinstance(n, ast.Compare)
            and len(n.ops) == 1
            and isinstance(n.left, ast.Attribute)
            and n.left.attr == "state"
        ):
            t = self.typeof(n.comparators[0])
            names = _members(t) if self.m.is_post_state(t) else None
            if names is None:
                return None
            same = isinstance(n.ops[0], ast.Is | ast.Eq | ast.In)
            return frozenset(names) if same == wanted else frozenset(self.m.post_states) - names
        return None

    def learn(self, test: ast.expr, wanted: bool) -> None:
        """What a name is once `is_object(x)` or `isinstance(x, str)` has said so."""
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            self.learn(test.operand, not wanted)
        elif isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) == wanted:
            for part in test.values:
                self.learn(part, wanted)
        elif wanted and isinstance(test, ast.Call) and test.args and isinstance(test.args[0], ast.Name):
            t, was, now = self.typeof(test.func), self.env.get(test.args[0].id), None
            if t == ("ext", "builtins.isinstance"):
                now = self.m.annotation(test.args[1], self.module)
            elif t and t[0] == "func":
                said = self.m.funcs[t[1]].node.returns
                if isinstance(said, ast.Subscript) and _short(said.value) in ("TypeGuard", "TypeIs"):
                    now = self.m.annotation(said.slice, self.m.funcs[t[1]].module)
            if now and (was is None or was[0] == "ext" or now[0] == "inst"):
                self.env[test.args[0].id] = now

    def push(self, test: ast.expr, wanted: bool) -> None:
        self.learn(test, wanted)
        g = self.cond(test)
        self.guards.append((g, wanted) if g else None)
        self.states.append(self.allowed(test, wanted))

    def pop(self, n: int = 1) -> None:
        for _ in range(n):
            self.guards.pop()
            self.states.pop()

    # ---- statements ----
    def block(self, stmts: list[ast.stmt]) -> None:
        pushed = 0
        for s in stmts:
            self.stmt(s)
            if isinstance(s, ast.If) and _ends(s.body) != _ends(s.orelse):
                self.push(s.test, not _ends(s.body))
                pushed += 1
        self.pop(pushed)

    def stmt(self, s: ast.stmt) -> None:
        outer, self.stmt_node = self.stmt_node, s
        handler = getattr(self, f"s_{type(s).__name__}", None)
        if handler:
            handler(s)
        else:
            for child in ast.iter_child_nodes(s):
                if isinstance(child, ast.expr):
                    self.expr(child)
        self.stmt_node = outer

    def s_Assign(self, s: ast.Assign) -> None:
        if self.top(s):
            return
        t = self.expr(s.value)
        for target in s.targets:
            if isinstance(target, ast.Name):
                g = self.cond(s.value)
                self.alias.pop(target.id, None)
                if g:
                    self.alias[target.id] = g
                if t is None and self.env.get(target.id) and isinstance(s.value, ast.Constant):
                    continue  # `x = None` says nothing of what `x` is otherwise
            self.bind(target, t)

    def s_AnnAssign(self, s: ast.AnnAssign) -> None:
        self.names_types(s.annotation)
        if self.top(s) or s.value is None:
            return
        said = self.m.annotation(s.annotation, self.module)
        found = self.expr(s.value)
        self.bind(s.target, found if not _ours(said) and _tells_more(found, said) else said)

    def top(self, s: ast.Assign | ast.AnnAssign) -> bool:
        """A module-level assignment: the constant owns what its value calls; the module makes the call when it loads."""
        targets = s.targets if isinstance(s, ast.Assign) else [s.target]
        names = [n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)]
        bound = self.module.names.get(names[0]) if names else None
        if self.owner != self.module.id or not bound or bound[0] != "const":
            return False
        if s.value is not None:
            self.owner, self.also = bound[1], self.module.id
            t = self.expr(s.value)
            self.owner, self.also = self.module.id, ""
            e = self.m.elements[bound[1]]
            if t and t[0] == "seq" and t[1] and all(self.m.is_error(x) for x in t[1]):
                e.kind = "error set"
        return True

    def s_AugAssign(self, s: ast.AugAssign) -> None:
        self.expr(s.value)
        if isinstance(s.target, ast.Name):
            self.alias.pop(s.target.id, None)
        else:
            self.bind(s.target, None)

    def s_Return(self, s: ast.Return) -> None:
        self.returned.append(self.expr(s.value) if s.value else None)

    def s_If(self, s: ast.If) -> None:
        self.expr(s.test)
        for body, wanted in ((s.body, True), (s.orelse, False)):
            self.push(s.test, wanted)
            self.block(body)
            self.pop()

    def s_While(self, s: ast.While) -> None:
        self.expr(s.test)
        self.push(s.test, True)
        self.block(s.body)
        self.pop()
        self.block(s.orelse)

    def s_For(self, s: ast.For) -> None:
        it = self.expr(s.iter)
        self.bind(s.target, _each(it))
        self.expand_setattr(s, it)
        self.guards.append(None)
        self.states.append(self.iterated(s.iter))
        self.block(s.body)
        self.pop()
        self.block(s.orelse)

    s_AsyncFor = s_For

    def iterated(self, node: ast.expr) -> frozenset[str] | None:
        """`for p in led.posts_in_state(PostState.queued)`: every p is queued."""
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "posts_in_state"
            and node.args
        ):
            names = _members(self.typeof(node.args[0]))
            return frozenset(names) if names else None
        return None

    def expand_setattr(self, s: ast.For, it: Type) -> None:
        """`for name, folder in TABLE.items(): setattr(self, name, self.base / folder)` sets one attribute per row."""
        calls = [c.value for c in s.body if isinstance(c, ast.Expr) and isinstance(c.value, ast.Call)]
        calls = [c for c in calls if isinstance(c.func, ast.Name) and c.func.id == "setattr" and len(c.args) == 3]
        source = (
            self.typeof(s.iter.func.value)
            if isinstance(s.iter, ast.Call) and isinstance(s.iter.func, ast.Attribute)
            else None
        )
        if (
            self.self_attrs is None
            or not calls
            or not source
            or source[0] != "dictlit"
            or not isinstance(s.target, ast.Tuple)
        ):
            return
        for key, value in source[1].items():
            self.bind(s.target.elts[0], ("str", key))
            self.bind(s.target.elts[1], value)
            for call in calls:
                for name in _strings(self.typeof(call.args[1])):
                    path = self.typeof(call.args[2])
                    self.self_attrs.setdefault(name, path)
                    if path and path[0] == "path":
                        self.m.path_defs.setdefault(_store_name(path[1]), (self.owner, s))

    def s_With(self, s: ast.With) -> None:
        opened = 0
        for item in s.items:
            t = self.expr(item.context_expr)
            is_txn = isinstance(item.context_expr, ast.Call) and self.is_transaction(item.context_expr)
            if is_txn and not self.quiet:
                region = {"reads": set(), "mutates": set(), "callees": set(), "line": s.lineno, "function": self.owner}
                self.regions.append(region)
                self.m.regions.append(region)
                opened += 1
            if item.optional_vars is not None:
                if t and t[0] == "inst" and (enter := self.m.class_attr(t[1], "__enter__")) and enter[0] == "func":
                    t = self.m.returns(enter[1]) or t
                self.bind(item.optional_vars, t[1] if t and t[0] == "ctx" else t)
        self.block(s.body)
        del self.regions[len(self.regions) - opened :]

    s_AsyncWith = s_With

    def is_transaction(self, call: ast.Call) -> bool:
        return (
            isinstance(call.func, ast.Attribute)
            and self.typeof(call.func) == self.m.transaction
            and self.m.transaction is not None
        )

    def s_Try(self, s: ast.Try) -> None:
        self.block(s.body)
        for h in s.handlers:
            caught = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type] if h.type else []
            names = [_short(c.value if isinstance(c, ast.Starred) else c) for c in caught] or ["everything"]
            if not self.quiet:
                does = "raises" if any(isinstance(x, ast.Raise) for b in h.body for x in ast.walk(b)) else ""
                last = h.body[-1]
                does = does or {ast.Return: "returns", ast.Continue: "skips on", ast.Break: "stops the loop"}.get(
                    type(last), "carries on"
                )
                e = self.element("except", "except site", ", ".join(names), h.lineno, catches=names, then=does)
                e.source = ""
                self.add("handles", e.id, h.lineno)
            for c in caught:
                c = c.value if isinstance(c, ast.Starred) else c
                if isinstance(c, ast.Call):
                    self.expr(c)
                t = self.look(c.id) if isinstance(c, ast.Name) else self.typeof(c)
                if t and t[0] in ("class", "const"):
                    self.add("catches", t[1], h.lineno)
            if h.name:
                t = self.typeof(caught[0]) if len(caught) == 1 else None
                self.env[h.name] = ("inst", t[1]) if t and t[0] == "class" else ("ext", "builtins.Exception")
            self.block(h.body)
        self.block(s.orelse)
        self.block(s.finalbody)

    s_TryStar = s_Try

    def s_Raise(self, s: ast.Raise) -> None:
        t = self.expr(s.exc) if s.exc else None
        if t and t[0] in ("inst", "class"):
            self.add("raises", t[1], s.lineno)
        if s.cause:
            self.expr(s.cause)

    def s_Delete(self, s: ast.Delete) -> None:
        for target in s.targets:
            if isinstance(target, ast.Subscript):
                self.store_item(target, None)

    def s_Import(self, s: ast.Import) -> None:
        for name, bound in imported(s, self.module).items():
            if self.owner != self.module.id:
                self.env[name] = self.m.resolve(bound[1])
            self.imports(bound[1], s.lineno)

    s_ImportFrom = s_Import

    def imports(self, dotted: str, line: int) -> None:
        parts = self.m.canonical(dotted).split(".")
        for i in range(len(parts), 0, -1):
            if ".".join(parts[:i]) in self.m.modules:
                self.add("imports", f"module:{'.'.join(parts[:i])}", line)
                for j in range(1, i):  # Python loads the packages above it first
                    if (name := ".".join(parts[:j])) in self.m.modules:
                        self.add("loads", f"module:{name}", line)
                return
        self.add("library", dotted, line)

    def s_FunctionDef(self, s: ast.FunctionDef) -> None:
        fid = self.m.by_node[s]
        for d in s.decorator_list:
            self.expr(d)
            name = _short(d.func if isinstance(d, ast.Call) else d)
            if name.rsplit(".", 1)[-1] not in PURE_DECORATORS and not name.startswith("pytest."):
                self.add("registers", fid, s.lineno)
        for default in [*s.args.defaults, *(d for d in s.args.kw_defaults if d)]:
            self.expr(default)
        if self.quiet:
            return
        func = self.m.funcs[fid]
        if func.parent and not func.cls:
            self.m.later.append((func, self.env))
        else:
            Walker(self.m, self.module, fid).function(func, self.env)

    s_AsyncFunctionDef = s_FunctionDef

    def s_ClassDef(self, s: ast.ClassDef) -> None:
        cid = self.m.by_node[s]
        if self.m.classes[cid].parent:
            self.env[s.name] = ("class", cid)
        if self.quiet:
            return
        inner = Walker(self.m, self.module, cid)
        inner.env = dict(self.env)
        for x in [*s.bases, *(k.value for k in s.keywords), *s.decorator_list]:
            inner.expr(x)
        for stmt in s.body:
            inner.stmt(stmt)

    def function(self, func: Func, outer: dict[str, Type]) -> None:
        """Walk a def, then the defs nested in it."""
        self.env = dict(outer)
        args, node = func.node.args, func.node
        positional = [*args.posonlyargs, *args.args]
        defaults = dict(zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True))
        defaults |= {a: d for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is not None}
        static = any(_short(d) == "staticmethod" for d in node.decorator_list)
        bounds = {p.name: p.bound for p in node.type_params if isinstance(p, ast.TypeVar) and p.bound}
        for i, a in enumerate([*positional, *args.kwonlyargs]):
            t: Type = None
            if a.annotation is not None:
                self.names_types(a.annotation)
                t = self.m.annotation(_bounded(a.annotation, bounds), func.module)
            elif i == 0 and func.cls and not static:
                t = ("class" if a.arg == "cls" else "inst", func.cls)
            elif func.module.test and (fixture := self.m.fixture(a.arg, func.module)):
                self.add("uses", fixture, node.lineno)
                t = self.m.returns(fixture)
                t = t[1] if t and t[0] == "ctx" else t
            elif func.module.test and a.arg in FIXTURES:
                t = ("ext", FIXTURES[a.arg])
            elif a.arg == "args":
                t = ("args",)
            if t is None and a in defaults:
                t = self.typeof(defaults[a])
            if t is None:
                t = self.m.usual.get(a.arg)
            if self.effects is not None and (t is None or t == ("ext", "pathlib.Path")):
                t = ("path", f"§{a.arg}")
            self.env[a.arg] = t
            self.params.add(a.arg)
        for rest in (args.vararg, args.kwarg):
            if rest and rest.annotation is not None:
                self.names_types(rest.annotation)
        if args.vararg:
            self.env[args.vararg.arg] = ("list", self.m.annotation(args.vararg.annotation, func.module))
        if args.kwarg:
            each = self.m.annotation(args.kwarg.annotation, func.module)
            self.env[args.kwarg.arg] = each if each and each[0] == "dictlit" else ("dict", each)
        if node.returns is not None:
            self.names_types(node.returns)
        self.env |= self.m.nested.get(func.id, {})
        self.block(node.body)

    def names_types(self, node: ast.AST) -> None:
        """The classes an annotation names, and the functions, as in `Annotated[str, BeforeValidator(clean)]`."""
        if self.quiet:
            return
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            with contextlib.suppress(SyntaxError):
                self.names_types(ast.parse(node.value, mode="eval").body)
            return
        if isinstance(node, ast.Name | ast.Attribute):
            t = self.look(node.id) if isinstance(node, ast.Name) else self.typeof(node)
            if t and t[0] in ("class", "const"):
                self.add("types", t[1], node.lineno)
            elif t and t[0] == "func":
                self.add("uses", t[1], node.lineno)
            return
        for child in ast.iter_child_nodes(node):
            self.names_types(child)

    # ---- expressions ----
    def expr(self, n: ast.expr | None) -> Type:
        if n is None:
            return None
        handler = getattr(self, f"x_{type(n).__name__}", None)
        if handler:
            return handler(n)
        for child in ast.iter_child_nodes(n):
            if isinstance(child, ast.expr):
                self.expr(child)
        return None

    def use(self, t: Type, line: int) -> None:
        if t and t[0] in ("func", "class", "const"):
            self.add("uses", t[1], line)
        elif t and t[0] == "alts":
            for x in t[1]:
                self.use(x, line)
        elif t and t[0] == "member" and self.m.is_post_state(t):
            for name in t[2]:
                self.add("uses", f"state:{name}", line)

    def value(self, t: Type) -> Type:
        return self.m.const_type(t[1]) if t and t[0] == "const" else t

    def x_Constant(self, n: ast.Constant) -> Type:
        if isinstance(n.value, str):
            if not self.quiet:
                self.mentions(n.value, n.lineno)
            return ("str", n.value)
        return None if n.value is None else ("ext", f"builtins.{type(n.value).__name__}")

    def mentions(self, text: str, line: int) -> None:
        """A string that names a template, a module started as a process, or, in a constant, a setting."""
        if text in self.m.templates and not self.module.test:
            self.add("renders", f"template:{text}", line)
        elif "." in text and text in self.m.modules and not self.module.test:
            self.add("runs", f"module:{text}", line)
        elif self.owner.startswith("constant:") and text.isupper() and text in self.m.fields_of(self.m.settings):
            self.toggle(text, "reads", line)
        elif not self.module.test and SAFARI_XHR.search(text):
            e = self.element(
                "http",
                "http call",
                "XHR in Safari",
                line,
                method="GET or POST",
                url="",
                program="Safari, through osascript",
            )
            self.m.pending.append((e.id, self.owner, "url"))
            self.add("external", e.id, line)

    def x_JoinedStr(self, n: ast.JoinedStr) -> Type:
        text = ""
        for part in n.values:
            if isinstance(part, ast.Constant):
                text += part.value
                if not self.quiet and SAFARI_XHR.search(part.value):
                    self.mentions(part.value, n.lineno)
            else:
                found = _strings(self.expr(part.value))
                text += found[0] if len(found) == 1 else "{" + re.sub(r"[{}]", "", _short(part.value, 40)) + "}"
        if text.startswith("/") and not self.quiet and not self.module.test:
            self.m.addresses.append((self.owner, text, n.lineno, self.module.id))
        return ("str", text)

    def x_Name(self, n: ast.Name) -> Type:
        t = self.look(n.id)
        if t and t[0] == "module" and not self.quiet:
            return t
        self.use(t, n.lineno)
        return self.value(t)

    def x_Attribute(self, n: ast.Attribute) -> Type:
        base = self.expr(n.value)
        t = self.m.attr(base, n.attr)
        if self.is_setting(base, n.attr):
            self.toggle(n.attr, "reads", n.lineno)
        if t is None:
            if base is None and not self.quiet:
                self.m.named_only.append((self.owner, n.attr, n.lineno, self.guard()))
            return None
        if t[0] == "map":
            self.table(t[1], "reads", n.lineno)
        elif t[0] == "prop":
            self.add("calls", t[1], n.lineno)
            return self.m.returns(t[1])
        elif t[0] == "bound" and t[1][0] == "path" and t[2] in ("parent", "name", "stem", "suffix"):
            parent, _, last = t[1][1].rpartition("/")
            stem, dot, suffix = last.rpartition(".")
            if t[2] == "parent":
                return ("path", parent)
            return ("str", {"name": last, "stem": stem if dot else last, "suffix": dot + suffix if dot else ""}[t[2]])
        self.use(t, n.lineno)
        return self.value(t)

    def x_Subscript(self, n: ast.Subscript) -> Type:
        base, key = self.expr(n.value), self.expr(n.slice)
        if base == ("ext", "os.environ"):
            for name in _strings(key):
                self.toggle(name, "reads", n.lineno)
            return ("ext", "builtins.str")
        if (
            base
            and base[0] == "bound"
            and base[1][0] == "path"
            and base[2] == "parents"
            and isinstance(n.slice, ast.Constant)
        ):
            return ("path", "/".join(base[1][1].split("/")[: -1 - n.slice.value]))
        if base and base[0] == "dictlit" and (names := _strings(key)) and names[0] in base[1]:
            return base[1][names[0]]
        if base and base[0] == "seq" and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, int):
            return base[1][n.slice.value] if -len(base[1]) <= n.slice.value < len(base[1]) else None
        if base and base[0] == "dict":
            return base[1]
        if isinstance(n.slice, ast.Slice):
            return base
        return ("ext", f"{base[1]}[]") if base and base[0] == "ext" else _elem(base)

    def x_BoolOp(self, n: ast.BoolOp) -> Type:
        found, wanted = [], isinstance(n.op, ast.And)
        for i, v in enumerate(n.values):
            if i:
                self.push(n.values[i - 1], wanted)
            found.append(self.expr(v))
        self.pop(len(n.values) - 1)
        known = [t for t in found if t is not None]
        said = [t for t in known if _ours(t)] or [t for t in known if t[0] == "str" and t[1]] or known
        return said[0] if said else None

    def x_IfExp(self, n: ast.IfExp) -> Type:
        self.expr(n.test)
        found = []
        for part, wanted in ((n.body, True), (n.orelse, False)):
            self.push(n.test, wanted)
            found.append(self.expr(part))
            self.pop()
        if all(t and t[0] in ("str", "member", "alts") for t in found):
            return ("alts", found)
        return found[0] if found[0] not in (None, ("seq", []), ("ext", "builtins.None")) else found[1]

    def x_NamedExpr(self, n: ast.NamedExpr) -> Type:
        t = self.expr(n.value)
        if g := self.cond(n.value):
            self.alias[n.target.id] = g
        self.bind(n.target, t)
        return t

    def comprehension(
        self, n: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp, *results: ast.expr
    ) -> list[Type]:
        saved, pushed = dict(self.env), 0
        for gen in n.generators:
            self.bind(gen.target, _each(self.expr(gen.iter)))
            for test in gen.ifs:
                self.expr(test)
                self.push(test, True)
                pushed += 1
        found = [self.expr(r) for r in results]
        self.pop(pushed)
        self.env = saved
        return found

    def x_ListComp(self, n: ast.ListComp | ast.SetComp | ast.GeneratorExp) -> Type:
        return ("list", self.comprehension(n, n.elt)[0])

    x_SetComp = x_GeneratorExp = x_ListComp

    def x_DictComp(self, n: ast.DictComp) -> Type:
        return ("dict", self.comprehension(n, n.key, n.value)[1])

    def x_Lambda(self, n: ast.Lambda) -> Type:
        saved, was = dict(self.env), self.in_lambda
        for a in [*n.args.args, *n.args.kwonlyargs]:
            self.env[a.arg] = self.sorts or self.m.usual.get(a.arg)
        for a in (n.args.vararg, n.args.kwarg):
            if a:
                self.env[a.arg] = None
        self.in_lambda = True
        outer, self.m.tap = self.m.tap, []
        t = self.expr(n.body)
        self.lambda_calls = [dst for kind, dst in self.m.tap if kind == "calls"]
        self.m.tap = outer
        self.env, self.in_lambda = saved, was
        return ("returns", t)

    def x_Yield(self, n: ast.Yield) -> Type:
        self.yields.append(self.expr(n.value))
        return None

    def x_Starred(self, n: ast.Starred) -> Type:
        return self.expr(n.value)

    def x_Tuple(self, n: ast.Tuple | ast.List | ast.Set) -> Type:
        out: list[Type] = []
        for x in n.elts:
            t = self.expr(x)
            out.extend(t[1] if isinstance(x, ast.Starred) and t and t[0] == "seq" else [t])
        if [t[0] if t else "" for t in out] == ["str", "str", "func"]:
            (_, method), (_, path), (_, handler) = out
            if method.lower() in VERBS and path.startswith("/"):
                self.m.route(self, method, path, handler, n.lineno)
        return ("seq", out)

    x_List = x_Set = x_Tuple

    def x_Dict(self, n: ast.Dict) -> Type:
        known: dict[str, Type] = {}
        first: Type = None
        for k, v in zip(n.keys, n.values, strict=True):
            name = _strings(self.expr(k)) if k is not None else []
            t = self.expr(v)
            first = first if first is not None else t
            if name:
                known[name[0]] = t
                if name[0] == "error_reason":
                    self.token(t, v.lineno)
        return ("dictlit", known, first)

    def x_BinOp(self, n: ast.BinOp) -> Type:
        left, right = self.expr(n.left), self.expr(n.right)
        if isinstance(n.op, ast.Div) and left and left[0] == "path":
            found = [] if isinstance(n.right, ast.BoolOp) else _strings(right)
            part = found[0] if len(found) == 1 else "{" + re.sub(r"[{}]", "", _short(n.right, 40)) + "}"
            path = f"{left[1]}/{part}".strip("/") if not left[1].startswith("§") else f"{left[1]}/{part}"
            if not self.quiet:
                self.m.defined(path, self)
            return ("path", path)
        if isinstance(n.op, ast.Div) and left and left[0] == "ext" and left[1].startswith("pathlib.Path"):
            found = _strings(right)
            return ("path", f"§?/{found[0]}") if len(found) == 1 else ("ext", "pathlib.Path")
        if isinstance(n.op, ast.Add) and left and left[0] == "str":
            found = _strings(right)
            return (
                "str",
                left[1] + (found[0] if len(found) == 1 else "{" + re.sub(r"[{}]", "", _short(n.right, 40)) + "}"),
            )
        if isinstance(n.op, ast.Add) and left and left[0] == "seq":
            return ("seq", left[1] + (right[1] if right and right[0] == "seq" else [None]))
        if isinstance(n.op, ast.BitOr) and left and left[0] == "seq" and right and right[0] == "seq":
            return ("seq", left[1] + right[1])
        return left if left and left[0] in ("list", "dict", "dictlit") else ("ext", "builtins.object")

    def x_Compare(self, n: ast.Compare) -> Type:
        for x in (n.left, *n.comparators):
            self.expr(x)
        if isinstance(n.ops[0], ast.In | ast.NotIn) and self.typeof(n.comparators[0]) == ("ext", "os.environ"):
            for name in _strings(self.typeof(n.left)):
                self.toggle(name, "reads", n.lineno)
        return ("ext", "builtins.bool")

    # ---- calls ----
    def x_Call(self, n: ast.Call) -> Type:
        f, base = n.func, None
        if isinstance(f, ast.Name):
            t = self.look(f.id)
        elif isinstance(f, ast.Attribute):
            base = self.expr(f.value)
            t = self.m.attr(base, f.attr)
            if t and t[0] == "prop":
                self.add("calls", t[1], n.lineno)
                t = self.m.returns(t[1])
        else:
            t = self.expr(f)
        if t and t[0] == "const":
            self.use(t, n.lineno)
            t = self.value(t)
        args = [self.expr(a) for a in n.args]
        self.sorts = _each(args[0]) if args and t and t[0] == "ext" else None
        kws = {k.arg: self.expr(k.value) for k in n.keywords if k.arg}
        for k in n.keywords:
            if k.arg is None:
                self.expr(k.value)
        if "error_reason" in kws:
            self.token(kws["error_reason"], n.lineno)
        flags = PASSES_ARGS * (("args",) in args)
        ledger = ("inst", self.m.ledger)
        if self.m.ledger and (ledger in args or ledger in kws.values() or base == ledger):
            flags |= PASSES_LEDGER
        return self.called(n, t, base, args, kws, flags)

    def called(self, n: ast.Call, t: Type, base: Type, args: list[Type], kws: dict[str, Type], flags: int) -> Type:
        line = n.lineno
        text = _short(n.func, 70)
        asked = args[0] if args and re.fullmatch(r"\w*env\w*\.get", text) else None
        if asked and asked[0] == "str" and re.fullmatch(r"FANOPS_[A-Z0-9_]+", asked[1]):
            self.toggle(asked[1], "reads", line)
        if (at := self.logs_from(n, t, args)) is not None:
            self.log_event(args[at], args[at + 2], line)
        if t is None or t[0] in ("argval", "args", "module"):
            return self.lost(n, t, args, kws, flags)
        if t[0] == "func":
            self.add("calls", t[1], line, flags)
            if t[1] == self.m.door:
                self.external(n, "subprocess.run", args, kws, line)
            return self.project_call(n, t[1], base, args, kws, line)
        if t[0] == "class":
            return self.constructed(t[1], kws, line, flags)
        if t[0] == "inst" and (call := self.m.class_attr(t[1], "__call__")) and call[0] == "func":
            self.add("calls", call[1], line, flags)
            return self.m.returns(call[1])
        if t[0] in ("returns", "ctx"):
            return t[1]
        if t[0] == "alts" and all(x and x[0] == "func" for x in t[1]):
            return [self.called(n, x, base, args, kws, flags) for x in t[1]][-1]
        if t[0] == "bound":
            return self.container(n, t[1], t[2], args, kws, line)
        if t[0] == "ext":
            if (
                base
                and base[0] in ("inst", "class")
                and n.func.attr in ("model_copy", "model_validate", "model_construct")
            ):
                self.add("library", t[1], line)
                self.moved(n, base, kws, line)
                return ("inst", base[1])
            return self.library(n, t[1], args, kws, line)
        self.add("unresolved", text, line, flags)
        return None

    def lost(self, n: ast.Call, t: Type, args: list[Type], kws: dict[str, Type], flags: int) -> Type:
        """A call of a value nobody could follow. In a test it may still be one of the test's own."""
        if self.module.test:
            self.test_call(n, args, n.lineno)
        verb = n.func.attr if isinstance(n.func, ast.Attribute) else ""
        if t is None and verb in VERBS and "timeout" in kws:
            self.external(n, f"requests.Session.{verb}", args, kws, n.lineno)
        self.add("unresolved", _short(n.func, 70), n.lineno, flags)
        return None

    def constructed(self, cid: str, kws: dict[str, Type], line: int, flags: int) -> Type:
        self.add("calls", cid, line, flags)
        for name in ("__init__", "__post_init__", "__new__"):
            if (made := self.m.class_attr(cid, name)) and made[0] == "func":
                self.add("calls", made[1], line, flags)
        if self.m.is_post(cid) and (names := _members(kws.get("state"))) and not self.quiet and not self.module.test:
            self.m.transitions.append(self.move(["new"], names, "Post(...)", line))
        return self.m.made(cid)

    def logs_from(self, n: ast.Call, t: Type, args: list[Type]) -> int | None:
        """Where `stage, unit_id, outcome` begin among the arguments, if this call writes to run.log."""
        if len(args) < 3:
            return None
        if t and t[0] in ("inst", "func"):
            called = self.m.class_attr(t[1], "__call__") if t[0] == "inst" else t
            names = [a.arg for a in self.m.funcs[called[1]].node.args.args] if called and called[0] == "func" else []
            at = names.index("stage") if names[1:4] == ["stage", "unit_id", "outcome"] else None
            return at - 1 if at is not None and t[0] == "inst" else at
        name = n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else ""
        text = args[0] is None or args[0][0] in ("str", "alts", "ext")
        return 0 if t is None and name in ("log", "_log") and text else None

    def project_call(
        self, n: ast.Call, fid: str, base: Type, args: list[Type], kws: dict[str, Type], line: int
    ) -> Type:
        func = self.m.funcs[fid]
        names = [a.arg for a in [*func.node.args.posonlyargs, *func.node.args.args]]
        if func.cls and names and base is not None and names[0] in ("self", "cls"):
            names = names[1:]
        given = [*zip(names, n.args, args, strict=False), *((k.arg, k.value, kws[k.arg]) for k in n.keywords if k.arg)]
        name = func.node.name
        passed = {}
        for param, node, t in given:
            if t and t[0] == "path":
                if name == "file_lock":
                    kinds = {"locks"}
                else:
                    kinds = {k for p, k in self.m.effects_of(fid) if p == param} or {"reads"}
                for kind in kinds:
                    self.touch(t[1], kind, line)
            elif isinstance(node, ast.Name) and node.id in self.params and (t is None or t[0] == "ext"):
                passed[param] = ("param", self.owner, node.id)
            elif t and t[0] in ("str", "seq", "alts"):
                passed[param] = t
        if not self.quiet:
            self.m.passed[fid].append(passed)
            self.site(n, fid, name, given, line)
        if func.cls == self.m.ledger and name == "set_post_state" and not self.quiet and not self.module.test:
            target = {p: t for p, _, t in given}.get(names[1] if len(names) > 1 else "")
            self.m.transitions.append(self.move(self.now(), _members(target), name, line))
        if self.module.test:
            self.test_call(n, args, line)
        return self.m.given_shape(func, given, self.module) or self.m.returns(fid)

    def now(self) -> list[str]:
        """The states the guards here leave open. Most of them is what an `else` leaves, which names none."""
        known = [s for s in self.states if s is not None]
        left = frozenset.intersection(*known) if known else frozenset(self.m.post_states)
        return sorted(left) if len(left) <= 0.7 * len(self.m.post_states) else ["any"]

    def move(self, before: list[str], after: set[str] | None, via: str, line: int) -> dict[str, Any]:
        return {
            "function": self.owner,
            "line": line,
            "via": via,
            "from": before or ["any"],
            "to": sorted(after) if after else ["any"],
        }

    def moved(self, n: ast.Call, base: Type, kws: dict[str, Type], line: int) -> None:
        """`post.model_copy(update={"state": PostState.queued})` moves a post without the setter."""
        update = kws.get("update")
        if n.func.attr != "model_copy" or not update or update[0] != "dictlit" or self.quiet or self.module.test:
            return
        state = update[1].get("state")
        if self.m.is_post_state(state):
            self.m.transitions.append(self.move(self.now(), _members(state), "model_copy", line))

    def site(self, n: ast.Call, fid: str, name: str, given: list[Given], line: int) -> None:
        """A place that opens, loads or saves the ledger, or writes a control file."""
        if self.module.test:
            return
        call = ""
        if self.m.funcs[fid].cls == self.m.ledger and name in ("transaction", "load", "save"):
            call = f"Ledger.{name}"
        elif name in ATOMIC_WRITERS or name == "file_lock":
            call = name
        if call:
            path = given[0][2] if given else None
            where = _store_name(path[1]) if path and path[0] == "path" and not path[1].startswith("§") else ""
            shown = where or (_short(given[0][1], 60) if given and call in ATOMIC_WRITERS else "")
            self.m.transactions.append(
                {"function": self.owner, "call": call, "line": line, "reads": [], "mutates": [], "file": shown}
            )

    def container(self, n: ast.Call, base: Type, name: str, args: list[Type], kws: dict[str, Type], line: int) -> Type:
        kind = base[0]
        if kind == "path":
            return self.path_method(n, base[1], name, args, kws, line)
        label = {"map": "dict", "dictlit": "dict", "seq": "list"}.get(kind, kind)
        self.add("library", f"{label}.{name}", line)
        if kind == "str":
            return base if name in ("strip", "rstrip", "lstrip", "lower", "encode") else _of_text(name)
        if name in MUTATORS or name in ("append", "extend", "add", "remove", "discard", "insert"):
            if kind == "map":
                self.table(base[1], "mutates", line)
            elif isinstance(n.func, ast.Attribute):
                self.unit_changed(n.func.value)
        if label == "dict":
            each = base[1] if kind == "dict" else _elem(base)
            if name in ("get", "pop", "setdefault"):
                if kind == "dictlit" and args and (keys := _strings(args[0])) and keys[0] in base[1]:
                    return base[1][keys[0]]
                return each if each is not None or len(args) < 2 else args[1]
            if name == "values":
                return ("list", each)
            if name == "items":
                return ("list", ("seq", [("ext", "builtins.str"), each]))
            return ("list", ("ext", "builtins.str")) if name == "keys" else base if name == "copy" else None
        return _elem(base) if name == "pop" else base if name == "copy" else None

    def path_method(self, n: ast.Call, path: str, name: str, args: list[Type], kws: dict[str, Type], line: int) -> Type:
        parent = path.rpartition("/")[0]
        if name == "with_name":
            found = _strings(args[0]) if args else []
            return ("path", f"{parent}/{found[0] if len(found) == 1 else '{name}'}".strip("/"))
        if name == "with_suffix":
            return (
                ("path", path.rpartition(".")[0] + (_strings(args[0]) or ["{suffix}"])[0]) if args else ("path", path)
            )
        if name in ("resolve", "expanduser", "absolute"):
            return ("path", path)
        if name == "open":
            mode = (_strings(args[0]) if args else _strings(kws.get("mode"))) or ["r"]
            self.touch(path, "writes" if set(mode[0]) & set("wa+") else "reads", line)
        elif name in PATH_READS or name in PATH_WRITES:
            self.touch(path, "reads" if name in PATH_READS else "writes", line)
        self.add("library", f"Path.{name}", line)
        if name in ("iterdir", "glob", "rglob"):
            named = _strings(args[0]) if args and name == "glob" else []
            return ("list", ("path", f"{path}/{named[0].replace('*', '{}') if len(named) == 1 else '{file}'}"))
        return ("ext", "builtins.str") if name == "read_text" else None

    def handed_over(self, name: str, given: list[Type], line: int) -> None:
        """A library that came as a value, `package("httplib").Session(transport)`, calls the methods of what it gets."""
        if name.startswith("typing.Any."):
            for cls in [self.m.classes[t[1]] for t in given if t and t[0] == "inst"]:
                for fid in [f for method, f in cls.methods.items() if not method.startswith("_")]:
                    self.add("uses", fid, line)

    def library(self, n: ast.Call, dotted: str, args: list[Type], kws: dict[str, Type], line: int) -> Type:
        """A call into the standard library or a dependency."""
        name = dotted.replace("()", "")
        first = args[0] if args else None
        self.add("library", name.removeprefix("builtins."), line)
        self.opened(name, args, kws, line)
        self.handed_over(name, [*args, *kws.values()], line)
        if name in ("os.getenv", "os.environ.get", "os.environ.pop", "os.environ.setdefault"):
            return self.environment(n, args, line)
        if name.startswith("builtins.str.") and "[" not in name:
            return _of_text(name.removeprefix("builtins.str."))
        if name == "pathlib.Path.home":
            return ("path", "~")
        if name in ("builtins.str", "os.fspath", "pathlib.Path"):
            if (first and first[0] == "path") or (first and first[0] == "str" and name != "pathlib.Path"):
                return first
            return ("ext", "pathlib.Path" if name == "pathlib.Path" else "builtins.str")
        if name in COLLECTS:
            return _collected(name, args)
        if name in PASS_ON:
            return args[1] if name == "typing.cast" and len(args) > 1 else first
        if name == "builtins.getattr" and len(args) > 1 and (names := _strings(args[1])):
            return self.by_name(first, names[0], line)
        if name == "builtins.super":
            owner = self.m.funcs.get(self.owner)
            bases = self.m.classes[owner.cls].bases if owner and owner.cls else []
            return next((("inst", b[1]) if b[0] == "class" else b for b in bases if b), ("ext", "builtins.object"))
        if name == "logging.getLogger":
            return ("ext", f"logging.getLogger[{(_strings(first) or ['root'])[0]}]")
        if found := re.fullmatch(r"logging\.getLogger\[(.+)\]\.(warning|error|exception|critical)", name):
            self.log_event(("str", found[1]), ("str", "log"), line)
        if name.endswith(".parse_args"):
            return ("args",)
        self.external(n, name, args, kws, line)
        if self.module.test:
            self.test_call(n, args, line)
        return ("ext", f"{name}()")

    def opened(self, name: str, args: list[Type], kws: dict[str, Type], line: int) -> None:
        """The files that this call reads, writes or deletes."""
        for index, kind in FILE_CALLS.get(name, ()):
            if index < len(args) and args[index] and args[index][0] == "path":
                self.touch(args[index][1], kind, line)
        if name == "builtins.open" and args and args[0] and args[0][0] == "path":
            mode = (_strings(args[1]) if len(args) > 1 else _strings(kws.get("mode"))) or ["r"]
            self.touch(args[0][1], "writes" if set(mode[0]) & set("wa+") else "reads", line)

    def environment(self, n: ast.Call, args: list[Type], line: int) -> Type:
        """`os.environ.get(name, default)`."""
        found = _strings(args[0] if args else None)
        for key in found:
            self.toggle(re.sub(r"_*\*$", "__*", _glob(key)), "reads", line)
        if not found and not self.quiet and not self.module.test:
            self.m.dynamic_env.append((self.owner, _short(n.args[0]) if n.args else "", line))
        default = args[1] if len(args) > 1 else None
        return default if default and default[0] == "str" else ("ext", "builtins.str")

    def by_name(self, of: Type, name: str, line: int) -> Type:
        """`getattr(of, name)`. A name that is put together at run time may mean any that starts like it."""
        stem, built, _ = name.partition("{")
        t = self.m.starting(of, stem) if built else self.m.attr(of, name)
        if t is None and not built and not self.quiet:
            self.m.named_only.append((self.owner, name, line, self.guard()))
        if t and t[0] == "map":
            self.table(t[1], "reads", line)
        elif t and t[0] == "prop":
            self.add("calls", t[1], line)
            return self.m.returns(t[1])
        self.use(t, line)
        return t

    # ---- the outside world ----
    def external(self, n: ast.Call, name: str, args: list[Type], kws: dict[str, Type], line: int) -> None:
        if self.quiet or self.module.test or self.owner == self.m.door:
            return
        found = re.fullmatch(r"requests(?:\.[Ss]ession)?\.(get|post|put|delete|patch|head|request)", name)
        if found or name == "http.client.HTTPConnection.request":
            verb = found[1].upper() if found else ""
            index = 1 if verb in ("REQUEST", "") else 0
            if index:
                verb = (_strings(args[0]) or ["?"])[0]
            url = args[index] if len(args) > index else kws.get("url")
            node = n.args[index] if len(n.args) > index else next((k.value for k in n.keywords if k.arg == "url"), None)
            text = (_strings(url) or [""])[0] or (_short(node) if node is not None else "")
            text = f"http://127.0.0.1:8787{text}" if name.startswith("http.client") else text
            e = self.element("http", "http call", verb, line, method=verb, url=text)
            if isinstance(node, ast.Name) and node.id in self.params:
                self.m.pending.append((e.id, self.owner, node.id))
            self.add("external", e.id, line)
        elif name.startswith("googleapiclient.discovery.build.") and name.endswith((".execute", ".next_chunk")):
            method = name.removeprefix("googleapiclient.discovery.build.").rpartition(".")[0]
            e = self.element(
                "http", "http call", method, line, method=method, url="https://youtube.googleapis.com/youtube/v3"
            )
            self.add("external", e.id, line)
        elif name.endswith("InstalledAppFlow.from_client_config.run_local_server"):
            e = self.element(
                "http",
                "http call",
                "consent page",
                line,
                method="GET",
                url="https://accounts.google.com/o/oauth2/v2/auth",
            )
            self.add("external", e.id, line)
        elif name in ("sentry_sdk.init", "sentry_sdk.capture_exception"):
            e = self.element("http", "http call", name.rpartition(".")[2], line, method="POST", url="SENTRY_DSN")
            self.add("external", e.id, line)
        elif re.fullmatch(r"subprocess\.(run|Popen|check_output|check_call|call)", name):
            node = n.args[0] if n.args else None
            program = self.m.program(args[0] if args else None)
            e = self.element("subprocess", "subprocess", program or "?", line, command=_short(node, 200))
            if program == "fanops":
                self.m.cli_calls.append((e.id, [w for x in args[0][1] for w in _strings(x)], line))
            if isinstance(node, ast.Name) and node.id in self.params:
                self.m.pending.append((e.id, self.owner, node.id))
            self.add("external", e.id, line)

    # ---- what a test reaches without calling it by name ----
    def test_call(self, n: ast.Call, args: list[Type], line: int) -> None:
        name = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
        first = _strings(args[0]) if args else []
        if name in VERBS and first and first[0].startswith("/"):
            for route in self.m.match_route(name.upper(), first[0]):
                self.add("requests", route, line)
        elif name == "main" and args and args[0] and args[0][0] == "seq":
            words = [w for t in args[0][1] for w in _strings(t)]
            self.m.cli_calls.append((self.owner, words, line))
        elif args and (REPLACES.fullmatch(_short(n.func)) or (name == "setattr" and self.is_module(args[0]))):
            if name in ("setenv", "delenv") and first:
                self.m.set_by_tests.append((self.owner, first[0], line))
            self.replaced(n.args, args, line)

    def is_module(self, t: Type) -> bool:
        """A name that an import gave. What a call returned carries its brackets."""
        return bool(t) and (t[0] == "module" or (t[0] == "ext" and "(" not in t[1] and t[1] not in FIXTURES.values()))

    def replaced(self, nodes: list[ast.expr], args: list[Type], line: int) -> None:
        """A test puts another thing in the place of this one: a part of the program, or what stands outside it."""
        first, second = _strings(args[0]), _strings(args[1]) if len(args) > 1 else []
        target = self.m.resolve(first[0]) if first and "." in first[0] else None
        text = first[0] if first else _short(nodes[0])
        if not first and second:
            target, text = self.m.attr(args[0], second[0]), f"{text}.{second[0]}"
        self.add("patches", target[1] if target and target[0] in ("func", "class", "const", "prop") else text, line)


def _unpinned(text: str) -> str:
    """A workflow without the versions of the actions it uses: a new one changes nothing that an entry says."""
    return re.sub(r"(\buses: [^\s@]+)@.*", r"\1", text)


def _get(node: yaml.MappingNode, key: str) -> yaml.Node:
    return next(v for k, v in node.value if k.value == key)


def build(root: Path, live: Live | None = None) -> Map:
    """The whole map of one repository."""
    sys.setrecursionlimit(20_000)
    m = Map(Path(root), live)
    m.live.read()
    m.index()
    m.templates = {f.partition("/templates/")[2]: f for f in m.texts if "/templates/" in f and f.endswith(".html")}
    m.walk()
    m.surround()
    m.judge()
    return m


FIELDS = ("works", "used", "result", "useful")
ENTRIES = ("launchd agent", *ENTRY)
type Entries = dict[str, dict[str, str]]


def leads(m: Map, table: Entries) -> dict[str, str]:
    """The elements that need a look, each with the reason."""
    wanted = {e.id for e in m.assessed()}
    out = {}
    for e in m.elements.values():
        entry = table.get(e.id, {})
        if e.verdict == "unreached":
            out[e.id] = "nothing reaches it"
        elif e.verdict == "test-only" and not e.facts.get("test"):
            out[e.id] = "only a test reaches it"
        elif e.verdict == "gated-off":
            out[e.id] = f"closed by {', '.join(e.facts.get('gates', ()))}"
        elif entry.get("meant") == "live" and e.verdict != "live":
            out[e.id] = "meant to run by itself, and only a person starts it"
        elif e.id in wanted and not entry:
            out[e.id] = "it has no entry"
        elif e.id in wanted and entry.get("hash") != e.hash:
            out[e.id] = "its entry is older than its code"
    return out


def refused(m: Map, table: Entries) -> list[str]:
    """Everything a pull request may not leave behind, each as `id: what is wrong`."""
    wanted = {e.id: e for e in m.assessed()}
    out = [f"{i}: {why}" for i, why in leads(m, table).items()]
    for i, entry in table.items():
        if i not in wanted:
            out.append(f"{i}: an entry of nothing")
            continue
        needs = [k for k in FIELDS if k != "works" or not wanted[i].doc] + ["meant"] * (i in m.starts)
        lacks = [k for k in needs if not entry.get(k)] + ["stage"] * (entry.get("stage") not in STAGES)
        if lacks:
            out.append(f"{i}: its entry has no {', '.join(lacks)}")
        elif not entry["useful"].startswith("Yes"):
            out.append(f"{i}: its verdict is not Yes")
        unknown = [name for k in FIELDS for name in fill(entry.get(k, ""), m)[1]]
        out += [f"{i}: its entry names {name}, which does not exist" for name in unknown]
    for e in m.edges:
        if e.kind == "patches":
            out.append(f"{e.src}: it replaces {e.dst}")
        elif e.kind == "unresolved" and not m.elements[e.src].facts.get("test"):
            out.append(f"{e.src}: its call of {e.dst} is not followed")
    unread = [e for e in m.elements.values() if e.kind == "file" and Path(e.file).suffix not in ("", *DOCUMENTS)]
    return out + [f"{e.id}: code that the map does not read" for e in unread]


def fill(text: str, m: Map) -> tuple[str, list[str]]:
    """An assessment's text with the live numbers it names, and the names that do not exist."""
    unknown: list[str] = []

    def value(found: re.Match[str]) -> str:
        kind, _, name = found[1].partition(":")
        written = m.elements.get(f"log:{name}") or m.elements.get(f"log:{name.partition('/')[0]}/*")
        if kind == "log" and (e := written):
            if not m.live.run_log:
                return "not read"
            if not e.facts.get("last"):
                return "never in run.log"
            return f"{e.facts['count']:,} in {LOG_WINDOW_DAYS} days, last {e.facts['last'][:10]}"
        if kind == "toggle" and (e := m.elements.get(f"toggle:{name}")):
            return (e.facts.get("effective") or e.facts["live"]) if m.live.env else "not read"
        table, _, state = name.partition(".")
        if kind == "rows" and f"table:{table}" in m.elements:
            rows = m.live.rows.get(table)
            return "not read" if rows is None else f"{rows['states'].get(state, 0) if state else rows['total']:,}"
        unknown.append(found[0])
        return found[0]

    return re.sub(r"\[\[([^\]]+)\]\]", value, text), unknown


def _stage(e: Element, m: Map, table: Entries) -> str:
    """An assessed element's own stage, else its module's."""
    entry = table.get(e.id) or table.get(e.module) or {}
    fixed = {
        "template": "studio",
        "script": "studio",
        "stylesheet": "studio",
        "file": "infra-ci",
        "shell script": "infra-ci",
        "post state": "ledger",
    }
    return entry.get("stage") or fixed.get(e.kind, "")


def _package(e: Element, m: Map) -> str:
    if e.kind == "package":
        return e.name
    if home := m.elements.get(e.module):
        return home.facts["package"]
    inside = [
        p
        for p in (x.name for x in m.elements.values() if x.kind == "package")
        if e.file.startswith(f"src/{p.replace('.', '/')}/")
    ]
    return max(inside, key=len, default="")


def _git_says(root: Path) -> tuple[str, str]:
    """The commit the tracked files are at, and when it was made."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(root), *args], check=False, capture_output=True, text=True
        ).stdout.strip()

    commit, _, when = git("log", "-1", "--format=%h %ct").partition(" ")
    changed = git("status", "--porcelain", "--untracked-files=no")
    return (commit or "none yet") + (" with uncommitted changes" if changed else ""), _utc(int(when)) if when else ""


def payload(m: Map, table: Entries) -> dict[str, Any]:
    """The map as the page reads it: lists, with every name written once."""
    elements = list(m.elements.values())
    at = {e.id: i for i, e in enumerate(elements)}
    kinds = [
        k
        for k in (*PROCESS, *ENTRY, "package", "module", *CLASSES, "function", "method", "constant", "test")
        if any(e.kind == k for e in elements)
    ]
    kinds += sorted({e.kind for e in elements} - set(kinds))
    files, packages = (
        sorted({e.file for e in elements if e.file}),
        sorted({e.name for e in elements if e.kind == "package"}),
    )
    kind_at, file_at, package_at = ({x: i for i, x in enumerate(xs)} for xs in (kinds, files, packages))
    entries = [e.id for e in elements if e.kind in ENTRIES]
    reached: dict[str, int] = defaultdict(int)
    for bit, eid in enumerate(entries):
        for other in m.reach[eid]:
            reached[other] |= 1 << bit
    sets = sorted(set(reached.values()))
    set_at = {bits: i for i, bits in enumerate(sets)}

    merged: dict[tuple[str, str, str], list[Any]] = {}
    for e in m.edges:
        shut = set() if is_open(e, m.live.values, None) else closing_toggles(e, m.live.values)
        held = merged.setdefault((e.src, e.dst, e.kind), [e.line, 0, shut])
        held[1] += e.count
        held[2] = held[2] | shut if held[2] and shut else set()
    edge_kinds = sorted({kind for _, _, kind in merged})
    kind_of = {k: i for i, k in enumerate(edge_kinds)}
    gates = sorted({", ".join(sorted(shut)) for _, _, shut in merged.values() if shut})
    gate_at = {g: i for i, g in enumerate(gates)}
    texts = sorted({dst for _, dst, _ in merged if dst not in at})
    text_at = {t: i for i, t in enumerate(texts)}
    edges: list[list[int]] = []
    loose: list[list[int]] = []
    for (src, dst, kind), (line, n, shut) in merged.items():
        if dst in at:
            edges.append(
                [at[src], at[dst], kind_of[kind], line, n, *([gate_at[", ".join(sorted(shut))]] if shut else [])]
            )
        else:
            loose.append([at[src], text_at[dst], kind_of[kind], line, n])
    names = {"route": "From the nearest Studio route", "command": "From a CLI command", "test": "From the nearest test"}
    judged: dict[str, list[Any]] = {}
    for src, dst, kind in merged:
        if (
            kind == "imports"
            and src in m.elements
            and m.elements[src].kind == "module"
            and (rule := m.rule_for(src[7:], dst[7:]))
        ):
            judged[f"{at[src]}>{at[dst]}"] = [at[rule[0]], rule[1]]
        elif kind == "imports" and (home := m.elements[src].module) and (rule := m.rule_for(home[7:], dst[7:])):
            judged[f"{at[home]}>{at[dst]}"] = [at[rule[0]], rule[1]]
    commit, committed = _git_says(m.root)
    live = m.live
    given = {
        "run_log": f"{live.log_lines:,} lines" if live.run_log else "",
        "ledger": f"{sum(r['total'] for t, r in live.rows.items() if f'table:{t}' in at):,} rows"
        if live.ledger
        else "",
        "env": f"{len(live.values)} names" if live.env else "",
        "launch_agents": f"{len(live.agents)} plists" if live.launch_agents else "",
    }
    return {
        "meta": {
            "commit": commit,
            "committed": committed,
            "read_at": live.read_at,
            "window": LOG_WINDOW_DAYS,
            "replaced": sum(e.count for e in m.edges if e.kind == "patches"),
            "history": m.history,
            "inputs": given,
        },
        "kinds": kinds,
        "assessedKinds": [k for k in kinds if k in ASSESSED],
        "verdicts": VERDICTS,
        "stages": STAGES,
        "files": files,
        "packages": packages,
        "elements": [
            [
                e.id,
                kind_at[e.kind],
                e.name,
                file_at.get(e.file, -1),
                e.line,
                e.end,
                e.doc,
                at.get(e.module, -1),
                VERDICTS.index(e.verdict) if e.verdict else -1,
                STAGES.index(stage) if (stage := _stage(e, m, table)) in STAGES else -1,
                package_at.get(_package(e, m), -1),
                set_at.get(reached.get(e.id, 0), -1),
                e.facts,
            ]
            for e in elements
        ],
        "assessed": {
            at[e.id]: {**{k: fill(entry.get(k, ""), m)[0] for k in FIELDS}, "meant": entry.get("meant", "")}
            for e in m.assessed()
            if (entry := table.get(e.id))
        },
        "leads": {at[i]: why for i, why in leads(m, table).items()},
        "edgeKinds": edge_kinds,
        "gates": gates,
        "texts": texts,
        "edges": edges,
        "loose": loose,
        "entries": [at[i] for i in entries],
        "sets": [f"{bits:x}" for bits in sets],
        "paths": {name: [at[came[e.id]] if e.id in came else -1 for e in elements] for name, came in m.ways.items()},
        "pathNames": {name: names.get(name, f"From {name}") for name in m.ways},
        "transactions": [
            {"f": at[t["function"]], **{k: t[k] for k in ("call", "line", "reads", "mutates", "file")}}
            for t in m.transactions
        ],
        "transitions": [
            {"f": at[t["function"]], **{k: t[k] for k in ("line", "via", "from", "to")}} for t in m.transitions
        ],
        "judged": judged,
        "envOnly": m.leftover_env,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--root", type=Path, default=HERE.parent, help="the repository to map")
    parser.add_argument("--assessments", type=Path, default=HERE / "system_map_assessments.json")
    parser.add_argument("--run-log", type=Path)
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--env", type=Path)
    parser.add_argument("--launch-agents", type=Path)
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--out", type=Path, help="write the page to this file")
    what.add_argument("--check", action="store_true", help="only name what is wrong")
    what.add_argument("--restamp", metavar="ID", help="this entry has been read again and is true of today's code")
    args = parser.parse_args(argv)
    m = build(args.root, Live(env=args.env, launch_agents=args.launch_agents, run_log=args.run_log, ledger=args.ledger))
    table: Entries = json.loads(args.assessments.read_text(encoding="utf-8"))
    if args.restamp:
        if args.restamp not in table or args.restamp not in m.elements:
            parser.exit(1, f"{args.restamp}: no such entry, or no such element\n")
        table[args.restamp]["hash"] = m.elements[args.restamp].hash
        args.assessments.write_text(json.dumps(table, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        return 0
    say = sys.stdout.write
    if args.out:
        page = payload(m, table)
        data = json.dumps(page, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        args.out.write_text(PAGE.replace("/*DATA*/", data), encoding="utf-8")
        links = len(page["edges"]) + len(page["loose"])
        say(f"{args.out}: {len(page['elements']):,} elements, {links:,} edges\n")
    found = refused(m, table)
    say("".join(f"{line}\n" for line in found))
    say(f"{len(m.assessed()):,} elements need an entry, {len(found)} refused\n")
    return 1 if found else 0


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FanOps system map</title>
<style>
:root{color-scheme:light;--page:#f9f9f9;--card:#fff;--ink:#191919;--ink2:#666;--line:#e7e7e7;--axis:#c2c2c2;--accent:#257de0;--wash:#edf4fd;
--live:#0aac23;--gated-off:#fbb315;--manual:#257de0;--test-only:#8a8a8a;--unreached:#dc3c3d;--none:#c2c2c2}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0b0b0b;--card:#191919;--ink:#efefef;--ink2:#9c9c9c;--line:#303030;--axis:#474747;
--accent:#338ced;--wash:#14263a;--manual:#338ced;--none:#474747}}
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{font:13px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--ink);background:var(--page);display:flex;flex-direction:column}
h1{font-size:16px;margin:0}h2{font-size:18px;margin:0;overflow-wrap:anywhere}h3{font-size:13px;margin:18px 0 6px}h4{font-size:12px;margin:10px 0 4px;color:var(--ink2);font-weight:600}
p{margin:4px 0}code,pre{font:12px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;overflow-wrap:break-word}pre{white-space:pre-wrap;margin:4px 0}
button,input,select{font:inherit;color:inherit}
button{background:var(--card);border:1px solid var(--axis);border-radius:6px;padding:3px 10px;cursor:pointer}
button:hover{background:var(--wash)}button[aria-selected=true],button[aria-pressed=true]{border-color:var(--accent);background:var(--wash);font-weight:600}
:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
a{color:var(--accent);text-decoration:none;cursor:pointer}a:hover{text-decoration:underline}
.dim{color:var(--ink2)}.num{font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap}
#top{display:flex;flex-wrap:wrap;gap:4px 18px;align-items:baseline;padding:10px 16px 6px;background:var(--card)}
#counts{position:relative}#counts summary{cursor:pointer}
#counts>div{position:absolute;z-index:6;display:flex;gap:28px;background:var(--card);border:1px solid var(--axis);border-radius:8px;padding:12px 16px;max-height:70vh;overflow:auto;box-shadow:0 6px 24px rgba(0,0,0,.18)}
#counts td{padding:1px 10px 1px 0}
#tabs{display:flex;flex-wrap:wrap;gap:6px;padding:0 16px 10px;background:var(--card);border-bottom:1px solid var(--line)}
#frame{flex:1;display:grid;grid-template-columns:218px minmax(0,1fr);min-height:0}
#filters{overflow:auto;border-right:1px solid var(--line);padding:8px 12px 24px;background:var(--card)}
#filters label{display:flex;gap:6px;align-items:center;padding:1px 0;cursor:pointer}#filters label>span:last-child{margin-left:auto}
#filters .head{display:flex;justify-content:space-between;align-items:baseline}#filters .head button{border:0;padding:0 2px;color:var(--accent);background:none;font-size:12px}
#view{overflow:auto;min-width:0;padding:14px 16px 40px}
.split{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,460px);gap:16px;align-items:start}.split.wide{grid-template-columns:320px minmax(0,1fr)}.split.flow{grid-template-columns:minmax(0,1fr) minmax(0,370px)}
.side{position:sticky;top:0;max-height:calc(100vh - 130px);overflow:auto;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-bottom:14px}.scroll{overflow:auto}
.badge{display:inline-flex;gap:5px;align-items:center;border:1px solid var(--axis);border-radius:99px;padding:0 9px 0 6px;font-size:12px;white-space:nowrap}
.chip{display:inline-flex;gap:4px;align-items:center;border:1px solid var(--line);border-radius:6px;padding:0 6px;margin:0 4px 4px 0;font-size:12px;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.warn{border-left:3px solid var(--unreached);padding:4px 10px;margin:8px 0;background:var(--page)}
.judge{border-left:3px solid var(--accent);padding:2px 0 2px 12px}.judge dt{font-weight:600;margin-top:8px}.judge dd{margin:0}
table{border-collapse:collapse;width:100%}th{text-align:left;font-weight:600;color:var(--ink2);position:sticky;top:-14px;background:var(--card);z-index:1}
th,td{padding:4px 10px 4px 0;vertical-align:top;border-bottom:1px solid var(--line)}th button{border:0;background:none;padding:0;font-weight:600;color:inherit;text-align:left}
tr[data-id]{cursor:pointer}tr[data-id]:hover,tr.on{background:var(--wash)}td{overflow-wrap:break-word}.tight{white-space:nowrap}td.wide{min-width:300px}td.name{min-width:190px;max-width:310px}td.some{max-width:150px;overflow-wrap:anywhere}td.opts{max-width:190px}td.opts div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}td code{overflow-wrap:break-word}.two td code{overflow-wrap:anywhere}
.tree button{display:flex;gap:6px;align-items:center;width:100%;border:0;background:none;padding:2px 4px;text-align:left;border-radius:4px}.tree button:hover,.tree button.on{background:var(--wash)}
.tree span.t{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.tree .n{margin-left:auto;color:var(--ink2)}.tree .in{margin-left:14px}
#q{width:100%;padding:6px 10px;border:1px solid var(--axis);border-radius:6px;background:var(--card);margin-bottom:8px}
svg{vertical-align:-2px}svg[role=img]{display:block}svg text{fill:var(--ink);font-size:11px}svg text.dim{fill:var(--ink2)}svg .hit{cursor:pointer}svg .hit:hover>rect:first-of-type,svg .hit:focus>rect:first-of-type{stroke:var(--accent)}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:0 28px}
#tip{position:fixed;z-index:9;pointer-events:none;background:var(--ink);color:var(--card);border-radius:6px;padding:6px 9px;font-size:12px;max-width:420px;display:none;white-space:pre-wrap;overflow-wrap:anywhere}
@media(max-width:1000px){#frame{grid-template-columns:minmax(0,1fr)}#filters{display:none}.split,.split.wide,.split.flow{grid-template-columns:minmax(0,1fr)}.side{position:static;max-height:none}}
</style>
</head>
<body>
<header id="top"></header>
<nav id="tabs" role="tablist"></nav>
<div id="frame"><aside id="filters" aria-label="Filters and legend"></aside><main id="view"></main></div>
<div id="tip" role="tooltip"></div>
<script type="application/json" id="data">/*DATA*/</script>
<script>
"use strict";
const D = JSON.parse(document.getElementById("data").textContent);
const $ = id => document.getElementById(id);
const NS = "http://www.w3.org/2000/svg";
function put(el, props, kids) {
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (typeof v !== "string" && typeof v !== "number" && k in el && !(el instanceof SVGElement)) el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat(9).filter(x => x != null && x !== false && x !== ""));
  return el;
}
const h = (tag, props, ...kids) => put(document.createElement(tag), props, kids);
const s = (tag, props, ...kids) => put(document.createElementNS(NS, tag), props, kids);
const fmt = n => n.toLocaleString("en-US");
const cut = (t, n) => t.length > n ? t.slice(0, n - 1) + "…" : t;
const pen = document.createElement("canvas").getContext("2d");
const fit = (t, px) => { pen.font = "11px " + getComputedStyle(document.body).fontFamily; if (pen.measureText(t).width <= px) return t; let n = t.length; while (n > 1 && pen.measureText(t.slice(0, n) + "…").width > px) n--; return t.slice(0, n) + "…"; };
const prose = t => t.split("`").map((x, i) => i % 2 ? h("code", {}, x) : x);  // our own texts mark code with backticks
const plural = (n, one, many) => `${fmt(n)} ${n === 1 ? one : many || one + "s"}`;
const day = ts => ts ? ts.slice(0, 16).replace("T", " ") : "";

// ---- the model ----
const E = D.elements.map((r, i) => ({i, id: r[0], kind: D.kinds[r[1]], name: r[2], file: D.files[r[3]] || "", line: r[4], end: r[5], doc: r[6].replace(/^# /, ""), module: r[7],
  verdict: D.verdicts[r[8]] || "", stage: D.stages[r[9]] || "", pkg: D.packages[r[10]] || "", set: r[11], facts: r[12] || {}}));
for (const e of E) { e.test = e.kind === "test" || !!e.facts.test; e.a = D.assessed[e.i]; e.lead = D.leads[e.i] || ""; e.key = (e.name + "\n" + e.id).toLowerCase(); }
const byId = new Map(E.map(e => [e.id, e]));
const out = E.map(() => []), inn = E.map(() => []), loose = E.map(() => []), held = E.map(() => []);
for (const r of D.edges) { const x = {a: r[0], b: r[1], kind: D.edgeKinds[r[2]], line: r[3], n: r[4], shut: D.gates[r[5]] || ""}; out[x.a].push(x); inn[x.b].push(x); }
for (const r of D.loose) loose[r[0]].push({text: D.texts[r[1]], kind: D.edgeKinds[r[2]], line: r[3], n: r[4]});
for (const e of E) {
  if (e.module >= 0 && e.module !== e.i) held[e.module].push(e.i);
  if (e.kind === "method") { const c = byId.get("class:" + e.id.slice(7).replace(/\.[^.]+$/, "")); if (c) held[c.i].push(e.i); }
  if (e.kind === "module") { const p = byId.get("package:" + e.pkg); if (p) held[p.i].push(e.i); }
}
const self = e => e.kind === "package" ? held[e.i].flatMap(m => [m, ...held[m]]) : [e.i, ...held[e.i]];
const DATA = new Set(["reads", "mutates", "writes", "locks", "logs", "external", "stamps", "sets"]);
const SIDE = new Set(["handles", "imports", "types", "transitions", "catches", "raises", "patches"]);
const flows = x => !DATA.has(x.kind) && !SIDE.has(x.kind) && !(x.kind === "loads" && E[x.b].kind === "module");  // Python loads the packages above every import
const CLASSY = new Set(["class", "pydantic model", "enum", "exception"]);

// ---- filters: each set holds what is switched off ----
const F = {kind: new Set(), verdict: new Set(), stage: new Set(), pkg: new Set(), tests: true};
const shown = e => !(F.tests && e.test) && !F.kind.has(e.kind) && !F.verdict.has(e.verdict) && !F.stage.has(e.stage) && !F.pkg.has(e.pkg);

// ---- one shape for each kind, one colour and mark for each verdict ----
const SHAPES = {
  "launchd agent": "M8 1l6 3.5v7L8 15l-6-3.5v-7z", "workflow": "M5 1h6l4 4v6l-4 4H5l-4-4V5z", "workflow job": "M5 1h6l4 4v6l-4 4H5l-4-4V5zM6 4L4 6v4l2 2h4l2-2V6l-2-2z",
  "git hook": "M4 1h3v8a2 2 0 0 0 4 0V7h3v2a5 5 0 0 1-10 0z", "agent hook": "M3 1h3v8a2 2 0 0 0 4 0h3a5 5 0 0 1-10 0zM10 2h4v4h-4z", "make target": "M2 2h12v4h-4v8H6V6H2z",
  "shell script": "M3 1l11 7-11 7z", "cli command": "M2 2l6 6-6 6V10.500L4.500 8 2 5.500zM9 11h6v3H9z", "route": "M1 6h8V2l6 6-6 6v-4H1z",
  "tick stage": "M8 1a7 7 0 1 0 0 14A7 7 0 0 0 8 1zM7 4h2v3.500h3v2H7z", "package": "M1 3h5l2 2h7v9H1z", "module": "M2 2h12v12H2z", "class": "M2 2h12v3H2zM2 7h12v7H2z",
  "pydantic model": "M2 2h12v3H2zM2 6.500h12v3H2zM2 11h12v3H2z", "enum": "M2 2h3v3H2zM7 2h7v3H7zM2 6.500h3v3H2zM7 6.500h7v3H7zM2 11h3v3H2zM7 11h7v3H7z",
  "exception": "M8 1l7 14H1zM7 6v4h2V6zM7 11.500v2h2v-2z", "function": "M8 2a6 6 0 1 0 0 12A6 6 0 0 0 8 2z", "method": "M8 2a6 6 0 1 0 0 12A6 6 0 0 0 8 2zM8 5.500a2.500 2.500 0 1 1 0 5 2.500 2.500 0 0 1 0-5z",
  "constant": "M8 1l7 7-7 7-7-7z", "test": "M1 9l2-2 3.500 3L13 3l2 2-8.500 9z", "template": "M3 1h6v5h5v9H3zM10.500 1L14 4.500h-3.500z", "script": "M10 1L3 9h4l-1 6 7-9H9z",
  "stylesheet": "M8 1c3 4 5 6 5 9a5 5 0 0 1-10 0c0-3 2-5 5-9z", "toggle": "M5 4h6a4 4 0 0 1 0 8H5a4 4 0 0 1 0-8zM11 6a2 2 0 1 0 0 4 2 2 0 0 0 0-4z",
  "ledger table": "M2 4c0-1.500 2.500-3 6-3s6 1.500 6 3-2.500 3-6 3-6-1.500-6-3zM2 7c1 1.500 3.500 2 6 2s5-.500 6-2v5c0 1.500-2.500 3-6 3s-6-1.500-6-3z", "control file": "M3 1h10v14H3zM5 4v1.500h6V4zM5 7v1.500h6V7zM5 10v1.500h4V10z",
  "log file": "M2 2h12v2H2zM2 6h8v2H2zM2 10h12v2H2zM2 13.500h6V15H2z", "data file": "M4 1h6l3 3v11H4z", "http call": "M4.500 13a3.500 3.500 0 0 1-.500-7A4.500 4.500 0 0 1 12.800 7 3 3 0 0 1 12 13z",
  "subprocess": "M8 1l1.800 3.200L13.500 3l-1 3.600L15 8l-2.500 1.400 1 3.600-3.700-1.200L8 15l-1.800-3.200L2.500 13l1-3.600L1 8l2.500-1.400-1-3.600 3.700 1.200z", "import contract": "M8 1l6 2v5c0 3.500-2.500 6-6 7-3.500-1-6-3.500-6-7V3z",
  "log event": "M3 1h2v14H3zM6 2h9l-2.500 3L15 8H6z", "error token": "M3 1l5 5 5-5 2 2-5 5 5 5-2 2-5-5-5 5-2-2 5-5-5-5z", "error set": "M5 3l4 10H1zM11 3l4 10h-4L9 8z", "except site": "M1 5h14a7 7 0 0 1-14 0z",
  "post state": "M5 4h6a4 4 0 0 1 0 8H5a4 4 0 0 1 0-8z", "file": "M4 1h8v14H4zM6 3v10h4V3z"};
const MARKS = {"live": "M2 8.500l2-2L6.500 9 12 3l2 2-7.500 8z", "gated-off": "M4 3h3v10H4zM9 3h3v10H9z", "manual": "M5 2l7 6-7 6z", "test-only": "M8 2l6 6-6 6-6-6zM8 5.500L5.500 8 8 10.500 10.500 8z", "unreached": "M4 2l4 4 4-4 2 2-4 4 4 4-2 2-4-4-4 4-2-2 4-4-4-4z"};
const color = v => `var(--${v || "none"})`;
const glyph = (d, fill, size = 13) => s("svg", {viewBox: "0 0 16 16", width: size, height: size, "aria-hidden": "true", style: "flex:none"}, s("path", {d, fill, "fill-rule": "evenodd"}));
const shape = (kind, verdict) => glyph(SHAPES[kind] || SHAPES.file, verdict === undefined ? "var(--ink2)" : color(verdict));
const badge = v => v ? h("span", {class: "badge"}, glyph(MARKS[v], color(v), 11), v) : h("span", {class: "badge dim"}, "no verdict");

// ---- tooltip ----
const tip = $("tip");
function hover(node, text) {
  const show = (x, y) => { tip.textContent = typeof text === "function" ? text() : text; tip.style.display = "block";
    tip.style.left = Math.min(x + 14, innerWidth - tip.offsetWidth - 8) + "px"; tip.style.top = Math.min(y + 14, innerHeight - tip.offsetHeight - 8) + "px"; };
  node.addEventListener("pointermove", ev => { ev.stopPropagation(); show(ev.clientX, ev.clientY); });
  node.addEventListener("focus", () => { const r = node.getBoundingClientRect(); show(r.left, r.bottom); });
  for (const ev of ["pointerleave", "blur"]) node.addEventListener(ev, () => { tip.style.display = "none"; });
  return node;
}
const about = e => `${e.id}\n${e.verdict || "no verdict"}${e.stage ? " · " + e.stage : ""}${e.file ? "\n" + e.file + ":" + e.line : ""}${e.doc ? "\n\n" + cut(e.doc, 260) : ""}`;

// ---- navigation: the address holds the view and the selected element ----
let view = "overview", picked = null;
const TABS = {overview: "System overview", modules: "Module map", explorer: "Explorer", states: "Post state machine", toggles: "Toggles", contracts: "Contracts", leads: "Leads"};
const go = (v, id) => { location.hash = v + (id ? "/" + encodeURIComponent(id) : ""); };
const link = (e, text) => hover(h("a", {href: "#explorer/" + encodeURIComponent(e.id)}, text || e.name), () => about(e));
const chip = e => h("span", {class: "chip"}, shape(e.kind, e.verdict), link(e, cut(e.name, 70)));
function clickable(node, act) { node.setAttribute("tabindex", "0"); node.setAttribute("role", "button"); node.addEventListener("click", act);
  node.addEventListener("keydown", ev => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); act(); } }); return node; }
function some(items, most, draw, empty) {
  if (!items.length) return empty ? h("p", {class: "dim"}, empty) : null;
  const box = h("div", {}, items.slice(0, most).map(draw));
  if (items.length > most) box.append(h("button", {onclick: ev => { ev.target.remove(); box.append(...items.slice(most).map(draw)); }}, `Show ${fmt(items.length - most)} more`));
  return box;
}

// ---- tables ----
const SORT = {};
function grid(name, cols, rows, most = 250) {
  const sort = SORT[name] || (SORT[name] = {col: cols.findIndex(c => c.first) , dir: 1});
  const box = h("div", {class: "scroll"});
  const draw = () => {
    const c = cols[sort.col];
    const sorted = c ? [...rows].sort((a, b) => { const x = c.v(a), y = c.v(b); return (x < y ? -1 : x > y ? 1 : 0) * sort.dir; }) : rows;
    const line = e => h("tr", {"data-id": e.id, class: picked === e ? "on" : "", onclick: ev => { if (e.id && !ev.target.closest("a")) go(view, e.id); }}, cols.map(c => h("td", {class: c.cls || ""}, c.show ? c.show(e) : String(c.v(e) ?? ""))));
    const body = h("tbody", {}, sorted.slice(0, most).map(line));
    box.replaceChildren(h("table", {}, h("thead", {}, h("tr", {}, cols.map((c, i) => h("th", {"aria-sort": i === sort.col ? (sort.dir > 0 ? "ascending" : "descending") : "none"},
      h("button", {onclick: () => { sort.dir = sort.col === i ? -sort.dir : 1; sort.col = i; draw(); }}, c.head + (i === sort.col ? (sort.dir > 0 ? " ↑" : " ↓") : "")))))), body),
      sorted.length > most ? h("button", {onclick: ev => { ev.target.remove(); body.append(...sorted.slice(most).map(line)); }}, `Show ${fmt(sorted.length - most)} more rows`) : "");
  };
  draw();
  return rows.length ? box : h("p", {class: "dim"}, "Nothing passes the filters.");
}

// ---- what reaches an element, and what the log says about it ----
const entrySets = new Map();
function entriesOf(e) {
  if (e.set < 0) return [];
  if (!entrySets.has(e.set)) { let bits = BigInt("0x" + D.sets[e.set]); const found = []; for (let k = 0; bits; k++, bits >>= 1n) if (bits & 1n) found.push(E[D.entries[k]]); entrySets.set(e.set, found); }
  return entrySets.get(e.set);
}
function pathFrom(start, i) {
  const from = D.paths[start]; if (!from || from[i] < 0) return null;
  const path = [i]; while (from[i] !== i && path.length < 80) path.push(i = from[i]);
  return path.reverse();
}
function testsOf(e) {
  const far = new Map(self(e).map(i => [i, 0])), todo = [...far.keys()], found = [];
  while (todo.length) { const i = todo.shift(); for (const x of inn[i]) if (!far.has(x.a) && !SIDE.has(x.kind) && x.kind !== "sets") { far.set(x.a, far.get(i) + 1); (E[x.a].kind === "test" ? found : todo).push(x.a); } }
  return found.map(i => ({e: E[i], far: far.get(i)})).sort((a, b) => a.far - b.far);
}
const eventsFrom = list => [...new Set(list.flatMap(i => out[i].filter(x => x.kind === "logs").map(x => x.b)))].map(i => E[i]).sort((a, b) => (b.facts.last || "").localeCompare(a.facts.last || ""));
function evidence(e) {
  if (e.kind === "log event") return {how: "", events: [e]};
  const mine = self(e), known = new Set(mine), agent = e.kind === "launchd agent"; let level = mine, events = eventsFrom(mine);
  if (events.length) return {how: "", events};
  do {
    level = [...new Set(level.flatMap(i => out[i].filter(flows).map(x => x.b)))].filter(i => !known.has(i)); level.forEach(i => known.add(i));
    events = eventsFrom(level);
  } while (agent && level.length && !events.some(x => x.facts.last));
  if (events.length) return {how: agent ? "from what it starts" : "through what it calls", events};
  const above = [...new Set(mine.flatMap(i => inn[i].filter(x => !SIDE.has(x.kind) && !E[x.a].test).map(x => x.a)))]; events = eventsFrom(above);
  return {how: events.length ? "from what uses it" : "", events};
}
const lastSeen = e => { const found = evidence(e).events[0]; return found && found.facts.last || ""; };
const eventText = e => e.facts.last ? `${fmt(e.facts.count || 0)} in ${D.meta.window} days, last ${day(e.facts.last)}` : D.meta.inputs.run_log ? "never in run.log" : "run.log not read";
function evidenceBlock(e) {
  const {how, events} = evidence(e);
  if (!events.length) return h("p", {class: "dim"}, "Live log evidence: neither it nor anything next to it writes to run.log.");
  return h("div", {}, h("p", {class: "dim"}, "Live log evidence" + (how ? ", " + how : "") + ":"), some(events, 4, x => h("p", {}, link(x), h("span", {class: "dim"}, " — " + eventText(x)))));
}

// ---- the detail panel ----
const LEAD = "Check `as` imports, lazy imports and dispatch tables before deleting it.";
const where = e => h("code", {}, e.file + (e.line ? ":" + e.line : ""));
function list(title, edges, side, most = 12) {
  const seen = new Map();
  for (const x of edges) { const k = side === "a" ? x.a : x.b; const t = seen.get(k) || {e: E[k], kinds: new Set(), n: 0, shut: x.shut}; t.kinds.add(x.kind); t.n += x.n; if (!x.shut) t.shut = ""; seen.set(k, t); }
  const items = [...seen.values()].sort((a, b) => a.e.test - b.e.test || a.e.name.localeCompare(b.e.name));
  return items.length ? h("div", {}, h("h4", {}, `${title} (${fmt(items.length)})`), some(items, most, t => h("div", {}, shape(t.e.kind, t.e.verdict), " ", link(t.e), h("span", {class: "dim"}, " " + [...t.kinds].filter(k => k !== "calls").join(", ") + (t.shut ? ` · closed today by ${t.shut}` : ""))))) : null;
}
function rows(pairs) { const kept = pairs.filter(p => p[1] != null && p[1] !== "" && !(Array.isArray(p[1]) && !p[1].length)); return kept.length ? h("table", {}, h("tbody", {}, kept.map(([k, v]) => h("tr", {}, h("td", {class: "dim tight"}, k), h("td", {}, v))))) : null; }
const lines = a => (a || []).map(x => h("div", {}, h("code", {}, x)));
function facts(e) {
  const f = e.facts, t = [];
  t.push(rows([
    ["Signature", f.signature && h("code", {}, f.signature)], ["Decorators", lines(f.decorators)], ["Bases", lines(f.bases)], ["Value", f.value && h("code", {}, f.value)], ["Members", lines(f.members)],
    ["Lines", f.lines && fmt(f.lines)], ["Modules", f.modules && fmt(f.modules)], ["Catches", f.catches && `${f.catches.join(", ")}; then ${f.then}`],
    ["Method", f.method], ["Path", f.path], ["Renders", (f.templates || []).map(x => byId.get(x)).filter(Boolean).map(chip)], ["System", f.system], ["URL", f.url && h("code", {}, f.url)], ["Command", f.command && h("code", {}, f.command)],
    ["Vendor briefs", (f.briefs || []).length ? lines(f.briefs) : f.briefs && "none of the tracked briefs describes it"], ["Docs", lines(f.docs)],
    ["Declared in Settings", f.declared === undefined ? "" : f.declared ? "yes" : "no: the code reads it, Settings does not declare it"], ["Read by the code", f.read === false ? "no: Settings declares it and nothing reads it" : ""],
    ["Type", f.type && h("code", {}, f.type)], ["Default", e.kind === "toggle" ? h("code", {}, f.default || "none") : ""],
    ["Live value", f.live], ["Works out as", f.effective], ["Columns", f.columns && f.columns.join(", ")], ["Posts now", f.posts !== undefined ? fmt(f.posts) : ""],
    ["Rows now", f.rows && h("div", {}, fmt(f.rows.total), Object.entries(f.rows.states).sort((a, b) => b[1] - a[1]).map(([k, n]) => h("span", {class: "chip"}, `${k} ${fmt(n)}`)))],
    ["Plist written by", f.writer && byId.get(f.writer) && chip(byId.get(f.writer))], ["Program", f.program && h("code", {}, f.program)], ["Kept alive", f.keep_alive], ["Interval", f.interval && h("code", {}, f.interval)],
    ["Installed on this Mac", e.kind === "launchd agent" ? f.installed ? h("div", {}, h("code", {}, f.installed.program), h("div", {}, f.installed.interval), Object.entries(f.installed.env).map(([k, v]) => h("div", {}, h("code", {}, `${k}=${v}`)))) : "not read" : ""],
    ["Title", f.title], ["Triggers", f.triggers && f.triggers.join(", ")], ["Schedule", f.schedule && f.schedule.join(", ")], ["Runs on", f.runs_on], ["Timeout", f.timeout && `${f.timeout} ${e.kind === "agent hook" ? "s" : "min"}`], ["Advisory", f.advisory && "yes: it cannot fail the run"], ["Steps", lines(f.steps)],
    ["Entry", f.entry && h("code", {}, f.entry)], ["Files", f.files && h("code", {}, f.files)], ["Runs at", f.stages && f.stages.join(", ")],
    ["Order in the tick", f.order], ["Switched by", f.switches && f.switches.length ? f.switches.map(n => byId.get("toggle:" + n)).filter(Boolean).map(chip) : ""],
    ["Rule", f.type && e.kind === "import contract" ? `${(f.source_modules || []).join(", ")} may not import ${(f.forbidden_modules || []).join(", ")}` : ""], ["Allowed", lines(f.allowed_imports)], ["Exceptions today", lines(f.ignored_imports)],
    ["Functions", f.functions && f.functions.length ? h("code", {}, f.functions.join(", ")) : ""], ["Environment names built at run time", lines(f.reads_env_by)], ["Seen in the log as", lines(f.seen_as)],
  ]));
  if (f.fields) t.push(h("h4", {}, "Fields"), h("table", {}, h("tbody", {}, f.fields.map(x => h("tr", {}, h("td", {}, h("code", {}, x.name)), h("td", {}, h("code", {}, x.type)), h("td", {class: "dim"}, x.default ? h("code", {}, "= " + x.default) : ""))))));
  if (f.options && f.options.length) t.push(h("h4", {}, "Options"), h("table", {}, h("tbody", {}, f.options.map(x => h("tr", {}, h("td", {class: "tight"}, h("code", {}, x.name)), h("td", {}, x.help), h("td", {class: "dim"}, x.default ? "default " + x.default : ""))))));
  const mine = new Set(self(e)), table = e.kind === "ledger table" ? e.name : "", file = e.id.startsWith("store:") ? e.name : "";
  const sites = D.transactions.filter(x => mine.has(x.f) || (table && (x.reads.includes(table) || x.mutates.includes(table))) || (file && x.file === file));
  if (sites.length) t.push(h("h4", {}, `Transaction sites (${sites.length})`), some(sites, 10, x => h("div", {}, h("code", {}, x.call), " in ", link(E[x.f]), h("span", {class: "dim"}, ` line ${x.line}` + (x.mutates.length ? ` · changes ${x.mutates.join(", ")}` : "") + (x.reads.length ? ` · reads ${x.reads.join(", ")}` : "") + (x.file ? ` · ${x.file}` : "")))));
  const moves = D.transitions.filter(x => mine.has(x.f) || (e.kind === "post state" && (x.from.includes(e.name) || x.to.includes(e.name))));
  if (moves.length) t.push(h("h4", {}, `Post state changes (${moves.length})`), some(moves, 10, x => h("div", {}, `${x.from.join(" | ")} → ${x.to.join(" | ")} `, link(E[x.f]), h("span", {class: "dim"}, ` line ${x.line}`))));
  return t.filter(Boolean);
}
function written(e) {
  if (e.a) return h("dl", {class: "judge"}, [["How it works", e.a.works], ["How it is used", e.a.used], ["What it contributes", e.a.result], ["Is it useful", e.a.useful], ["Meant to run", {live: "by itself", manual: "by hand"}[e.a.meant]]].filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, prose(v))]));
  if (e.lead) return null;
  const home = e.module >= 0 && e.module !== e.i ? E[e.module] : null;
  return home ? [h("p", {class: "dim"}, "Assessed with its module, ", link(home), ":"), home.a && h("p", {}, prose(home.a.useful))] : h("p", {class: "dim"}, "This kind carries no written assessment.");
}
function mechanical(e) {
  const mine = self(e), inside = new Set(mine), o = mine.flatMap(i => out[i]).filter(x => !inside.has(x.b)), into = mine.flatMap(i => inn[i]).filter(x => !inside.has(x.a));
  const tests = testsOf(e), found = entriesOf(e), data = o.filter(x => DATA.has(x.kind)), kindOf = i => E[i].kind;
  const text = (kind, title) => { const all = new Map(); for (const i of mine) for (const x of loose[i]) if (x.kind === kind) all.set(x.text, (all.get(x.text) || 0) + x.n); return all.size ? h("details", {}, h("summary", {}, `${title} (${all.size})`), h("p", {}, h("code", {}, [...all.keys()].sort().join(", ")))) : null; };
  const group = kinds => found.filter(x => kinds.includes(x.kind));
  const reach = [["launchd agents", group(["launchd agent"])], ["Daemon tick stages", group(["tick stage"])], ["Studio routes", group(["route"])], ["CLI commands", group(["cli command"])]].filter(g => g[1].length);
  return h("div", {class: "two"},
    h("div", {}, h("h3", {}, "How it works"),
      list("Calls and uses", o.filter(x => flows(x) || x.kind === "raises" || x.kind === "catches"), "b"), list("Imports", o.filter(x => x.kind === "imports"), "b"),
      list("Reads and writes", data.filter(x => ["ledger table", "control file", "log file", "data file"].includes(kindOf(x.b))), "b"), list("Toggles", data.filter(x => kindOf(x.b) === "toggle"), "b"),
      list("External calls", data.filter(x => x.kind === "external"), "b"), list("Log events", data.filter(x => x.kind === "logs"), "b"), list("Error tokens", data.filter(x => x.kind === "stamps"), "b"), list("Except sites", mine.flatMap(i => out[i]).filter(x => x.kind === "handles"), "b", 6),
      text("library", "Library calls"), text("patches", "What it replaces outside the program"), text("unresolved", "Calls whose target could not be resolved")),
    h("div", {}, h("h3", {}, "How it is used"),
      list("Used by", into.filter(x => x.kind !== "imports" && x.kind !== "types" && !E[x.a].test), "a"), list("Named in annotations by", into.filter(x => x.kind === "types" && !E[x.a].test), "a", 6), list("Imported by", into.filter(x => x.kind === "imports" && !E[x.a].test), "a"),
      h("h4", {}, "Reached from"), reach.length ? reach.map(([name, items]) => h("div", {}, h("span", {class: "dim"}, `${name} (${items.length}) `), some(items, 8, chip))) : h("p", {class: "dim"}, "No process or entry point reaches it with today's toggles."),
      h("h4", {}, `Tests that reach it (${fmt(tests.length)})`), some(tests, 8, t => h("div", {}, shape("test", "test-only"), " ", link(t.e), h("span", {class: "dim"}, t.far === 1 ? " directly" : ` ${t.far} calls away`)), "No test reaches it.")));
}
function detail(e, wide) {
  const gates = e.facts.gates || [];
  return h("article", {},
    h("p", {class: "dim"}, shape(e.kind), " ", e.kind, e.stage ? ` · ${e.stage}` : "", e.pkg ? ` · ${e.pkg}` : ""), h("h2", {}, e.name),
    h("p", {}, where(e)), h("p", {}, badge(e.verdict), gates.length ? h("span", {class: "dim"}, " closed by ", gates.join(", ")) : ""),
    e.lead ? h("p", {class: "warn"}, `Lead: ${e.lead}.`, e.verdict === "unreached" ? prose(` ${LEAD}`) : "") : "", evidenceBlock(e),
    !wide ? h("p", {}, h("a", {href: "#explorer/" + encodeURIComponent(e.id)}, "Open in the Explorer")) : "",
    wide ? neighbourhood(e) : "",
    h("div", {class: wide ? "two" : ""}, h("div", {}, h("h3", {}, "Written assessment"), written(e)), h("div", {}, h("h3", {}, "What it does"), e.doc ? h("pre", {}, e.doc) : h("p", {class: "dim"}, "It has no docstring."), facts(e))),
    mechanical(e));
}

// ---- the neighbourhood drawing ----
let depth = 1; const opened = new Set();
const DOTTED = new Set(["package", "module", ...CLASSY, "function", "method", "constant", "error set", "test"]), FILES = new Set(["control file", "data file", "log file", "file"]);
function brief(e) {
  if (DOTTED.has(e.kind)) return e.name.split(".").pop();
  const parts = FILES.has(e.kind) ? e.name.split("/") : [e.name], last = parts.pop();
  return last.startsWith("{") && parts.length ? parts.pop() + "/" + last : last;
}
function box(e, x, y, w, note) {
  const g = s("g", {class: "hit", transform: `translate(${x},${y})`}, s("rect", {width: w, height: 22, rx: 5, fill: "var(--card)", stroke: picked === e ? "var(--accent)" : "var(--axis)", "stroke-width": picked === e ? 2 : 1}),
    s("g", {transform: "translate(6,5) scale(.75)"}, s("path", {d: SHAPES[e.kind] || SHAPES.file, fill: color(e.verdict), "fill-rule": "evenodd"})), s("text", {x: 23, y: 15}, note ? s("tspan", {class: "dim", fill: "var(--ink2)"}, note + " ") : "", fit(brief(e), w - 28 - (note ? note.length * 6 : 0))));
  return clickable(hover(g, () => about(e)), () => go("explorer", e.id));
}
const curve = (x1, y1, x2, y2) => { const m = (x1 + x2) / 2; return `M${x1} ${y1}C${m} ${y1} ${m} ${y2} ${x2} ${y2}`; };
function neighbourhood(e) {
  const W = 190, GAP = 46, ROW = 27, MOST = 14, holder = h("div", {class: "card"});
  const isModule = e.kind === "module", wants = x => isModule ? x.kind === "imports" : flows(x) || ((CLASSY.has(e.kind) || e.kind === "constant") && ["types", "raises", "catches"].includes(x.kind)) || (e.verdict !== undefined && ["toggle", "log event", "error token", "ledger table", "control file", "log file", "data file", "http call", "subprocess", "except site", "post state"].includes(e.kind) && !["types", "imports"].includes(x.kind));
  const mine = CLASSY.has(e.kind) || e.kind === "package" ? self(e) : [e.i];
  const step = (from, side, seen) => { const next = new Map(); for (const i of from) for (const x of side < 0 ? inn[i] : out[i]) { const k = side < 0 ? x.a : x.b; if (wants(x) && !seen.has(k) && !(F.tests && E[k].test)) { if (!next.has(k)) next.set(k, []); next.get(k).push({to: i, shut: x.shut, kind: x.kind}); } } return next; };
  const rank = v => { const i = D.verdicts.indexOf(v); return i < 0 ? 9 : i; };
  const draw = () => {
    const columns = [];
    for (const side of [-1, 1]) { const seen = new Set(mine); let from = mine; for (let d = 1; d <= depth; d++) { const next = step(from, side, seen); for (const k of next.keys()) seen.add(k);
      const all = [...next.keys()].sort((a, b) => rank(E[a].verdict) - rank(E[b].verdict) || E[a].name.localeCompare(E[b].name)), key = `${e.i}/${side}/${d}`, keep = opened.has(key) ? all : all.slice(0, MOST);
      columns.push({side, d, all, keep, key, next}); from = keep; } }
    const around = new Map(); for (const i of [e.i, ...held[e.i]]) for (const x of out[i]) if (DATA.has(x.kind)) { const t = around.get(x.b) || new Set(); t.add(x.kind); around.set(x.b, t); }
    const near = [...around].map(([i, kinds]) => ({e: E[i], note: [...kinds].join("+")})), above = near.filter(t => t.e.kind === "toggle"), below = near.filter(t => t.e.kind !== "toggle").sort((a, b) => a.e.kind.localeCompare(b.e.kind));
    const cap = (items, key) => opened.has(`${e.i}/${key}`) ? items : items.slice(0, 10), up = cap(above, "up"), down = cap(below, "down");
    const width = (2 * depth + 1) * (W + GAP) + 40, mid = depth * (W + GAP) + 10, nodes = [], wires = [];
    // the way in, from each launchd agent and the nearest route, command and test
    let y = 4; const ways = Object.keys(D.paths).map(name => [name, pathFrom(name, e.i)]).filter(([, p]) => p && p.length > 1);
    for (const [name, path] of ways) {
      nodes.push(s("text", {x: 4, y: y + 11, class: "dim"}, D.pathNames[name])); y += 17; let x = 4;
      path.forEach((i, k) => { const w = Math.min(230, 32 + Math.min(brief(E[i]).length, 30) * 6.4); if (x + w > Math.max(width, 900)) { x = 24; y += 28; }
        if (k) nodes.push(s("path", {d: `M${x + 2} ${y + 7}l5 4-5 4`, fill: "none", stroke: "var(--ink2)"})); x += k ? 12 : 0; nodes.push(box(E[i], x, y, w)); x += w + 4; });
      y += 34;
    }
    const tallest = Math.max(1, ...columns.map(c => c.keep.length + (c.all.length > c.keep.length ? 1 : 0))) * ROW, half = Math.max(tallest / 2, up.length * ROW + 40, 20), cy = y + half + 10;
    const at = new Map(mine.map(i => [i, [mid, cy]]));
    nodes.push(box(e, mid, cy - 11, W));
    for (const c of columns) { const x = mid + c.side * c.d * (W + GAP), top = cy - (c.keep.length + (c.all.length > c.keep.length ? 1 : 0)) * ROW / 2;
      c.keep.forEach((k, n) => { const ny = top + n * ROW + ROW / 2; for (const l of c.next.get(k)) { const p = at.get(l.to); if (!p) continue; const [x1, x2] = c.side < 0 ? [x + W, p[0]] : [p[0] + W, x], [y1, y2] = c.side < 0 ? [ny, p[1]] : [p[1], ny];
          wires.push(s("path", {d: curve(x1, y1, x2, y2), fill: "none", stroke: l.shut ? "var(--gated-off)" : "var(--axis)", "stroke-width": 1.2, "stroke-dasharray": l.shut ? "4 3" : null})); }
        at.set(k + (c.side < 0 ? 0 : 0), [x, ny]); nodes.push(box(E[k], x, ny - 11, W)); });
      if (c.all.length > c.keep.length) nodes.push(clickable(s("g", {class: "hit", transform: `translate(${x},${top + c.keep.length * ROW + 3})`}, s("rect", {width: W, height: 20, rx: 5, fill: "var(--wash)", stroke: "var(--axis)"}), s("text", {x: 8, y: 14}, `Show ${fmt(c.all.length - c.keep.length)} more`)), () => { opened.add(c.key); draw(); }));
      if (c.all.length) nodes.push(s("text", {x, y: top - 5, class: "dim"}, `${c.side < 0 ? isModule ? "imported by" : "callers" : isModule ? "imports" : "callees"}${c.d > 1 ? `, ${c.d} steps` : ""} (${fmt(c.all.length)})`)); }
    up.forEach((t, n) => { const ny = cy - 44 - n * ROW; nodes.push(box(t.e, mid, ny - 11, W, t.note)); });
    if (up.length) { wires.push(s("path", {d: `M${mid + W / 2} ${cy - 12}V${cy - 33}`, stroke: "var(--axis)"})); if (above.length > up.length) nodes.push(more(mid, cy - 44 - up.length * ROW - 10, above.length - up.length, "up")); }
    down.forEach((t, n) => { const ny = cy + 44 + n * ROW; nodes.push(box(t.e, mid, ny - 11, W, t.note)); });
    if (down.length) { wires.push(s("path", {d: `M${mid + W / 2} ${cy + 12}V${cy + 33}`, stroke: "var(--axis)"})); if (below.length > down.length) nodes.push(more(mid, cy + 44 + down.length * ROW - 10, below.length - down.length, "down")); }
    const height = cy + Math.max(half, 60 + (down.length + (below.length > down.length ? 1 : 0)) * ROW) + 14;
    function more(x, yy, n, key) { return clickable(s("g", {class: "hit", transform: `translate(${x},${yy})`}, s("rect", {width: W, height: 20, rx: 5, fill: "var(--wash)", stroke: "var(--axis)"}), s("text", {x: 8, y: 14}, `Show ${n} more`)), () => { opened.add(`${e.i}/${key}`); draw(); }); }
    const hidden = F.tests ? new Set(mine.flatMap(i => inn[i]).filter(x => wants(x) && E[x.a].test).map(x => x.a)).size : 0;
    holder.replaceChildren(h("div", {style: "display:flex;gap:8px;align-items:center;flex-wrap:wrap"}, h("strong", {}, "Neighbourhood"), h("span", {class: "dim"}, "depth"), [1, 2, 3].map(d => h("button", {"aria-pressed": String(d === depth), onclick: () => { depth = d; draw(); }}, String(d))),
      h("span", {class: "dim"}, "Dashed yellow: closed today by a toggle." + (hidden ? ` ${plural(hidden, "test caller")} hidden.` : ""))), h("div", {class: "scroll"}, s("svg", {width: Math.max(width, ways.length ? 910 : 0), height, role: "img", "aria-label": `Neighbourhood of ${e.name}`}, wires, nodes)));
  };
  draw();
  return holder;
}
// ---- view 1: the system overview ----
let chosen = null;
function overviewModel() {
  const by = (items, key) => { const m = new Map(); for (const e of items) { const k = key(e); if (!m.has(k)) m.set(k, []); m.get(k).push(e); } return [...m]; };
  const of = (...kinds) => E.filter(e => kinds.includes(e.kind) && !e.test && shown(e)), row = (label, els, more) => ({label, els, ...more}), one = e => row(e.name, [e], {single: true});
  const modules = of("module"), routes = of("route"), commands = of("cli command"), http = of("http call"), programs = of("subprocess");
  const systems = by(http.flatMap(e => (e.facts.system || "?").split(", ").map(n => ({n, e}))), x => x.n).map(([n, xs]) => row(n, [...new Set(xs.map(x => x.e))]));
  const ran = by(programs.flatMap(e => e.name.split(", ").map(n => ({n, e}))), x => x.n).map(([n, xs]) => row(n, xs.map(x => x.e)));
  const top = n => n.split("/")[0] || n;
  return [
    {title: "Processes", w: 176, parts: [["launchd", of("launchd agent").map(one)], ["GitHub Actions", of("workflow").map(one)], ["On this Mac, by hand or by git", [row("git hooks", of("git hook")), row("agent hooks", of("agent hook")), row("make targets", of("make target")), row("shell scripts", of("shell script"))]]]},
    {title: "Entry points", w: 236, parts: [["Daemon tick, in order", of("tick stage").sort((a, b) => a.facts.order - b.facts.order).map(e => ({...one(e), label: `${e.facts.order}  ${e.name}`}))],
      ["Studio routes, by module", by(routes, e => e.module >= 0 ? E[e.module].name.split(".").pop() : "").map(([k, els]) => row(k, els))], ["CLI commands, by stage", D.stages.map(st => row(st, commands.filter(e => e.stage === st))).concat(row("no stage yet", commands.filter(e => !e.stage)))]]},
    {title: "Stages", w: 208, tall: true, parts: [["", D.stages.filter(st => !F.stage.has(st)).map(st => row(st, modules.filter(e => e.stage === st), {stage: st}))]]},
    {title: "Data and the outside world", w: 226, parts: [["Ledger tables", of("ledger table").map(one)], ["Files", [row("control files", of("control file")), row("log files", of("log file")), ...by(of("data file"), e => top(e.name)).sort((a, b) => a[0].localeCompare(b[0])).map(([k, els]) => row(k, els))]],
      ["Services", systems.sort((a, b) => a.label.localeCompare(b.label))], ["Programs", ran.sort((a, b) => a.label.localeCompare(b.label))]]},
  ];
}
function overview() {
  const cols = overviewModel(), GAP = 54, place = new Map(), wires = new Map(), nodes = []; let x = 0, height = 0;
  for (const c of cols) { c.x = x; let y = 24; nodes.push(s("text", {x, y: 12, "font-weight": 600}, c.title));
    for (const [title, list] of c.parts) { const kept = list.filter(r => r.els.length || r.stage); if (!kept.length) continue; if (title) { nodes.push(s("text", {x, y: y + 11, class: "dim"}, title)); y += 17; }
      for (const r of kept) { r.x = x; r.y = y; r.w = c.w; r.h = c.tall ? 50 : 18; r.key = c.title + "/" + title + "/" + r.label; y += r.h + (c.tall ? 8 : 2); for (const e of r.els) if (!c.tall) place.set(e.i, [...(place.get(e.i) || []), r]); r.col = c; } y += 8; }
    height = Math.max(height, y); x += c.w + GAP; }
  const every = cols.flatMap(c => c.parts.flatMap(p => p[1])).filter(r => r.key), stageRow = new Map(every.filter(r => r.stage).map(r => [r.stage, r]));
  const wire = (a, b, n = 1) => { if (!a || !b) return; const k = a.key + ">" + b.key, w = wires.get(k) || {a, b, n: 0}; w.n += n; wires.set(k, w); };
  for (const r of every.filter(r => r.col.title === "Entry points")) for (const e of r.els) { wire(r, stageRow.get(e.stage)); for (const p of entriesOf(e)) if (p.kind === "launchd agent") for (const q of place.get(p.i) || []) wire(q, r); }
  for (const e of E) if (!e.test && e.stage && stageRow.has(e.stage)) for (const t of out[e.i]) if (DATA.has(t.kind)) for (const r of place.get(t.b) || []) if (r.col === cols[3]) wire(stageRow.get(e.stage), r, t.n);
  const all = [...wires.values()], sel = every.find(r => r.key === chosen), touches = new Set(sel ? all.filter(w => w.a === sel || w.b === sel).flatMap(w => [w.a, w.b]) : every); if (sel) touches.add(sel);
  const drawn = all.map(w => { const hot = sel && (w.a === sel || w.b === sel); return hover(s("path", {d: curve(w.a.x + w.a.w, w.a.y + w.a.h / 2, w.b.x, w.b.y + w.b.h / 2), fill: "none", stroke: hot ? "var(--accent)" : "var(--axis)", "stroke-width": Math.min(6, 1 + Math.log2(w.n) * .55).toFixed(1), opacity: sel ? hot ? .9 : .08 : .38}), `${w.a.label} → ${w.b.label}: ${w.n}`); });
  for (const r of every) { const dead = !touches.has(r), e = r.single ? r.els[0] : null, g = s("g", {class: "hit", transform: `translate(${r.x},${r.y})`, opacity: dead ? .3 : 1}, s("rect", {width: r.w, height: r.h, rx: 5, fill: r === sel ? "var(--wash)" : "var(--card)", stroke: r === sel ? "var(--accent)" : "var(--line)"}));
    if (r.stage) { const inside = E.filter(e => e.stage === r.stage && !e.test && (e.kind === "function" || e.kind === "method")); g.append(s("text", {x: 9, y: 17, "font-weight": 600}, r.label), s("text", {x: 9, y: 31, class: "dim"}, `${plural(r.els.length, "module")} · ${fmt(r.els.reduce((n, e) => n + (e.facts.lines || 0), 0))} lines`));
      let bx = 9; const whole = r.w - 18; for (const v of D.verdicts) { const n = inside.filter(e => e.verdict === v).length; if (n) { const bw = Math.max(2, whole * n / inside.length); g.append(hover(s("rect", {x: bx, y: 38, width: Math.max(1, bw - 2), height: 5, fill: color(v)}), `${r.label}: ${n} of ${inside.length} functions ${v}`)); bx += bw; } } }
    else { const v = e ? e.verdict : r.els.map(e => e.verdict).sort((a, b) => D.verdicts.indexOf(a) - D.verdicts.indexOf(b))[0]; g.append(s("g", {transform: "translate(5,3) scale(.75)"}, s("path", {d: SHAPES[r.els[0].kind], fill: color(v), "fill-rule": "evenodd"})), s("text", {x: 22, y: 13}, cut(r.label, Math.floor((r.w - (e ? 28 : 56)) / 6)))); if (!e) g.append(s("text", {x: r.w - 6, y: 13, "text-anchor": "end", class: "dim"}, fmt(r.els.length))); }
    nodes.push(clickable(hover(g, () => e ? about(e) : `${r.label}: ${r.els.length}`), () => { chosen = chosen === r.key ? null : r.key; if (e && chosen) go("overview", e.id); else if (picked) go("overview"); else render(); })); }
  const panel = picked ? detail(picked) : sel ? members(sel) : h("div", {}, h("h2", {}, "How the system runs"), h("p", {}, "Left to right: what starts it, what runs, the stage each part belongs to, and the data and outside systems that stage touches. A thicker line means more calls. Select anything to see only its own lines and what is in it."),
    h("p", {}, "The bar in each stage is its functions by verdict:"), D.verdicts.map(v => h("p", {}, badge(v), h("span", {class: "dim"}, " ", prose(RULES[v])))));
  return h("div", {class: "split flow"}, h("div", {class: "card scroll"}, s("svg", {width: x - GAP + 2, height, role: "img", "aria-label": "Processes, entry points, stages and data"}, drawn, nodes)), h("section", {class: "side"}, panel));
}
const RULES = {"live": "a launchd process or a Studio route reaches it with today's toggles", "gated-off": "it reads a switch that is off or a key that is not set, or only runs behind one", "manual": "only a command, script or hook that somebody starts reaches it", "test-only": "only tests reach it", "unreached": "nothing reaches it. " + LEAD};
function members(r) {
  const items = [...r.els].sort((a, b) => (b.facts.lines || 0) - (a.facts.lines || 0) || a.name.localeCompare(b.name));
  return h("div", {}, h("h2", {}, r.label), h("p", {class: "dim"}, r.stage ? `${plural(items.length, "module")} in this stage, largest first` : plural(items.length, "element")), some(items, 40, e => h("div", {style: "margin:8px 0"}, h("div", {}, shape(e.kind, e.verdict), " ", link(e), " ", h("span", {class: "dim"}, e.verdict + (e.facts.lines ? ` · ${fmt(e.facts.lines)} lines` : ""))), e.a ? h("div", {}, e.a.useful) : "")));
}

// ---- view 2: the module map ----
function squarify(items, x, y, w, ht, put) {
  let rest = items.filter(t => t.v > 0).sort((a, b) => b.v - a.v), total = rest.reduce((n, t) => n + t.v, 0);
  while (rest.length && w > 0 && ht > 0) { const short = Math.min(w, ht), scale = w * ht / total; let line = [], sum = 0, worst = Infinity;
    for (const t of rest) { const next = sum + t.v, side = next * scale / short, bad = Math.max(...[...line, t].map(u => { const l = u.v * scale / side; return Math.max(l / side, side / l); })); if (bad > worst) break; worst = bad; line.push(t); sum = next; }
    const side = sum * scale / short; let at = 0; for (const t of line) { const l = t.v * scale / side; if (w <= ht) put(t, x + at, y, l, side); else put(t, x, y + at, side, l); at += l; }
    if (w <= ht) { y += side; ht -= side; } else { x += side; w -= side; } rest = rest.slice(line.length); total -= sum; }
}
const applies = (c, name) => [...(c.facts.source_modules || []), ...(c.facts.forbidden_modules || [])].some(p => name === p || name.startsWith(p + "."));
function modulesView() {
  const mods = E.filter(e => e.kind === "module" && shown(e)), W = Math.max(640, $("view").clientWidth - 530), H = Math.max(620, innerHeight - 190), at = new Map(), g = [];
  const sum = l => l.reduce((n, e) => n + Math.max(e.facts.lines, 12), 0), group = (list, key) => [...list.reduce((m, e) => m.set(key(e), [...(m.get(key(e)) || []), e]), new Map())].map(([k, l]) => ({k, l, v: sum(l)}));
  squarify(group(mods, e => e.pkg), 0, 0, W, H, (p, x, y, w, ht) => { g.push(s("rect", {x: x + 1, y: y + 1, width: Math.max(0, w - 2), height: Math.max(0, ht - 2), fill: "none", stroke: "var(--axis)"}), s("text", {x: x + 6, y: y + 13, "font-weight": 600}, w > 60 ? cut(p.k, Math.floor(w / 6.8)) : ""));
    squarify(group(p.l, e => e.stage || "no stage"), x + 3, y + 18, w - 6, ht - 21, (t, sx, sy, sw, sh) => { const head = sw > 50 && sh > 34 ? 14 : 0; if (head) g.push(s("text", {x: sx + 4, y: sy + 11, class: "dim"}, cut(t.k, Math.floor(sw / 6.2))));
      squarify(t.l.map(e => ({e, v: Math.max(e.facts.lines, 12)})), sx, sy + head, sw, sh - head, (m, mx, my, mw, mh) => { at.set(m.e.i, [mx + mw / 2, my + mh / 2]);
        const label = m.e.name.split(".").pop(), cell = s("g", {class: "hit"}, s("rect", {x: mx + 1, y: my + 1, width: Math.max(1, mw - 2), height: Math.max(1, mh - 2), rx: 2, fill: `color-mix(in srgb, ${color(m.e.verdict)} 24%, var(--card))`, stroke: m.e === picked ? "var(--accent)" : "none", "stroke-width": 2}), s("rect", {x: mx + 1, y: my + 1, width: Math.min(3, mw), height: Math.max(1, mh - 2), fill: color(m.e.verdict)}));
        if (mw > 34 && mh > 14) cell.append(s("text", {x: mx + 7, y: my + 13}, cut(label, Math.floor((mw - 9) / 6.1)))); g.push(clickable(hover(cell, () => `${m.e.name}\n${m.e.verdict} · ${m.e.stage || "no stage"} · ${fmt(m.e.facts.lines)} lines`), () => go("modules", m.e.id))); }); }); });
  let notes = null;
  if (picked && at.has(picked.i)) { const mine = [], from = at.get(picked.i), seen = new Set();
    for (const [edges, side] of [[out[picked.i], "b"], [inn[picked.i], "a"]]) for (const x of edges) if (x.kind === "imports" && at.has(x[side]) && !seen.has(side + x[side])) { seen.add(side + x[side]); const to = at.get(x[side]), rule = D.judged[x.a + ">" + x.b];
      mine.push(s("path", {d: `M${from[0]} ${from[1]}Q${(from[0] + to[0]) / 2} ${(from[1] + to[1]) / 2 - 30} ${to[0]} ${to[1]}`, fill: "none", stroke: rule && rule[1] !== "allowed" ? "var(--unreached)" : side === "b" ? "var(--accent)" : "var(--ink2)", "stroke-width": rule ? 2.4 : 1.2, opacity: .75, "pointer-events": "none"}), s("circle", {cx: to[0], cy: to[1], r: 3, fill: side === "b" ? "var(--accent)" : "var(--ink2)", "pointer-events": "none"})); }
    g.push(mine); const rules = E.filter(c => c.kind === "import contract" && applies(c, picked.name)), bound = [...out[picked.i], ...inn[picked.i]].filter(x => x.kind === "imports" && D.judged[x.a + ">" + x.b]);
    notes = h("div", {}, h("h3", {}, "Import contracts that apply to it"), rules.length ? rules.map(c => h("div", {}, chip(c), bound.length ? some(bound, 12, x => h("div", {}, `${E[x.a].name} → ${E[x.b].name}: `, h("strong", {}, D.judged[x.a + ">" + x.b][1]))) : h("p", {class: "dim"}, "None of its imports falls under the rule."))) : h("p", {class: "dim"}, "None.")); }
  const panel = picked ? h("div", {}, notes, detail(picked)) : h("div", {}, h("h2", {}, `${plural(mods.length, "module")}`), h("p", {}, "Each block is a module, sized by its lines, grouped by package and then by stage. Its colour is its verdict. Select one to draw its imports: blue goes to what it imports, grey comes from what imports it, and a thick line falls under an import contract (red: an exception the contract lists)."), D.verdicts.map(v => h("p", {}, badge(v), h("span", {class: "dim"}, " " + plural(mods.filter(e => e.verdict === v).length, "module")))));
  return h("div", {class: "split"}, h("div", {class: "card scroll", style: "padding:6px"}, s("svg", {width: W, height: H, role: "img", "aria-label": "Modules by size, package and stage"}, g)), h("section", {class: "side"}, panel));
}

// ---- view 3: the explorer ----
let query = "", treeDom = null, treeTop = 0; const open = new Set();
const CODE = new Set(["module", "class", "pydantic model", "enum", "exception", "function", "method", "constant", "test", "except site", "error token", "error set", "log event", "http call", "subprocess"]);
function leaf(e) { return h("button", {"data-e": e.id, class: picked === e ? "on" : "", onclick: () => go("explorer", e.id)}, shape(e.kind, e.verdict), h("span", {class: "t", title: e.id}, e.name)); }
function branch(key, label, count, kids, mark) {
  const kid = h("div", {class: "in"}), button = h("button", {"aria-expanded": String(open.has(key)), onclick: () => { open.has(key) ? open.delete(key) : open.add(key); fill(); }});
  const fill = () => { const on = open.has(key); button.setAttribute("aria-expanded", String(on)); button.replaceChildren(h("span", {class: "dim"}, on ? "▾" : "▸"), mark || "", h("span", {class: "t"}, label), h("span", {class: "n"}, fmt(count))); kid.replaceChildren(...(on ? [kids()].flat() : [])); };
  fill(); return h("div", {}, button, kid);
}
function results() {
  const q = query.trim().toLowerCase(), all = E.filter(shown);
  if (q) { const rank = e => { const n = e.name.toLowerCase(), last = n.split(".").pop(); return (last === q || n === q ? 0 : last.startsWith(q) ? 1 : n.includes(q) ? 2 : e.key.includes(q) ? 3 : 4) + (e.test ? .5 : 0); };
    const found = all.filter(e => e.key.includes(q) || e.doc.toLowerCase().includes(q)).map(e => [rank(e), e]).sort((a, b) => a[0] - b[0] || a[1].name.length - b[1].name.length).map(r => r[1]);
    return [h("p", {class: "dim"}, `${plural(found.length, "match", "matches")}${F.tests ? ", tests hidden" : ""}`), some(found, 120, leaf)]; }
  const by = (items, key) => [...items.reduce((m, e) => { const k = key(e); if (!m.has(k)) m.set(k, []); m.get(k).push(e); return m; }, new Map())].sort((a, b) => a[0].localeCompare(b[0]));
  const flat = items => some([...items].sort((a, b) => a.kind === "tick stage" ? a.facts.order - b.facts.order : a.name.localeCompare(b.name)), 200, leaf);
  return D.kinds.map(k => { const items = all.filter(e => e.kind === k); return items.length ? branch(k, k, items.length, () => !CODE.has(k) ? flat(items) : by(items, e => e.pkg || "not in a module").map(([p, mine]) => branch(k + "/" + p, p, mine.length, () => k === "module" ? flat(mine) : by(mine, e => e.module >= 0 ? E[e.module].name : "seen only in the log").map(([m, own]) => branch(k + "/" + p + "/" + m, m.split(".").pop(), own.length, () => flat(own)))) ), shape(k)) : null; });
}
function explorer() {
  if (!treeDom) { const box = h("div", {class: "tree"}, results()); let wait = 0;
    treeDom = h("div", {class: "side"}, h("input", {id: "q", type: "search", placeholder: "Search name, id or docstring", "aria-label": "Search every element", value: query, oninput: ev => { query = ev.target.value; clearTimeout(wait); wait = setTimeout(() => box.replaceChildren(...results().filter(Boolean)), 120); }}), box);
    treeDom.addEventListener("scroll", () => { treeTop = treeDom.scrollTop; }); }
  for (const b of treeDom.querySelectorAll("[data-e]")) b.classList.toggle("on", !!picked && b.dataset.e === picked.id);
  return h("div", {class: "split wide"}, treeDom, h("section", {class: "card"}, picked ? detail(picked, true) : h("div", {}, h("h2", {}, "Every element"), h("p", {}, "Search on the left, or open a kind. Selecting an element draws what calls it on the left, what it calls on the right, and the toggles, data and log events it touches above and below."))));
}

// ---- view 4: the post state machine ----
const PLACE = {new: [0, 0], awaiting_approval: [1, 0], queued: [2, 0], submitting: [3, 0], submitted: [4, 0], published: [5, 0], analyzed: [6, 0], any: [0, 1], rejected: [1, 1], retired: [2, 1], failed: [3, 1], needs_reconcile: [4, 1], error: [5, 1]};
function states() {
  const all = E.filter(e => e.kind === "post state"), W = 118, X = 208, Y = 290, at = new Map(), nodes = [], wires = [], labels = []; let spare = 0;
  for (const e of all) { const [c, r] = PLACE[e.name] || [spare++, 2]; at.set(e.name, [c * X + 6, r * Y + 110]); }
  const pairs = new Map(); for (const t of D.transitions) for (const a of t.from) for (const b of t.to) { const k = a + ">" + b; if (!pairs.has(k)) pairs.set(k, {a, b, sites: []}); pairs.get(k).sites.push(t); }
  const short = t => E[t.f].name.split(".").pop(), sel = picked && picked.kind === "post state" ? picked.name : null;
  const folded = t => { const out = [""]; for (const w of t.match(/_*[^_]+/g) || [t]) { if (out[out.length - 1] && (out[out.length - 1] + w).length > 14) out.push(""); out[out.length - 1] += w; } return out; };
  for (const p of pairs.values()) { const a = at.get(p.a), b = at.get(p.b); if (!a || !b) continue; const named = p.a !== "any", hot = sel ? p.a === sel || p.b === sel : named; if (sel && !hot) continue;
    let x1 = a[0] + W / 2, y1 = a[1] + 20, x2 = b[0] + W / 2, y2 = b[1] + 20, d; const names = [...new Set(p.sites.map(short))], more = names.length > 1 ? ` +${names.length - 1}` : "", beside = y1 === y2 && x2 - x1 === X;
    if (p.a === p.b) d = `M${x1 - 18} ${y1 - 20}c-10 -34 46 -34 36 0`; else if (beside) { d = `M${x1 + W / 2} ${y1}L${x2 - W / 2 - 5} ${y2}`; folded(names[0] + more).forEach((t, n) => nodes.push(s("text", {x: (x1 + x2) / 2 - 3, y: y1 + (n ? n * 13 : -5), "text-anchor": "middle"}, t))); }
    else if (y1 === y2) { const up = x2 > x1 ? -1 : 1, bend = 30 + Math.abs(x2 - x1) / 9; y1 += up * 20; y2 += up * 20; d = `M${x1} ${y1}Q${(x1 + x2) / 2} ${y1 + up * bend * 1.7} ${x2} ${y2 + up * 4}`; }
    else { const down = y2 > y1; y1 += down ? 20 : -20; y2 += down ? -24 : 24; x1 += (x2 - x1) * .12; d = `M${x1} ${y1}C${x1} ${y1 + (down ? 90 : -90)} ${x2} ${y2 - (down ? 90 : -90)} ${x2} ${y2}`; }
    const path = hover(s("path", {d, fill: "none", stroke: sel ? "var(--accent)" : "var(--axis)", "stroke-width": Math.min(4, 1 + p.sites.length * .4), opacity: hot ? 1 : .5, "marker-end": "url(#tipm)"}), `${p.a} → ${p.b}\n${p.sites.map(t => `${E[t.f].name}, line ${t.line}`).join("\n")}`); wires.push(path);
    if (!beside) labels.push({path, dim: !hot, text: cut(names[0], 24) + more}); }
  labels.sort((p, q) => p.dim - q.dim);
  for (const e of all) { const [x, y] = at.get(e.name); nodes.push(clickable(hover(s("g", {class: "hit", transform: `translate(${x},${y})`}, s("rect", {width: W, height: 40, rx: 20, fill: e === picked ? "var(--wash)" : "var(--card)", stroke: e === picked ? "var(--accent)" : "var(--axis)", "stroke-width": e.facts.pseudo ? 1 : 1.6, "stroke-dasharray": e.facts.pseudo ? "4 3" : null}), s("text", {x: W / 2, y: 17, "text-anchor": "middle", "font-weight": 600}, e.name), s("text", {x: W / 2, y: 31, "text-anchor": "middle", class: "dim"}, e.facts.pseudo ? (e.name === "any" ? "state not named" : "created here") : e.facts.posts !== undefined ? plural(e.facts.posts, "post") : "")), () => about(e)), () => go("states", picked === e ? "" : e.id))); }
  const svg = s("svg", {width: 6 * X + W + 12, height: 2 * Y + 60 + (spare ? Y : 0), role: "img", "aria-label": "Post states and what moves a post between them"}, s("defs", {}, s("marker", {id: "tipm", viewBox: "0 0 8 8", refX: 6, refY: 4, markerWidth: 7, markerHeight: 7, markerUnits: "userSpaceOnUse", orient: "auto"}, s("path", {d: "M0 0l8 4-8 4z", fill: "var(--ink2)"}))), wires, nodes);
  requestAnimationFrame(() => { const used = [...at.values()].map(([x, y]) => [x, y, W, 40]), clear = r => r[0] > 0 && r[1] > 0 && !used.some(u => r[0] < u[0] + u[2] && u[0] < r[0] + r[2] && r[1] < u[1] + u[3] && u[1] < r[1] + r[3]);
    for (const l of labels) { if (!l.path.isConnected) return; const size = l.path.getTotalLength(), w = l.text.length * 5.9 + 6; let spot = null, first = null;
      for (let k = 0; k <= 16 && !spot; k++) { const p = l.path.getPointAtLength(size * (.5 + (k % 2 ? 1 : -1) * Math.ceil(k / 2) * .05)), r = [p.x - w / 2, p.y - 8, w, 14]; first = first || r; if (clear(r)) spot = r; }
      spot = spot || first; used.push(spot); svg.append(s("rect", {x: spot[0], y: spot[1], width: w, height: 14, rx: 3, fill: "var(--card)", opacity: .92, "pointer-events": "none"}), s("text", {x: spot[0] + 3, y: spot[1] + 11, class: l.dim ? "dim" : "", "pointer-events": "none"}, l.text)); } });
  const table = D.transitions.map((t, i) => ({...t, i, e: E[t.f]})).filter(t => !sel || t.from.includes(sel) || t.to.includes(sel));
  return h("div", {}, h("div", {class: "card scroll"}, h("p", {class: "dim"}, sel ? `Only the changes into and out of ${sel}. Select it again to see all.` : "Each arrow is one or more places in the code that move a post, labelled with the function. Grey labels start from “any”: that function's guards name no state. Select a state to see only its own."), svg),
    h("div", {class: "card"}, h("h3", {}, `${plural(table.length, "change")} of state, one row per place in the code`), grid("states", [{head: "From", v: t => t.from.join(" | ")}, {head: "To", v: t => t.to.join(" | ")}, {head: "Function", v: t => t.e.name, show: t => chip(t.e)}, {head: "Through", v: t => t.via}, {head: "Where", v: t => t.e.file, show: t => h("code", {}, `${t.e.file}:${t.line}`)}, {head: "Verdict", v: t => D.verdicts.indexOf(t.e.verdict), show: t => badge(t.e.verdict)}], table)), picked ? h("div", {class: "card"}, detail(picked)) : "");
}

// ---- view 5, 6, 7: the tables ----
const useful = {head: "Is it useful", cls: "wide", v: e => e.a ? e.a.useful : "", show: e => e.a ? prose(e.a.useful) : h("span", {class: "dim"}, "with its module")};
const soft = t => t.split(/(?<=[_./])/).flatMap((part, i) => i ? [h("wbr"), part] : [part]);
const named = (head = "Name") => ({head, first: true, cls: "name", v: e => e.name, show: e => [shape(e.kind, e.verdict), " ", link(e, soft(e.name))]}), verdict = {head: "Verdict", cls: "tight", v: e => D.verdicts.indexOf(e.verdict), show: e => badge(e.verdict)}, stage = {head: "Stage", cls: "tight", v: e => e.stage};
const beside = main => picked ? h("div", {class: "split"}, main, h("section", {class: "side"}, h("p", {}, h("button", {onclick: () => go(view)}, "Close")), detail(picked))) : main;
function toggles() {
  const all = E.filter(e => e.kind === "toggle" && shown(e)), readers = e => new Set(inn[e.i].filter(x => x.kind === "reads" && !E[x.a].test).map(x => x.a));
  return beside(h("div", {}, h("div", {class: "card"}, h("h3", {}, plural(all.length, "toggle")), h("p", {class: "dim"}, "A value that could be a secret shows only as set or unset."), grid("toggles", [named("Toggle"),
    {head: "Today", cls: "some", v: e => e.facts.effective || e.facts.live || "", show: e => [h("strong", {}, e.facts.effective || e.facts.live || "not read"), e.facts.effective && e.facts.live === "unset" ? h("span", {class: "dim tight"}, " by default") : ""]}, {head: "Default", cls: "some", v: e => e.facts.default || "", show: e => h("code", {}, e.facts.default || "none")}, {head: "Type", cls: "some", v: e => e.facts.type || "", show: e => h("code", {}, e.facts.type)},
    {head: "Settings and code agree", v: e => e.facts.declared ? e.facts.read ? "yes" : "declared, never read" : "read, not declared"}, {head: "Read by", cls: "num", v: e => readers(e).size}, {head: "Set in tests", cls: "num", v: e => inn[e.i].filter(x => x.kind === "sets").length}, verdict, stage, useful], all)),
    D.envOnly.length ? h("div", {class: "card"}, h("h3", {}, `${plural(D.envOnly.length, "name")} in the live environment that nothing in this code reads`), h("p", {class: "dim"}, "Set, and without effect here. Another tool may use them."), D.envOnly.map(n => h("span", {class: "chip"}, h("code", {}, n)))) : ""));
}
function contracts() {
  const of = (...kinds) => E.filter(e => kinds.includes(e.kind) && shown(e)), handler = {head: "Handler", v: e => e.facts.handler || "", show: e => byId.get(e.facts.handler) ? link(byId.get(e.facts.handler)) : ""}, card = (title, name, cols, list) => h("div", {class: "card"}, h("h3", {}, `${title} (${fmt(list.length)})`), grid(name, cols, list));
  const judged = Object.entries(D.judged).map(([k, [c, how]]) => { const [a, b] = k.split(">").map(Number); return {a: E[a], b: E[b], c: E[c], how}; });
  return beside(h("div", {}, card("CLI commands", "cli", [named("Command"), {head: "What it does", cls: "wide", v: e => cut(e.doc, 300)}, handler, {head: "Options", cls: "opts", v: e => (e.facts.options || []).length, show: e => (e.facts.options || []).map(o => h("div", {}, h("code", {title: o.help}, o.name)))}, verdict, stage, useful], of("cli command")),
    card("Studio routes", "routes", [{head: "Method", cls: "tight", v: e => e.facts.method}, named("Path"), handler, {head: "Template", v: e => (e.facts.templates || []).join(), show: e => (e.facts.templates || []).map(t => byId.get(t)).filter(Boolean).map(t => h("div", {}, link(t)))}, verdict, stage, useful], of("route")),
    card("External calls", "external", [named("Call"), {head: "System", v: e => e.facts.system || ""}, {head: "URL or command", v: e => e.facts.url || e.facts.command || "", show: e => h("code", {}, cut(e.facts.url || e.facts.command || "", 220))}, {head: "Made in", v: e => e.id, show: e => { const x = inn[e.i].find(x => x.kind === "external"); return x ? link(E[x.a]) : ""; }}, {head: "Vendor briefs", v: e => (e.facts.briefs || []).length, show: e => (e.facts.briefs || []).length ? lines(e.facts.briefs.map(b => b.split("/").pop())) : h("span", {class: "dim"}, "none tracked")}, verdict, stage, useful], of("http call", "subprocess")),
    card("Import-linter contracts", "rules", [named("Contract"), {head: "Rule", v: e => `${(e.facts.source_modules || []).join(", ")} may not import ${(e.facts.forbidden_modules || []).join(", ")}`}, {head: "Allowed", v: e => (e.facts.allowed_imports || []).length, show: e => lines(e.facts.allowed_imports)}, {head: "Exceptions today", v: e => (e.facts.ignored_imports || []).length, show: e => lines(e.facts.ignored_imports)}, useful], of("import contract")),
    h("div", {class: "card"}, h("h3", {}, `Imports those contracts judge (${judged.length})`), grid("judged", [{head: "Importer", v: r => r.a.name, show: r => link(r.a)}, {head: "Imports", v: r => r.b.name, show: r => link(r.b)}, {head: "Judged", v: r => r.how, show: r => h("strong", {}, r.how)}, {head: "By", v: r => r.c.name}], judged))));
}
function leads() {
  const all = E.filter(e => shown(e) && e.lead);
  return beside(h("div", {class: "card"}, h("h3", {}, plural(all.length, "lead")), h("p", {class: "dim"}, prose(`Nothing starts it, only a test does, a switch closes it, or what is written about it is missing or older than its code. ${LEAD}`)),
    grid("leads", [named("Element"), {head: "Why", cls: "wide", v: e => e.lead}, verdict, {head: "Kind", cls: "tight", v: e => e.kind}, stage, {head: "Package", cls: "tight", v: e => e.pkg}, {head: "Lines", cls: "num", v: e => e.facts.lines || (e.end ? e.end - e.line + 1 : 0), show: e => fmt(e.facts.lines || (e.end ? e.end - e.line + 1 : 0))}, {head: "Last in the log", cls: "tight", v: e => lastSeen(e), show: e => day(lastSeen(e))}], all, 150)));
}

// ---- the frame ----
const VIEWS = {overview, modules: modulesView, explorer, states, toggles, contracts, leads};
function filters() {
  const side = $("filters"), top = side.scrollTop, seen = E.filter(e => !(F.tests && e.test)), count = (key, v) => seen.filter(e => e[key] === v).length;
  const section = (title, key, values, mark) => h("section", {}, h("div", {class: "head"}, h("h3", {}, title), h("span", {}, h("button", {onclick: () => { F[key].clear(); changed(); }}, "all"), " ", h("button", {onclick: () => { for (const v of values) F[key].add(v); changed(); }}, "none"))),
    values.map(v => h("label", {}, h("input", {type: "checkbox", checked: !F[key].has(v), onchange: ev => { ev.target.checked ? F[key].delete(v) : F[key].add(v); changed(); }}), mark ? mark(v) : "", h("span", {}, v || "none"), h("span", {class: "dim num"}, fmt(count(key, v))))));
  side.replaceChildren(h("p", {class: "dim"}, "Filters and legend"), h("label", {}, h("input", {type: "checkbox", checked: F.tests, onchange: ev => { F.tests = ev.target.checked; changed(); }}), h("strong", {}, "Hide tests"), h("span", {class: "dim num"}, fmt(E.filter(e => e.test).length))),
    section("Verdict", "verdict", [...D.verdicts, ""], v => v ? glyph(MARKS[v], color(v), 12) : ""), section("Kind", "kind", D.kinds, k => shape(k)), section("Stage", "stage", [...D.stages, ""]), section("Package", "pkg", D.packages));
  side.scrollTop = top;
}
function changed() { treeDom = null; filters(); render(); }
function render() {
  const [v, ...rest] = location.hash.slice(1).split("/"), next = TABS[v] ? v : "overview", same = next === view, main = $("view"), top = same ? main.scrollTop : 0;
  view = next; picked = byId.get(decodeURIComponent(rest.join("/"))) || null; tip.style.display = "none";
  $("tabs").replaceChildren(...Object.entries(TABS).map(([k, t]) => h("button", {role: "tab", "aria-selected": String(k === view), onclick: () => go(k, k === "explorer" && picked ? picked.id : "")}, t)));
  main.replaceChildren(VIEWS[view]()); main.scrollTop = view === "explorer" ? 0 : top; if (treeDom && view === "explorer") treeDom.scrollTop = treeTop;
}
const total = (list, key) => { const m = new Map(); for (const x of list) m.set(x[key], (m.get(x[key]) || 0) + 1); return m; };
const edgeTotal = total([...D.edges, ...D.loose.map(r => [0, 0, r[2]])].map(r => ({k: D.edgeKinds[r[2]]})), "k"), kindTotal = total(E, "kind");
const tally = (title, names, m) => h("div", {}, h("strong", {}, title), h("table", {}, h("tbody", {}, names.filter(k => m.get(k)).map(k => h("tr", {}, h("td", {}, k), h("td", {class: "num"}, fmt(m.get(k))))))));
$("top").append(h("h1", {}, "FanOps system map"), h("details", {id: "counts"}, h("summary", {}, `${fmt(E.length)} elements, ${fmt(D.edges.length + D.loose.length)} edges`), h("div", {}, tally("Elements", D.kinds, kindTotal), tally("Edges", D.edgeKinds, edgeTotal))),
  h("span", {class: "dim"}, `${plural(D.meta.replaced, "replacement", "replacements")} in the tests, ${plural(D.meta.history, "event")} in run.log that no code writes any more`),
  h("span", {class: "dim"}, "commit ", h("code", {}, D.meta.commit), D.meta.committed ? ` of ${day(D.meta.committed)} UTC` : ""), h("span", {class: "dim"}, `live inputs read ${day(D.meta.read_at)} UTC: `, Object.entries(D.meta.inputs).map(([k, v]) => `${k.replace("_", " ")} ${v || "not given"}`).join(", ")));
document.addEventListener("click", ev => { const c = $("counts"); if (c.open && !c.contains(ev.target)) c.open = false; });
addEventListener("hashchange", render);
filters(); render();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main())
