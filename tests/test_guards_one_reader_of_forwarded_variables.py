"""A launch reads the variables it forwards through one reader (cassini-ud13).

What a launch forwards comes from two places now: the caller's shell, then
the profile's secrets file (cassini/forwarded.py, read for every launch path
by main._forwarded()). Before that, `cassini run` and `cassini start-run`
each built the same dict by hand, `{k: os.environ[k] for k in (*FORWARD_ENV,
*prof.forward_env) if os.environ.get(k)}`, and `cassini test` forwarded
nothing. A launch path that reads the shell by hand again forwards nothing
from the file, and nothing would say so: the run exits 0 and records "GAM:
not configured", which is the bug this ticket closed.

The rule, AST over every module in cassini/ (tests/package_scan.py), the
reader itself exempt:

1. no `forward=` or `exported=` argument of a call reads the environment
   (`os.environ`, a bare `environ`, `os.getenv`), and
2. no comprehension or loop over the forwarded names (`FORWARD_ENV`, a
   profile's `forward_env`) reads the environment.

The supervisor's own slice environment (`{k: os.environ[k] for k in
forwarded}`) passes both: it reads its own container's environment, by the
names the launch sent it, and hands them to `env=`.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# The one reader of the caller's shell for a launch's forwarded names.
OWNER = "forwarded.py"
_KEYWORDS = frozenset({"forward", "exported"})
_NAMES = frozenset({"FORWARD_ENV", "forward_env"})


def _reads_environment(node: ast.AST) -> bool:
    for inner in ast.walk(node):
        if isinstance(inner, ast.Attribute) and inner.attr in ("environ", "getenv"):
            return True
        if isinstance(inner, ast.Name) and inner.id in ("environ", "getenv"):
            return True
    return False


def _names_the_forwarded(node: ast.AST) -> bool:
    return any(
        (isinstance(inner, ast.Name) and inner.id in _NAMES)
        or (isinstance(inner, ast.Attribute) and inner.attr in _NAMES)
        for inner in ast.walk(node)
    )


def _offences(source: str) -> list[int]:
    """The lines where the module reads the environment for what a launch
    forwards, by either shape."""
    found: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            found.update(
                kw.value.lineno for kw in node.keywords if kw.arg in _KEYWORDS and _reads_environment(kw.value)
            )
        if isinstance(node, ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp):
            if any(_names_the_forwarded(gen.iter) for gen in node.generators) and _reads_environment(node):
                found.add(node.lineno)
        if isinstance(node, ast.For) and _names_the_forwarded(node.iter) and _reads_environment(node):
            found.add(node.lineno)
    return sorted(found)


def _scan(root: Path = PKG) -> list[str]:
    return [
        f"{rel(path, root)}:{line}"
        for path in modules(root)
        if rel(path, root) != OWNER
        for line in _offences(path.read_text())
    ]


def test_no_launch_reads_the_shell_for_what_it_forwards_but_the_one_reader():
    offenders = _scan()
    assert not offenders, (
        f"{offenders}: these read the caller's environment for the variables a launch forwards. Read them "
        "through main._forwarded() (cassini/forwarded.py), which also fills each name the shell leaves "
        "unset from the profile's secrets file; a launch that reads the shell by hand forwards nothing "
        "from the file, and no error says so (cassini-ud13)."
    )


def test_the_scan_reads_the_launches_that_forward():
    """Non-vacuity: main.py passes `forward=` at three launches and
    `exported=` once, so the rule is about code that exists."""
    tree = ast.parse((PKG / "main.py").read_text())
    passed = [kw.arg for node in ast.walk(tree) if isinstance(node, ast.Call) for kw in node.keywords]
    assert passed.count("forward") >= 3 and passed.count("exported") >= 1, passed


def _found(source: str) -> list[int]:
    return _offences(textwrap.dedent(source))


def test_the_detector_sees_the_reads_that_shipped_and_their_variants():
    assert _found("""
        def run(prof):
            forward_names = (*FORWARD_ENV, *prof.forward_env)
            chosen = runenv.choose(
                args,
                exported={k: os.environ[k] for k in forward_names if os.environ.get(k)},
            )
        def start_run(prof):
            launch(forward={k: os.environ[k] for k in (*FORWARD_ENV, *prof.forward_env) if os.environ.get(k)})
        def by_getenv(prof):
            launch(forward=dict((k, os.getenv(k)) for k in names))
        def bare_environ(prof):
            values = {k: environ[k] for k in prof.forward_env if k in environ}
        def a_loop(prof):
            out = {}
            for k in FORWARD_ENV:
                if os.environ.get(k):
                    out[k] = os.environ[k]
    """) == [6, 9, 11, 13, 16]


def test_the_detector_passes_the_one_reader_and_the_supervisors_own_environment():
    assert (
        _found("""
        def run(prof):
            fw = _forwarded((*FORWARD_ENV, *prof.forward_env), prof, nothing="")
            launch(forward=fw.values)
            runenv.choose(args, exported=fw.values)
        def supervisor_slice(forwarded, repo_env):
            run_slice(env={**{k: os.environ[k] for k in forwarded if k in os.environ}, **(repo_env or {})})
        def names_only(prof):
            return [k for k in prof.forward_env if k not in FORWARD_ENV]
    """)
        == []
    )


def test_the_scan_reads_a_subpackage_and_exempts_only_the_reader(tmp_path):
    root = plant(
        tmp_path / "cassini",
        {
            OWNER: "def read(names):\n    return {k: os.environ[k] for k in names}\n",
            "fleet/launcher.py": "def go(prof):\n    launch(forward={k: os.environ[k] for k in prof.forward_env})\n",
        },
    )
    assert _scan(root) == ["fleet/launcher.py:2"]


# --- which names a launch forwards (cassini-vqdy) ---------------------------
#
# `cassini env` reports what a launch forwards by calling the helpers the
# launches call. A launch that built its own name set again, `(*FORWARD_ENV,
# *prof.forward_env)` inline as run() and start-run did, could forward names
# `cassini env` does not list. So the forwarded names are read only in the
# functions that decide them, and in `_exported`, which decides which of them
# the run banner shows with a value. profile.py declares the field.
_DECIDERS = {"main.py": frozenset({"_run_forwards", "_slice_forwards", "_file_profile", "_exported"})}
_FIELD_OWNER = "profile.py"


def _name_set_reads(source: str, allowed: frozenset[str]) -> list[int]:
    """The lines reading `FORWARD_ENV` or a profile's `forward_env` outside
    the functions in `allowed`; the constant's own assignment is not a read."""
    found: list[int] = []

    def visit(node: ast.AST, inside: bool) -> None:
        for child in ast.iter_child_nodes(node):
            here = inside or (isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) and child.name in allowed)
            loaded = isinstance(child, ast.Name | ast.Attribute) and isinstance(child.ctx, ast.Load)
            named = (isinstance(child, ast.Name) and child.id in _NAMES) or (
                isinstance(child, ast.Attribute) and child.attr in _NAMES
            )
            if loaded and named and not here:
                found.append(child.lineno)
            visit(child, here)

    visit(ast.parse(source), False)
    return sorted(found)


def _name_set_scan(root: Path = PKG) -> list[str]:
    return [
        f"{rel(path, root)}:{line}"
        for path in modules(root)
        if rel(path, root) != _FIELD_OWNER
        for line in _name_set_reads(path.read_text(), _DECIDERS.get(rel(path, root), frozenset()))
    ]


def test_only_the_deciding_functions_read_which_names_a_launch_forwards():
    offenders = _name_set_scan()
    assert not offenders, (
        f"{offenders}: these read FORWARD_ENV or a profile's forward_env directly. Take a launch's "
        "names from main._run_forwards() (a full run) or main._slice_forwards() (a slice), and whether "
        "it reads the secrets file from main._file_profile(), so `cassini env` reports what the launch "
        "does (cassini-vqdy)."
    )


def test_the_name_set_detector_sees_an_inline_set_and_passes_the_deciders():
    source = textwrap.dedent("""
        FORWARD_ENV = ("A",)
        def _run_forwards(prof):
            return (*FORWARD_ENV, *prof.forward_env)
        def run(prof):
            fw = _forwarded((*FORWARD_ENV, *prof.forward_env), prof)
        def test(prof):
            fw = _forwarded(_slice_forwards(prof), prof)
            reads = prof.name if prof.forward_env else None
    """)
    assert _name_set_reads(source, frozenset({"_run_forwards"})) == [6, 6, 9]


def test_the_name_set_scan_reads_a_subpackage_and_exempts_the_field(tmp_path):
    root = plant(
        tmp_path / "cassini",
        {
            _FIELD_OWNER: "def load(raw):\n    return Profile(forward_env=tuple(raw.forward_env))\n",
            "fleet/launcher.py": "def go(prof):\n    launch(names=prof.forward_env)\n",
        },
    )
    assert _name_set_scan(root) == ["fleet/launcher.py:2"]
