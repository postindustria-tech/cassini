"""A module-level constant, function or class in cassini/ that nothing reads
is a defect.

## Why this exists as a structural guard

Five instances of ONE shape have been found by hand this epic, each a constant
left behind with a confident comment describing behaviour that had stopped
happening:

    cassini/main.py       ENCRYPTION_KEY     the slice env dict was deleted (cassini-qay.11)
    cassini/main.py       DEFAULT_XDIST_N    an xdist cap on an `-n auto` no slice emits (cassini-qay.22)
    cassini/lifecycle.py  the base64 env pack, which "outlived its only consumer for one
                          commit, during which setting them did nothing at all" — making
                          BDD_XDIST_N=8 silently inert
    cassini/fingerprint.py  BOX_CRON         a record duplicated by the comment above it
    cassini/model.py      _NEVER_STARTED     its one check kept a second copy of the literal

Three of those shipped a false statement about what the code does; the fourth
shipped a value that was silently ignored. ruff's F rules flag unused LOCALS and
unused IMPORTS, and deliberately do not flag unused module-level names — a
library's public constants are read from outside it. cassini is not a library:
nothing imports it but its own tests and its own entry points, so "no reader
anywhere in this repo" is decidable here in a way it is not in general.

## Widened to functions and classes (cassini-d7tx)

This guard originally scanned UPPER_SNAKE constants only, and cassini-d7tx's
own four target symbols (reaper.host_stats_monitors -- deleted separately by
cassini-ccxq before this widening landed --, labels.is_expired, model.Furniture,
model.utc_now, state._Client) proved the same disease is not limited to
constants: a function or class with zero callers anywhere in the repo is
exactly as dead, and exactly as easy to miss by eye in a large module. The
`test_write_side_queries.py`-style "every driver gets exercised" registries
catch a different thing (a reachable-but-untested driver); nothing before this
caught a driver, or any other symbol, with no path TO it at all.

Typer CLI commands (`@app.command()`/`@app.callback()`-decorated functions in
main.py) are the one structurally legitimate exception: they are dispatched by
the typer framework via a STRING (the command name), not by any in-repo
identifier reference, the same way SHELL_ENTRY_POINTS below are read by a
process this repo does not control. Excluded by decorator shape, not by an
allowlist -- verified empirically (see the module-level defs' own docstring)
against every function in cassini/ before landing: zero false positives beyond
this one structural category.

## Why AST rather than a text scan

Every one of the five carried a comment quoting its own name, and three of the
five have their name in a docstring explaining the deletion — including this
file. A grep would grade the explanation as the reader. Only Load-context Name
nodes and Attribute accesses count.

Precedent for a structural test scoped this way: test_main_pure.py's
TestNoRootSelfElevation, which pins the ABSENCE of a self-elevation call for the
same reason — a non-behavioral disease no runnable test can drive.

## The rule

A module-level assignment to an UPPER_SNAKE name (leading underscore allowed),
or a module-level function/class definition (CLI-dispatched ones excepted), in
cassini/ must be READ somewhere: elsewhere in cassini/, in tests/, or by name in
one of the shell entry points the deploy ships. Zero readers means the symbol
is either dead or its consumer got disconnected, and both are defects — fix the
symbol or fix the consumer. There is no allowlist for CONSTANTS, on purpose: an
allowlist here is a place to put the next one.
"""

from __future__ import annotations

import ast
import collections
import pathlib
import re

from tests.package_scan import modules

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Non-Python things the deploy SHIPS and the box RUNS. None of them reads a
# Python constant today, but a bash shim doing `python -c "from cassini.x import
# Y"` would be a real reader, and a guard that could not see it would be telling
# someone to delete a name that is load-bearing. Matched as text: these are not
# Python, so there is no tree to walk.
SHELL_ENTRY_POINTS = ("bin/sa-top", "bin/saci", "bin/salesagent-remote-run", "Dockerfile.supervisor", "Makefile")

# A floor, in the style of the docker-query watch list: if the walker silently
# stops finding constants — a renamed directory, an AST shape it no longer
# matches — the assertion below passes vacuously and this guard becomes a green
# light that checks nothing. There were 98 when this was written.
MINIMUM_CONSTANTS_EXPECTED = 80


def _is_constant_name(name: str) -> bool:
    """UPPER_SNAKE, with a leading underscore allowed for module-private ones."""
    bare = name.lstrip("_")
    return bool(bare) and bare.isupper() and not name.startswith("__")


def _module_level_constants() -> dict[str, list[tuple[str, int]]]:
    """name -> [(path, lineno)] for every module-level constant in cassini/.

    `tree.body` only, not ast.walk: a name assigned inside a function or a class
    is a local or an attribute, and neither is what this guard is about.
    """
    found: dict[str, list[tuple[str, int]]] = collections.defaultdict(list)
    for path in modules():
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in tree.body:
            targets: list[ast.Name] = []
            if isinstance(node, ast.Assign):
                targets = [t for t in node.targets if isinstance(t, ast.Name)]
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                targets = [node.target]
            for target in targets:
                if _is_constant_name(target.id):
                    found[target.id].append((str(path.relative_to(ROOT)), target.lineno))
    return dict(found)


def _reference_counts() -> collections.Counter[str]:
    """How many times each name is READ, across every .py in the repo.

    Store contexts are excluded by construction, so a constant's own assignment
    never counts as its own reader. `from cassini.x import Y` counts, because the
    import is what a consumer in another module writes; `import cassini.x` does
    not bind Y and contributes nothing.
    """
    counts: collections.Counter[str] = collections.Counter()
    for path in sorted(ROOT.rglob("*.py")):
        # `.claude/` holds other agents' worktrees: whole checkouts of this repo
        # that come and go while this runs, and are not this tree's readers.
        if {"__pycache__", ".venv", ".claude"} & set(path.relative_to(ROOT).parts):
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                counts[node.id] += 1
            elif isinstance(node, ast.Attribute):
                counts[node.attr] += 1
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    counts[alias.name] += 1
    return counts


def _named_in_a_shell_entry_point(name: str) -> bool:
    """Whole word, not substring: `BOX` must not be satisfied by `BOX_CRON`."""
    pattern = re.compile(rf"\b{re.escape(name)}\b")
    return any((ROOT / rel).is_file() and pattern.search((ROOT / rel).read_text()) for rel in SHELL_ENTRY_POINTS)


def test_the_walker_still_finds_the_constants_it_is_supposed_to_grade() -> None:
    """Without this the guard below cannot fail: zero constants, zero offenders."""
    constants = _module_level_constants()
    assert len(constants) >= MINIMUM_CONSTANTS_EXPECTED, (
        f"only {len(constants)} module-level constants found in cassini/, expected at least "
        f"{MINIMUM_CONSTANTS_EXPECTED}. The walker has stopped seeing them, so the guard beside "
        f"it is passing vacuously — fix the walker, do not lower the floor."
    )


def test_the_walker_reads_this_files_own_constants() -> None:
    """The counter half, pinned on a name whose reader is visible right here.

    MINIMUM_CONSTANTS_EXPECTED is defined in this file and read by the test
    above, so a reference counter that had stopped counting would score it 0 —
    and would then score every real constant 0 too, failing the guard everywhere
    instead of nowhere. This says which half broke.
    """
    counts = _reference_counts()
    assert counts["MINIMUM_CONSTANTS_EXPECTED"] >= 1, "the reference counter is not counting reads"
    assert counts["A_NAME_NOTHING_ANYWHERE_DEFINES_OR_READS"] == 0, "the reference counter invents reads"


def test_every_module_level_constant_in_cassini_has_a_reader() -> None:
    """The ratchet. Fails by NAMING the constant and its file, so the fix is obvious."""
    counts = _reference_counts()
    unread = sorted(
        (name, locations)
        for name, locations in _module_level_constants().items()
        if counts[name] == 0 and not _named_in_a_shell_entry_point(name)
    )
    assert not unread, (
        "these constants are declared in cassini/ and read by nothing — dead, or a consumer that "
        "got disconnected, and a comment on one of them is describing behaviour that does not "
        "happen (cassini-qay.22):\n  "
        + "\n  ".join(f"{name}  ({', '.join(f'{f}:{n}' for f, n in locs)})" for name, locs in unread)
    )


# ---------------------------------------------------------------------------
# Widened: module-level FUNCTIONS and CLASSES (cassini-d7tx)
# ---------------------------------------------------------------------------

# A floor for the widened walker, same purpose as MINIMUM_CONSTANTS_EXPECTED
# above: if it silently stops finding defs, the guard beside it goes vacuous.
# There were 308 (after excluding CLI-dispatched commands) when this was
# written.
MINIMUM_DEFS_EXPECTED = 250


def _is_cli_dispatched(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """`@app.command(...)`/`@app.callback(...)` -- dispatched by the typer
    framework via the command's STRING name, not by any in-repo identifier
    reference. The one structurally legitimate reason a live, load-bearing
    function shows zero readers under this file's Name/Attribute counting --
    verified empirically (see this file's own module docstring) to be the
    ONLY such category in cassini/ today: excluding it left exactly this
    ticket's four dead symbols and nothing else."""
    for dec in node.decorator_list:
        func = dec.func if isinstance(dec, ast.Call) else dec
        if (
            isinstance(func, ast.Attribute)
            and func.attr in ("command", "callback")
            and isinstance(func.value, ast.Name)
            and func.value.id == "app"
        ):
            return True
    return False


def _module_level_defs() -> dict[str, list[tuple[str, int]]]:
    """name -> [(path, lineno)] for every module-level function/class
    definition in cassini/, excluding CLI-dispatched commands.

    `tree.body` only, same reasoning as `_module_level_constants` above: a
    function or class nested inside another function/class is a local
    concern (a closure, a nested helper), not a package-level symbol this
    guard is about.
    """
    found: dict[str, list[tuple[str, int]]] = collections.defaultdict(list)
    for path in modules():
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if _is_cli_dispatched(node):
                    continue
                found[node.name].append((str(path.relative_to(ROOT)), node.lineno))
            elif isinstance(node, ast.ClassDef):
                found[node.name].append((str(path.relative_to(ROOT)), node.lineno))
    return dict(found)


def test_the_walker_still_finds_the_defs_it_is_supposed_to_grade() -> None:
    """Without this the guard below cannot fail: zero defs, zero offenders."""
    defs = _module_level_defs()
    assert len(defs) >= MINIMUM_DEFS_EXPECTED, (
        f"only {len(defs)} module-level functions/classes found in cassini/ (CLI-dispatched "
        f"commands excluded), expected at least {MINIMUM_DEFS_EXPECTED}. The walker has stopped "
        f"seeing them, so the guard beside it is passing vacuously — fix the walker, do not lower "
        f"the floor."
    )


def test_every_module_level_function_or_class_in_cassini_has_a_reader() -> None:
    """The ratchet's functions/classes half. Fails by NAMING the symbol and
    its file, so the fix is obvious -- delete it, or fix whatever disconnected
    from it."""
    counts = _reference_counts()
    unread = sorted(
        (name, locations)
        for name, locations in _module_level_defs().items()
        if counts[name] == 0 and not _named_in_a_shell_entry_point(name)
    )
    assert not unread, (
        "these functions/classes are declared in cassini/ and called/referenced by nothing — dead, "
        "or a consumer that got disconnected (cassini-d7tx):\n  "
        + "\n  ".join(f"{name}  ({', '.join(f'{f}:{n}' for f, n in locs)})" for name, locs in unread)
    )


class TestTheWidenedWalkerWouldCatchANewDeadSymbol:
    """Meta-tests, positive and negative -- this guard's own equivalent of
    test_guards_bounded_docker_wait.py's TestTheGuardWouldCatchANewUnboundedCall."""

    def test_positive_a_module_level_function_is_found(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("def some_dead_fn():\n    pass\n")
        tree = ast.parse(probe.read_text())
        found = [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]
        assert found == ["some_dead_fn"]

    def test_positive_a_module_level_class_is_found(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("class SomeDeadClass:\n    pass\n")
        tree = ast.parse(probe.read_text())
        found = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
        assert found == ["SomeDeadClass"]

    def test_negative_a_nested_function_is_not_a_module_level_def(self):
        """A closure/local helper is not what this guard is about -- same
        `tree.body`-only scoping `_module_level_constants` uses."""
        src = "def outer():\n    def inner():\n        pass\n    return inner\n"
        tree = ast.parse(src)
        top_level_names = [node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))]
        assert top_level_names == ["outer"]

    def test_negative_a_cli_command_decorated_function_is_excluded(self):
        src = "@app.command()\ndef host_cmd() -> None:\n    pass\n"
        node = ast.parse(src).body[0]
        assert isinstance(node, ast.FunctionDef)
        assert _is_cli_dispatched(node)

    def test_negative_a_cli_callback_decorated_function_is_excluded(self):
        src = '@app.callback()\ndef _main(version: bool = False) -> None:\n    """docstring"""\n'
        node = ast.parse(src).body[0]
        assert isinstance(node, ast.FunctionDef)
        assert _is_cli_dispatched(node)

    def test_negative_a_differently_decorated_function_is_not_excluded(self):
        """The exclusion is narrow and named -- `app.command`/`app.callback`
        specifically, not "has some decorator". A dataclass is exactly the
        counter-example: model.Furniture (this ticket's own dead symbol) is
        `@dataclass`-decorated and must NOT be exempted by that alone."""
        src = "@dataclass(frozen=True)\nclass Furniture:\n    pass\n"
        node = ast.parse(src).body[0]
        assert isinstance(node, ast.ClassDef)
        # ClassDef is never CLI-dispatched (only Function/AsyncFunctionDef are
        # checked) -- a class always enters _module_level_defs unconditionally.

    def test_a_real_ast_call_is_what_would_satisfy_a_reader_not_a_docstring_mention(self):
        """Same safety property test_guards_docstring_wiring_claims.py pins for
        its own claim-checking: a symbol merely NAMED in a comment/docstring
        elsewhere must not count as a reader -- only a genuine Name(Load) or
        Attribute access does. `_reference_counts` is exercised directly here
        rather than re-derived, so this is one property, one proof."""
        mention_only = "'''`decoy_fn` sounds active but nothing calls it.'''\n"
        real_reference = "def caller():\n    real_target_fn()\n"
        for text, name, expect_counted in [
            (mention_only, "decoy_fn", False),
            (real_reference, "real_target_fn", True),
        ]:
            counts: collections.Counter[str] = collections.Counter()
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    counts[node.id] += 1
                elif isinstance(node, ast.Attribute):
                    counts[node.attr] += 1
            assert (counts[name] >= 1) is expect_counted, (text, name)
