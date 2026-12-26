"""scripts/system_map.py on a small package holding one of each shape a search by name misses, and on the real source."""

import ast
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from fanops.cli_run import STEPS
from scripts import system_map

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "system_map_pkg"
RUN = "function:system_map_pkg.pipeline.run"
OUTSIDE = "function:system_map_pkg.seam.outside"
TEST_FILE = """import importlib
import subprocess
import time

import pytest
from shape_fakes import fake

from system_map_pkg import helpers
from system_map_pkg.helpers import only_tested

pytestmark = pytest.mark.shapes


class StandIn:
    def json(self):
        return {}


def _answer(ok):
    if ok:

        class R:
            code = 200

        return R()

    class R:
        code = 500

    return R()


def test_it():
    only_tested()
    fake()
    StandIn()
    assert _answer(True).code < _answer(False).code


def test_with_stand_ins(monkeypatch, mocker, tmp_path):
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr("system_map_pkg.pipeline.subprocess.run", fake)
    monkeypatch.setenv("FANOPS_X", "1")
    monkeypatch.chdir(tmp_path)
    mocker.patch("system_map_pkg.helpers.greeting")
    mocker.patch.dict("os.environ", {})
    helpers.shout = fake
    time.sleep = fake
    StandIn.code = 200  # its own class
    client.patch("/go/1")


@pytest.mark.vcr
def test_recorded():
    pass


def testcollected_too():
    import system_map_pkg.helpers as again

    again = importlib.reload(again)
    again.greeting()
"""

CONFTEST = """import pytest


@pytest.fixture
def vcr_config():
    return {}
"""


def _git(cwd, *args) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    """The fixture package as a repository of its own, with one test."""
    root = tmp_path_factory.mktemp("repo")
    shutil.copytree(FIXTURE, root / "src" / "system_map_pkg", ignore=shutil.ignore_patterns("__pycache__"))
    (root / "tests").mkdir()
    (root / "tests" / "test_shapes.py").write_text(TEST_FILE)
    (root / "tests" / "shape_fakes.py").write_text("def fake():\n    pass\n")
    (root / "tests" / "conftest.py").write_text(CONFTEST)
    (root / "tests" / "fixtures").mkdir()
    (root / "tests" / "fixtures" / "sample.py").write_text("def read_as_text():\n    pass\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    return root


@pytest.fixture(scope="module")
def shapes(repo):
    return system_map.build(repo)


@pytest.mark.parametrize(
    ("src", "kind", "dst"),
    [
        pytest.param(RUN, "calls", "function:system_map_pkg.helpers.f", id="aliased import"),
        pytest.param(RUN, "calls", "function:system_map_pkg.helpers.lazy_target", id="import inside the function"),
        pytest.param(RUN, "uses", "constant:system_map_pkg.pipeline.HANDLERS", id="dispatch table read"),
        pytest.param(
            "constant:system_map_pkg.pipeline.HANDLERS",
            "calls",
            "function:system_map_pkg.helpers.handle_a",
            id="lambda in a dispatch table",
        ),
        pytest.param(RUN, "calls", "function:system_map_pkg.helpers.on_event", id="name put together at run time"),
        pytest.param("route:POST /go/<pid>", "calls", "function:system_map_pkg.web.do_go", id="route to handler"),
        pytest.param("function:system_map_pkg.web.do_go", "renders", "template:page.html", id="route's template"),
        pytest.param("template:page.html", "requests", "route:POST /go/<pid>", id="hx-post through url_for"),
        pytest.param("template:page.html", "requests", "route:GET /", id="endpoint given to a macro"),
        pytest.param(
            "function:system_map_pkg.web.picture_url", "links", "route:GET /picture/<pid>", id="address in an f-string"
        ),
        pytest.param("template:page.html", "calls", "function:system_map_pkg.helpers.shout", id="Jinja filter"),
        pytest.param("cli:go", "calls", "function:system_map_pkg.cli.cmd_go", id="add_parser to handler"),
        pytest.param("cli:go", "calls", "function:system_map_pkg.cli._positive", id="type= callback"),
        pytest.param("cli:greet", "calls", "function:system_map_pkg.cli.cmd_greet", id="command of another function"),
        pytest.param(
            "function:system_map_pkg.cli.main", "calls", "function:system_map_pkg.cli.add", id="group in a loop"
        ),
        pytest.param(
            "function:system_map_pkg.cli.main", "calls", "function:system_map_pkg.web.add", id="second in a loop"
        ),
        pytest.param(RUN, "types", "class:system_map_pkg.pipeline.Why", id="type of the keyword arguments"),
        pytest.param(
            "class:system_map_pkg.seam.Settings",
            "uses",
            "function:system_map_pkg.seam._names",
            id="validator in a type",
        ),
        pytest.param(OUTSIDE, "uses", "method:system_map_pkg.seam.Transport.request", id="object a library is given"),
        pytest.param(
            "constant:system_map_pkg.seam.KEPT", "reads", "toggle:FANOPS_KEPT", id="setting named in a constant"
        ),
        pytest.param(
            "test:tests.test_shapes.test_it", "calls", "function:tests.shape_fakes.fake", id="helper beside a test"
        ),
        pytest.param(
            "test:tests.test_shapes.test_recorded",
            "uses",
            "function:tests.conftest.vcr_config",
            id="a plugin's fixture",
        ),
        pytest.param(RUN, "mutates", "table:posts", id="map changed inside a transaction"),
        pytest.param(RUN, "logs", "log:stage/outcome", id="log event"),
        pytest.param(RUN, "logs", "log:run/paused", id="log event through a helper"),
        pytest.param(RUN, "reads", "toggle:FANOPS_X", id="env read"),
        pytest.param(OUTSIDE, "reads", "toggle:FANOPS_ASKED", id="env read through cfg.env"),
        pytest.param(OUTSIDE, "reads", "toggle:FANOPS_NAME", id="env read through cfg.settings"),
        pytest.param(
            OUTSIDE, "reads", "store:00_control/state.json", id="file under a folder the class only annotates"
        ),
        pytest.param(OUTSIDE, "reads", "store:00_control/state.{}.json", id="files a glob finds"),
        pytest.param(OUTSIDE, "external", "subprocess:system_map_pkg.seam.outside", id="program through cfg.host"),
        pytest.param(OUTSIDE, "external", "http:system_map_pkg.seam.outside", id="request through cfg.host"),
        pytest.param("state:awaiting_approval", "transitions", "state:queued", id="guarded state change"),
        pytest.param(
            "function:system_map_pkg.pipeline.approve",
            "calls",
            "method:system_map_pkg.ledger.Ledger.size",
            id="property through getattr",
        ),
        pytest.param(
            "template:page.html", "matches", "method:system_map_pkg.ledger.Post.label", id="property in a template"
        ),
        pytest.param(
            "test:tests.test_shapes.test_it", "calls", "function:system_map_pkg.helpers.only_tested", id="test"
        ),
        pytest.param(
            "test:tests.test_shapes.testcollected_too",
            "calls",
            "function:system_map_pkg.helpers.greeting",
            id="reloaded module",
        ),
    ],
)
def test_each_shape_gives_its_elements_and_its_edge(shapes, src, kind, dst):
    assert src in shapes.elements
    assert dst in shapes.elements
    assert [e for e in shapes.edges if (e.src, e.kind, e.dst) == (src, kind, dst)]


def test_a_call_that_does_not_resolve_is_kept(shapes):
    assert [e for e in shapes.edges if (e.src, e.kind, e.dst) == (RUN, "unresolved", "cfg.no_such_method")]


def test_a_patch_of_an_outside_name_is_recorded(shapes):
    """Each of them counts, whatever it stands in for, and the page says how many there are."""
    said = [e.dst for e in shapes.edges if e.kind == "patches"]
    assert sorted(said) == [
        "FANOPS_X",
        "function:system_map_pkg.helpers.greeting",
        "function:system_map_pkg.helpers.shout",
        "os.environ",
        "subprocess.run",
        "system_map_pkg.pipeline.subprocess.run",
        "time.sleep",
        "tmp_path",
    ]
    assert system_map.payload(shapes, _assessments(shapes))["meta"]["replaced"] == 8


def test_a_transaction_names_its_function_and_the_maps_it_changes(shapes):
    (site,) = [t for t in shapes.transactions if t["function"] == RUN]
    assert (site["call"], site["mutates"]) == ("Ledger.transaction", ["posts"])


def test_an_env_name_that_settings_does_not_declare_is_marked(shapes):
    assert shapes.elements["toggle:FANOPS_X"].facts["declared"] is False
    assert shapes.elements["toggle:FANOPS_SWITCH"].facts["declared"] is True


def test_the_door_to_programs_is_not_a_call_to_one(shapes):
    assert [i for i, e in shapes.elements.items() if e.kind == "subprocess"] == [
        "subprocess:system_map_pkg.seam.outside"
    ]
    assert shapes.elements["subprocess:system_map_pkg.seam.outside"].name == "ffmpeg"


@pytest.mark.parametrize(
    ("name", "verdict"),
    [
        ("web.do_go", "live"),
        ("helpers.gated", "manual"),
        ("helpers.behind_a_setting", "manual"),
        ("cli.cmd_go", "manual"),
        ("helpers.greeting", "manual"),
        ("helpers.only_tested", "test-only"),
        ("helpers.unreachable", "unreached"),
    ],
)
def test_each_verdict(shapes, name, verdict):
    assert shapes.elements[f"function:system_map_pkg.{name}"].verdict == verdict


@pytest.mark.parametrize("name", ["test:tests.test_shapes.testcollected_too", "constant:tests.test_shapes.pytestmark"])
def test_what_pytest_reads_by_name_is_not_dead(shapes, name):
    assert shapes.elements[name].verdict == "test-only"


def test_the_code_under_test_calls_the_methods_of_a_stand_in(shapes):
    assert shapes.elements["method:tests.test_shapes.StandIn.json"].verdict == "test-only"


@pytest.mark.parametrize("name", ["R", "R#2"])
def test_a_name_defined_twice_in_a_function_means_the_nearest_one(shapes, name):
    assert shapes.elements[f"class:tests.test_shapes._answer.{name}"].verdict == "test-only"


@pytest.mark.parametrize(
    ("setting", "gated", "otherwise"),
    [
        pytest.param("", "gated-off", "manual", id="off"),
        pytest.param("FANOPS_X=1\n", "manual", "manual", id="on, and it can be turned off again"),
    ],
)
def test_a_switch_closes_only_what_waits_for_it_to_be_on(repo, tmp_path, setting, gated, otherwise):
    env = tmp_path / ".env"
    env.write_text(setting)
    live = system_map.build(repo, system_map.Live(env=env))
    assert live.elements["function:system_map_pkg.helpers.gated"].verdict == gated
    assert live.elements["function:system_map_pkg.helpers.without_the_switch"].verdict == otherwise


def test_a_command_that_is_meant_to_be_manual_is_no_lead(shapes):
    table = _assessments(shapes)
    assert "cli:go" not in system_map.leads(shapes, table)
    table["cli:go"]["meant"] = "live"
    assert system_map.leads(shapes, table)["cli:go"] == "meant to run by itself, and only a person starts it"


def test_code_that_only_a_test_reaches_is_a_lead(shapes):
    found = system_map.leads(shapes, _assessments(shapes))
    assert found["function:system_map_pkg.helpers.only_tested"] == "only a test reaches it"
    assert found["function:system_map_pkg.helpers.unreachable"] == "nothing reaches it"
    assert "function:system_map_pkg.helpers.greeting" not in found
    assert "test:tests.test_shapes.test_it" not in found


def test_fixtures_are_data(shapes):
    assert not [i for i, e in shapes.elements.items() if "fixtures" in e.file]


def test_a_word_from_a_variable_is_judged_by_its_line(repo, tmp_path):
    """`log("hold", pid, reason)` writes every word of the stage; a word of a stage that no code writes is history."""
    log = tmp_path / "run.log"
    log.write_text('{"stage": "hold", "outcome": "too_late"}\n{"stage": "gone", "outcome": "old"}\n')
    m = system_map.build(repo, system_map.Live(run_log=log))
    word, line = m.elements["log:hold/too_late"], m.elements["log:hold/*"]
    assert (
        (word.verdict, word.file, word.line) == (line.verdict, line.file, line.line) == ("manual", line.file, line.line)
    )
    assert "log:gone/old" not in m.elements
    assert system_map.payload(m, {})["meta"]["history"] == 1


def _assessments(shapes) -> dict:
    text = {"stage": "publish", "meant": "manual", "works": "w", "used": "u", "result": "r", "useful": "Yes."}
    return {e.id: {"hash": e.hash, **text} for e in shapes.assessed()}


def _run(repo, tmp_path, table: dict, *extra: str) -> tuple[int, Path]:
    path, out = tmp_path / "assessments.json", tmp_path / "map.html"
    path.write_text(json.dumps(table))
    return system_map.main(["--root", str(repo), "--assessments", str(path), "--out", str(out), *extra]), out


def test_the_totals_it_prints_are_those_of_the_page(repo, shapes, tmp_path, capsys):
    _run(repo, tmp_path, _assessments(shapes))
    page = system_map.payload(shapes, _assessments(shapes))
    links = len(page["edges"]) + len(page["loose"])
    assert f" {len(page['elements']):,} elements, {links:,} edges" in capsys.readouterr().out


def test_no_env_value_that_could_be_a_secret_reaches_the_page(repo, shapes, tmp_path):
    env = tmp_path / ".env"
    env.write_text("FANOPS_X=1\nZERNIO_API_KEY=sk_leak_a\nCloud_Token=leak_b\nSENTRY_DSN=https://leak_c@sentry.io/1\n")
    _, out = _run(repo, tmp_path, _assessments(shapes), "--env", str(env))
    page = out.read_text()
    assert "ZERNIO_API_KEY" in page
    assert not [leak for leak in ("leak_a", "leak_b", "leak_c") if leak in page]


def test_the_map_of_the_real_source_drops_no_function():
    """`:(glob)`: git's plain `src/fanops/**/*.py` skips every module that sits directly in src/fanops."""
    files = _git(ROOT, "ls-files", ":(glob)src/fanops/**/*.py").splitlines()
    defs = sum(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for f in files
        for node in ast.walk(ast.parse((ROOT / f).read_text(encoding="utf-8")))
    )
    real = system_map.build(ROOT)
    assert defs == sum(
        e.kind in ("function", "method") and e.file.startswith("src/fanops/") for e in real.elements.values()
    )
    lost = {(e.src, e.dst) for e in real.edges if e.kind == "unresolved" and not real.elements[e.src].facts.get("test")}
    assert not lost, "every call outside the tests is followed"
    came, path = real.reach["launchd:com.fanops.run"], ["function:fanops.reconcile.reconcile_posts"]
    while path[-1] != "launchd:com.fanops.run":
        path.append(came[path[-1]])
    data = {"toggle", "log event", "log file", "control file", "data file", "ledger table"}
    assert not [m for m, by in came.items() if m.startswith("module:") and real.elements[by].kind in data], (
        "touching a file does not run the module that names it"
    )
    assert path[1] == "function:fanops.reconcile.reconcile_due"
    assert path[-2] == "cli:run"
    steps = {f"function:{step.run.__module__}.{step.run.__qualname__}" for step in STEPS}
    shown = {e.facts["calls"] for e in real.elements.values() if e.kind == "tick stage"}
    opened = {f"function:fanops.{name}" for name in system_map.TICK_SPINE}
    assert steps - opened <= shown, "a step of the pass is not in the map"
