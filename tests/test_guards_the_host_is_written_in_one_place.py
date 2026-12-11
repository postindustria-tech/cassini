"""The process's host is written in one place: `main._pin_host` (cassini-2i57.6).

Every lower layer reads the host through `runtime.host()`, which reads
REMOTE_TEST_HOST per call. So whoever writes that variable steers every sync,
launch and daemon read after it, for the rest of the process. On
feature/fleet it was written in two places: `_pin_host`, which pins the
machine placement chose or a launch record named, and `_asking`, which swapped
it around a slot reservation and put it back by a loop over computed keys.

The write is a known gap, not the design: main's principles say code that
needs a particular host receives it as a parameter (docs/architecture/
principles.md, "Hand out a capability"), and once cassini-ry7g.3 builds each
capability from a host value, a host written into the environment afterwards
steers nothing and nothing reports it. Until then the write has one owner, so
there is one place to delete. `main.PerRun` and `runtime.run_remote(host=)`
already carry the host as a value.

Three rules, AST over every module in cassini/ (tests/package_scan.py):

  * a write of REMOTE_TEST_HOST, or of CASSINI_HOST_ORIGIN, which says who
    chose the host and must change with it, happens only in `_pin_host`.
    A write is an assignment, a `del`, `pop`, `setdefault`, `putenv` or
    `unsetenv`, keyed by the variable's name or its constant;
  * a write to `os.environ` whose key is computed (`os.environ[key] = ...`,
    `os.environ.update(...)`) can write the host without naming it, which is
    how `_asking` restored it, so it is allowed only where COMPUTED_KEY_WRITERS
    says why the key is never the host;
  * `_pin_host` is called by the per-run preamble and by placement alone
    (PIN_CALLERS, cassini-2i57.10). `_asking` went through the one writer
    and still rewrote the host around a call: a third caller is that shape
    again. Code that asks another machine names it instead
    (`runtime.run_remote(host=)`, every verb of cassini/boxslots.py).

The CLI behaviour, that each per-run command reads the machine the run went
to, is tests/test_fleet_routing.py's; this keeps a second writer from coming
back beside it.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# The names and values that address the process's host.
HOST_KEYS = frozenset({"HOST_ENV", "REMOTE_TEST_HOST", "HOST_ORIGIN_ENV", "CASSINI_HOST_ORIGIN"})

WRITER = ("main.py", "_pin_host")

# (module, function) -> why it pins the process's host (cassini-2i57.10).
PIN_CALLERS = {
    ("main.py", "_per_run"): "the per-run preamble: the machine the command's run is on",
    ("main.py", "_place_on_fleet"): "placement: the machine it chose, once the run is placed there",
}

# (module relative to cassini/, function) -> why its computed key is never the host.
COMPUTED_KEY_WRITERS = {
    ("state.py", "_env_overlay"): (
        "Overlays COMPOSE_PROJECT_NAME onto the environment for the one Observer call "
        "(`compose_image_refs()`) that needs it, and restores what was there; its only caller "
        "passes that one key."
    ),
}

_ENV_METHODS = frozenset({"pop", "setdefault", "update", "clear", "popitem", "__setitem__", "__delitem__"})
_KEYLESS = frozenset({"update", "clear", "popitem"})


def _is_environ(node: ast.AST) -> bool:
    """`os.environ`, or a bare `environ` imported from os."""
    if isinstance(node, ast.Attribute):
        return node.attr == "environ" and isinstance(node.value, ast.Name) and node.value.id == "os"
    return isinstance(node, ast.Name) and node.id == "environ"


def _key_kind(key: ast.AST | None) -> str:
    """'host', 'other' (a named constant or a literal that is not the host),
    or 'computed' (anything whose value the source does not name)."""
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return "host" if key.value in HOST_KEYS else "other"
    name = key.attr if isinstance(key, ast.Attribute) else key.id if isinstance(key, ast.Name) else None
    if name is None:
        return "computed"
    if name in HOST_KEYS:
        return "host"
    return "other" if name.isupper() else "computed"


def _writes(source: str, *, every: bool = False) -> list[tuple[str, int, str]]:
    """(enclosing function, line, 'host' | 'computed') of every write to the
    process environment in `source` whose key is the host or is computed;
    with `every`, of every write, whatever its key ('other' for a named one)."""
    found: list[tuple[str, int, str]] = []

    def record(fn: str, node: ast.AST, key: ast.AST | None) -> None:
        kind = _key_kind(key)
        if every or kind != "other":
            found.append((fn, node.lineno, kind))

    def visit(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            here = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else fn
            targets: list[ast.expr] = []
            if isinstance(child, ast.Assign | ast.Delete):
                targets = list(child.targets)
            elif isinstance(child, ast.AugAssign | ast.AnnAssign):
                targets = [child.target]
            for target in targets:
                if isinstance(target, ast.Subscript) and _is_environ(target.value):
                    record(here, child, target.slice)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
                owner, method = child.func.value, child.func.attr
                if _is_environ(owner) and method in _ENV_METHODS:
                    record(here, child, None if method in _KEYLESS or not child.args else child.args[0])
                if isinstance(owner, ast.Name) and owner.id == "os" and method in {"putenv", "unsetenv"}:
                    record(here, child, child.args[0] if child.args else None)
            visit(child, here)

    visit(ast.parse(source), "<module>")
    return found


def _scan(root: Path = PKG) -> list[tuple[str, str, int, str]]:
    return [(rel(path, root), fn, line, kind) for path in modules(root) for fn, line, kind in _writes(path.read_text())]


def _offenders(root: Path = PKG) -> list[str]:
    out: list[str] = []
    for module, fn, line, kind in _scan(root):
        if kind == "host" and (module, fn) != WRITER:
            out.append(f"{module}:{line} in {fn}() writes the host")
        if kind == "computed" and (module, fn) not in COMPUTED_KEY_WRITERS:
            out.append(f"{module}:{line} in {fn}() writes os.environ by a computed key")
    return out


def test_the_host_is_written_only_by_pin_host():
    offenders = _offenders()
    assert not offenders, (
        f"{offenders}: REMOTE_TEST_HOST and CASSINI_HOST_ORIGIN are written by main._pin_host alone "
        "(cassini-2i57.6). Hand the host down as a value (main.PerRun.host, runtime.run_remote(host=)), "
        "or call _pin_host; a computed-key write needs a COMPUTED_KEY_WRITERS entry saying why its key "
        "is never the host."
    )


def test_the_writer_still_writes_the_host():
    """Non-vacuity: the scan finds the one writer, so the rule above is about
    a write that exists."""
    assert {(module, fn) for module, fn, _, kind in _scan() if kind == "host"} == {WRITER}


def test_the_computed_key_allowlist_only_shrinks():
    stale = set(COMPUTED_KEY_WRITERS) - {(module, fn) for module, fn, _, kind in _scan() if kind == "computed"}
    assert not stale, f"COMPUTED_KEY_WRITERS entries {sorted(stale)} write no computed key any more; remove them."


def test_main_writes_the_process_environment_only_where_it_pins_the_host():
    """The remediation plan's WS9b (cassini-2i57.11): main.py, the transport,
    assigns os.environ nowhere but WS5's one site, `_pin_host`. Placement's
    clocks, reservation and wait are the use case's (fleet/placement.py) and
    change no variable around a call; whatever main.py itself needs to set
    goes to a child process's own environment, never this process's."""
    stray = [
        f"main.py:{line} in {fn}()"
        for fn, line, _ in _writes((PKG / "main.py").read_text(), every=True)
        if ("main.py", fn) != WRITER
    ]
    assert not stray, f"{stray} write os.environ: main.py writes it only in _pin_host"
    assert {fn for fn, _, _ in _writes((PKG / "main.py").read_text(), every=True)} == {WRITER[1]}


def test_every_write_is_seen_whatever_its_key():
    assert _writes(
        textwrap.dedent("""
        def wait():
            os.environ["DOCKER_HOST"] = "unix:///x"
            os.environ.update(saved)
            return os.environ.get("DOCKER_HOST")
    """),
        every=True,
    ) == [("wait", 3, "other"), ("wait", 4, "computed")]


def _found(source: str) -> list[tuple[str, int, str]]:
    return _writes(textwrap.dedent(source))


def test_the_detector_sees_every_way_to_write_the_host():
    assert _found("""
        def a(alias):
            os.environ[runtime.HOST_ENV] = alias
        def b():
            os.environ.pop("REMOTE_TEST_HOST", None)
        def c():
            del os.environ[HOST_ORIGIN_ENV]
        def d(alias):
            os.environ.setdefault(HOST_ENV, alias)
        def e(alias):
            os.putenv("REMOTE_TEST_HOST", alias)
        def f(alias):
            environ[HOST_ENV] = alias
    """) == [(fn, line, "host") for fn, line in (("a", 3), ("b", 5), ("c", 7), ("d", 9), ("e", 11), ("f", 13))]


def test_the_detector_sees_the_restore_loop_asking_used():
    """The shape that shipped: a saved copy put back key by key, which never
    names the host it writes."""
    assert _found("""
        def asking(saved):
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            os.environ.update(saved)
    """) == [("asking", 5, "computed"), ("asking", 7, "computed"), ("asking", 8, "computed")]


def test_the_detector_passes_reads_and_other_named_variables():
    assert (
        _found("""
        def reads():
            return os.environ.get(HOST_ENV), os.environ[HOST_ENV], HOST_ENV in os.environ
        def others():
            os.environ["DOCKER_HOST"] = "unix:///x"
            os.environ[CACHE_OPT_OUT] = "1"
            env = {**os.environ, HOST_ENV: "b"}
    """)
        == []
    )


def test_the_scan_reads_subpackages(tmp_path):
    """A writer under cassini/fleet/ is found, and a fleet module named like
    the writer's module is not the writer."""
    source = "import os\n\ndef _pin_host(alias):\n    os.environ['REMOTE_TEST_HOST'] = alias\n"
    root = plant(tmp_path, {"main.py": source, "fleet/main.py": source})
    assert _offenders(root) == ["fleet/main.py:4 in _pin_host() writes the host"]


def _pin_calls(source: str) -> list[tuple[str, int]]:
    """(innermost enclosing function, line) of every call of `_pin_host`,
    by its bare name or as an attribute (`main._pin_host`)."""
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            here = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else fn
            if isinstance(child, ast.Call):
                func = child.func
                name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
                if name == WRITER[1]:
                    found.append((here, child.lineno))
            visit(child, here)

    visit(ast.parse(source), "<module>")
    return found


def _pin_callers(root: Path = PKG) -> set[tuple[str, str]]:
    return {(rel(path, root), fn) for path in modules(root) for fn, _ in _pin_calls(path.read_text())}


def test_only_the_preamble_and_placement_pin_the_host():
    stray = _pin_callers() - set(PIN_CALLERS)
    assert not stray, (
        f"{sorted(stray)} call _pin_host: only the per-run preamble and placement pin the process's host "
        "(cassini-2i57.10). To ask another machine, name it (runtime.run_remote(host=), cassini/boxslots.py) "
        "rather than pinning it around the call, as main's _asking did."
    )


def test_every_named_caller_still_pins_it():
    """Non-vacuity, and the list only shrinks."""
    assert _pin_callers() == set(PIN_CALLERS)


def test_the_detector_sees_a_host_pinned_around_a_call():
    """The shape cassini-2i57.10 deleted, and a closure inside an allowed
    function, which is a caller of its own."""
    assert _pin_calls(
        textwrap.dedent("""
        @contextlib.contextmanager
        def _asking(alias):
            before = os.environ.get(HOST_ENV)
            _pin_host(alias, None)
            try:
                yield
            finally:
                main._pin_host(before, None)

        def _place_on_fleet(wid):
            def reserve(placement):
                _pin_host(placement.alias, None)
    """)
    ) == [("_asking", 5), ("_asking", 9), ("reserve", 13)]


def test_the_detector_passes_reads_and_a_host_named_to_the_transport():
    assert (
        _pin_calls(
            textwrap.dedent("""
        def reserve(machine):
            alias = runtime.host()
            boxslots.reserve(base, run_id, host=machine.ssh_alias, limit=1, count=5)
            pin_host_later = "_pin_host"
    """)
        )
        == []
    )
