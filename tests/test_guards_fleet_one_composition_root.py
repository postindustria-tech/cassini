"""The fleet chooses its adapters in one place (cassini-2i57.5).

The review (AR-02, adapter half; DRY-14) found the fake world chosen at
three call sites, each reading `CASSINI_FLEET_FAKE` at every call:
service.default_probe, service.provider_for and archive.default_archiver,
so a new code path could read the provider from one selector and the
archive from another, deleting through a real provider and archiving into
a fake, or the reverse. fleet/context.py's `build()` is now the one
composition root: it reads the variable once and chooses every adapter, and
it is the one production module that imports fleet/fake.py. And the
scale-up path (fleet/reconcile.py) reads the fleet through inventory.py,
never service.py, which is what made `grow` a hook on the placement wait.

Three guards keep it so, each over every module of the package
(tests/package_scan.py), each with an empty allowlist:

- `fake.FAKE_ENV`, or the variable's name as a string, is read only in
  context.build (its definition in fake.py aside);
- no production module but context.py imports fake;
- reconcile.py does not import service.py.

The behaviour is pinned through the CLI by tests/test_fleet_read_side.py
and tests/test_fleet_secrets_from_ssm.py, and by every fleet suite that
names a fake world. AST, not text: docstrings may name the variable.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

_ENV_NAME = "CASSINI_FLEET_FAKE"
_FAKE = "cassini.fleet.fake"
_ROOT = ("fleet/context.py", "build")
_DEFINED = "fleet/fake.py"


def _enclosing(tree: ast.AST) -> dict[ast.AST, str]:
    """Each node's enclosing function name, `<module>` at the top level."""
    owner: dict[ast.AST, str] = {}

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            owner[child] = name
            visit(child, name)

    visit(tree, "<module>")
    return owner


def _docstrings(tree: ast.AST) -> set[ast.AST]:
    found: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                found.add(body[0].value)
    return found


def _env_reads(source: str) -> list[tuple[str, int]]:
    """(enclosing function, line) for each read of FAKE_ENV, by attribute
    or bare name, and each string that is the variable's name."""
    tree = ast.parse(source)
    owner = _enclosing(tree)
    docs = _docstrings(tree)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "FAKE_ENV":
            found.append((owner.get(node, "<module>"), node.lineno))
        elif isinstance(node, ast.Name) and node.id == "FAKE_ENV" and isinstance(node.ctx, ast.Load):
            found.append((owner.get(node, "<module>"), node.lineno))
        elif isinstance(node, ast.Constant) and node.value == _ENV_NAME and node not in docs:
            found.append((owner.get(node, "<module>"), node.lineno))
    return sorted(found, key=lambda item: item[1])


def _fake_imports(source: str) -> list[int]:
    """The line of each import of fleet/fake.py, in any form."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [node.lineno for a in node.names if a.name == _FAKE]
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module == _FAKE:
                found.append(node.lineno)
            elif node.level == 0 and node.module == "cassini.fleet" and any(a.name == "fake" for a in node.names):
                found.append(node.lineno)
            elif node.level > 0 and (node.module == "fake" or any(a.name == "fake" for a in node.names)):
                found.append(node.lineno)
    return found


def _service_imports(source: str) -> list[int]:
    """The line of each import of fleet/service.py, in any form."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [node.lineno for a in node.names if a.name == "cassini.fleet.service"]
        elif isinstance(node, ast.ImportFrom):
            if node.module == "cassini.fleet.service" or (
                node.module in ("cassini.fleet", None) and any(a.name == "service" for a in node.names)
            ):
                found.append(node.lineno)
            elif node.level > 0 and node.module == "service":
                found.append(node.lineno)
    return found


def _env_offenders(root: Path = PKG) -> list[str]:
    return [
        f"{rel(path, root)}:{line} in {function}"
        for path in modules(root)
        for function, line in _env_reads(path.read_text())
        if (rel(path, root), function) != _ROOT and not (rel(path, root) == _DEFINED and function == "<module>")
    ]


def _import_offenders(root: Path = PKG) -> list[str]:
    return [
        f"{rel(path, root)}:{line}"
        for path in modules(root)
        if rel(path, root) not in (_ROOT[0], _DEFINED)
        for line in _fake_imports(path.read_text())
    ]


def test_the_fake_world_is_chosen_in_context_build_alone():
    offenders = _env_offenders()
    assert not offenders, (
        "read CASSINI_FLEET_FAKE only in fleet/context.py build(); take the adapter from the FleetContext:\n  "
        + "\n  ".join(offenders)
    )
    reads = [function for function, _ in _env_reads((PKG / _ROOT[0]).read_text())]
    assert reads.count(_ROOT[1]) == 1, f"context.build reads the variable {reads.count(_ROOT[1])} times, not once"


def test_no_production_module_but_the_context_imports_the_fake():
    offenders = _import_offenders()
    assert not offenders, "only fleet/context.py may import fleet/fake.py:\n  " + "\n  ".join(offenders)


def test_the_scale_up_path_never_imports_the_service():
    lines = _service_imports((PKG / "fleet" / "reconcile.py").read_text())
    assert not lines, (
        f"fleet/reconcile.py imports fleet/service.py at lines {lines}: read the fleet through inventory.py, "
        "or the import cycle that made `grow` a hook on the placement wait is back"
    )


# --- meta-tests -------------------------------------------------------------


def test_meta_every_way_to_read_the_variable_is_caught(tmp_path):
    """Positive: by attribute, by bare name, by its string, in a fleet
    module and at the top level."""
    root = plant(
        tmp_path,
        {
            "fleet/archive.py": "def default_archiver():\n    return os.environ.get(fake.FAKE_ENV)\n",
            "fleet/service.py": "from cassini.fleet.fake import FAKE_ENV\nWORLD = os.environ.get(FAKE_ENV)\n",
            "main.py": "def f():\n    return os.environ['CASSINI_FLEET_FAKE']\n",
        },
    )
    assert _env_offenders(root) == [
        "fleet/archive.py:2 in default_archiver",
        "fleet/service.py:2 in <module>",
        "main.py:2 in f",
    ]


def test_meta_the_root_and_the_definition_and_prose_pass(tmp_path):
    """Negative: context.build's one read, fake.py's definition, and a
    docstring naming the variable."""
    root = plant(
        tmp_path,
        {
            "fleet/context.py": "def build():\n    world = os.environ.get(fake.FAKE_ENV)\n",
            "fleet/fake.py": '"""Selected by CASSINI_FLEET_FAKE."""\nFAKE_ENV = "CASSINI_FLEET_FAKE"\n',
            "fleet/service.py": 'def f():\n    """CASSINI_FLEET_FAKE names a world; context.build reads it."""\n',
        },
    )
    assert _env_offenders(root) == []


def test_meta_every_way_to_import_the_fake_is_caught(tmp_path):
    root = plant(
        tmp_path,
        {
            "fleet/service.py": "from cassini.fleet import fake\n",
            "fleet/archive.py": "import cassini.fleet.fake\n",
            "fleet/reconcile.py": "from cassini.fleet.fake import FakeProvider\n",
            "fleet/bake.py": "from . import fake\n",
            "fleet/context.py": "from cassini.fleet import fake\n",
            "fleet/probe.py": "from cassini.fleet import faker, domain\n",
        },
    )
    assert _import_offenders(root) == [
        "fleet/archive.py:1",
        "fleet/bake.py:1",
        "fleet/reconcile.py:1",
        "fleet/service.py:1",
    ]


def test_meta_every_way_to_import_the_service_is_caught():
    source = (
        "from cassini.fleet import inventory, service\n"
        "import cassini.fleet.service\n"
        "from cassini.fleet.service import FleetStatus\n"
        "from . import service\n"
        "from .service import status\n"
    )
    assert _service_imports(source) == [1, 2, 3, 4, 5]


def test_meta_the_read_side_and_prose_are_not_the_service():
    source = (
        '"""service.status() once read the fleet."""\n'
        "from cassini.fleet import inventory, reconcile\n"
        "service_like = 1\n"
    )
    assert _service_imports(source) == []
