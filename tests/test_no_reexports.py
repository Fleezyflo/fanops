"""One owner per symbol: no module in src/fanops re-exports a name it imports (docs/ENFORCEMENT.md).

A re-export gives a symbol a second import path, and a monkeypatch on that path misses the owner.
Four shapes are refused:
  - a `noqa: F401` anywhere in src/fanops — an import kept alive only to be re-exported;
  - a module-level alias of an imported name: `_x = imported_name`, or `x = fanops_module.attr`;
  - an `__all__` that lists a name the module imports instead of defining;
  - a function that `del`s its own parameter — a parameter kept for old call sites and ignored.
Import the symbol from the module that defines it, and patch it there; drop an ignored parameter from the
signature and from its callers."""
import ast
import re
import shutil
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src" / "fanops"
_NOQA_F401 = re.compile(r"#\s*noqa\b[^\n]*\bF401\b")


def _is_package_module(pkg_root: Path, dotted: str) -> bool:
    """True when `dotted` (fanops.x.y) names a module or package under pkg_root (the fanops dir)."""
    parts = dotted.split(".")
    if parts[0] != pkg_root.name:
        return False
    base = pkg_root.joinpath(*parts[1:])
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _absolute(path: Path, pkg_root: Path, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    package = list(path.relative_to(pkg_root.parent).with_suffix("").parts)[:-1]   # __init__ -> its own package
    package = package[: len(package) - (node.level - 1)]
    return ".".join(package + ([node.module] if node.module else []))


def violations(pkg_root: Path) -> list[str]:
    found = []
    for path in sorted(pkg_root.rglob("*.py")):
        text = path.read_text()
        rel = path.relative_to(pkg_root.parent)
        found += [f"{rel}:{i}: noqa F401 keeps an import alive only to re-export it"
                  for i, line in enumerate(text.splitlines(), 1) if _NOQA_F401.search(line)]
        tree = ast.parse(text)
        imported, modules, defined = set(), set(), set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    imported.add(bound)
                    if alias.asname and _is_package_module(pkg_root, alias.name):
                        modules.add(bound)
            elif isinstance(node, ast.ImportFrom):
                source = _absolute(path, pkg_root, node)
                for alias in node.names:
                    bound = alias.asname or alias.name
                    imported.add(bound)
                    if _is_package_module(pkg_root, f"{source}.{alias.name}"):
                        modules.add(bound)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.add(node.name)
        for node in tree.body:
            if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)):
                continue
            target, value = node.targets[0].id, node.value
            if target == "__all__":
                listed = [e.value for e in getattr(value, "elts", []) if isinstance(e, ast.Constant)]
                found += [f"{rel}:{node.lineno}: __all__ re-exports the imported name {name!r}"
                          for name in listed if name in imported and name not in defined]
            elif isinstance(value, ast.Name) and value.id in imported:
                found.append(f"{rel}:{node.lineno}: {target} = {value.id} aliases an imported name")
            elif (isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name)
                  and value.value.id in modules):
                found.append(f"{rel}:{node.lineno}: {target} = {value.value.id}.{value.attr} aliases another "
                             "module's symbol")
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            a = fn.args
            params = {p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if p is not None}
            found += [f"{rel}:{stmt.lineno}: {fn.name}() deletes its parameter {t.id!r}: accepted only to be ignored"
                      for stmt in fn.body if isinstance(stmt, ast.Delete)
                      for t in stmt.targets if isinstance(t, ast.Name) and t.id in params]
    return found


def test_src_reexports_nothing():
    assert violations(_SRC) == []


def test_one_injected_reexport_in_a_copy_of_src_is_caught(tmp_path):
    copy = tmp_path / "fanops"
    shutil.copytree(_SRC, copy, ignore=shutil.ignore_patterns("__pycache__"))
    cli = copy / "cli.py"
    cli.write_text(cli.read_text() + "\nfrom fanops.config import Config as _ReexportedConfig  # noqa: F401\n")
    found = violations(copy)
    assert len(found) == 1 and found[0].startswith("fanops/cli.py:") and "noqa F401" in found[0]


def test_every_reexport_shape_is_caught(tmp_path):
    pkg = tmp_path / "fanops"
    (pkg / "sub").mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "sub" / "__init__.py").write_text("")
    (pkg / "owner.py").write_text("def thing():\n    return 1\n")
    (pkg / "noqa_facade.py").write_text("from fanops.owner import thing  # noqa: F401\n")
    (pkg / "name_alias.py").write_text("from fanops.owner import thing\n_thing = thing\n")
    (pkg / "module_alias.py").write_text("from fanops import owner\nthing = owner.thing\n")
    (pkg / "sub" / "relative_alias.py").write_text("from .. import owner as _o\nthing = _o.thing\n")
    (pkg / "all_facade.py").write_text('from fanops.owner import thing\n__all__ = ["thing"]\n')
    (pkg / "ignored_param.py").write_text("class C:\n    def f(self, cfg, *, navigate=True):\n"
                                          "        del navigate\n        return cfg\n")
    (pkg / "clean.py").write_text('from fanops.owner import thing\n\n\ndef use():\n    return thing()\n\n\n'
                                  'def local():\n    x = thing()\n    del x\n\n\n__all__ = ["use"]\n')
    flagged = sorted(v.split(":")[0] for v in violations(pkg))
    assert flagged == ["fanops/all_facade.py", "fanops/ignored_param.py", "fanops/module_alias.py",
                       "fanops/name_alias.py", "fanops/noqa_facade.py", "fanops/sub/relative_alias.py"]
