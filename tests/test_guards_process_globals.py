"""No new process-global state in cassini/ without an explicit disposition.

This guard exists because cassini-5qh was the THIRD landing of one leak:

  1. ci_group_id's cache (fixed at 960fe07)
  2. identity.docker_socket's cache, fixed by an autouse fixture in
     tests/test_identity.py — correct, but scoped to that ONE module
  3. cassini-5qh: the same cache, poisoned from tests/test_main_pure.py, a
     module that never opted into that fixture

Every one of those fixes was right about the mechanism and wrong about the
scope, and nothing made the next instance visible. A process-global is not a bug
by itself — terminal attributes genuinely are process state — so this guard does
not ban them. It bans UNDISPOSITIONED ones: adding instance #5 means writing
down which of MIGRATE / ALLOWLIST / DEFER it is, in front of a reviewer.

Source-scanning is the right level here, and the usual "test behaviour, not code
text" rule does not apply: the defect is not any single global's behaviour, it is
the unbounded SET of them. There is no runtime observation of "someone added a
cache" — the next one is invisible until it flakes.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.package_scan import PKG, modules, plant, rel

# The dispositions come from cassini-5qh's codebase disease scan. Each entry is
# a promise that someone looked at this one and decided, not that it is fine.
DISPOSITIONED: dict[str, dict[str, str]] = {
    "identity.py": {
        "_cached_docker_socket": (
            "ALLOWLIST. The production optimisation cassini-5qh deliberately KEPT: start_run() "
            "resolves this socket twice and each miss is an SSH round trip. Keys discovery state "
            "by target and local/SSH transport; only confirmed success persists, failures retry "
            "after a one-second floor (cassini-d6ar). tests/conftest.py switches all cached state "
            "off for the whole suite via identity.CACHE_OPT_OUT, and it carries its own test."
        ),
    },
    "runtime.py": {
        "_SOCKET_RESOLVER": (
            "ALLOWLIST. A registration slot, not per-run data, and tests/conftest.py now registers "
            "it explicitly per worker so it no longer depends on whether cassini.main happened to "
            "be imported first."
        ),
        "_VERIFIED_DAEMON": (
            "ALLOWLIST (cassini-ockg). Amortizes a per-invocation daemon-identity fact the same way "
            "runtime.py's other per-process caches always have, and the "
            "same q3m9 lesson applied on arrival: keyed on the endpoint the socket resolver currently "
            "answers, and a FAILED handshake is never cached (only a verified success is), so the "
            "next call retries rather than trusting a remembered refusal. Reset per-test by "
            "tests/test_verified_daemon.py's own _isolated_cache fixture; every other test file gets "
            "a stubbed verified_daemon() from tests/conftest.py's _default_verified_daemon and never "
            "touches this global at all."
        ),
    },
    "stats_app.py": {
        "_original_termios": (
            "ALLOWLIST. Terminal attributes ARE process state, so a process-global is the correct "
            "model, not a leak. Also gated behind sys.stdout.isatty() and sys.stdin.isatty(), "
            "which the suite does not satisfy."
        ),
    },
}

_CACHE_NAMES = {"cache", "lru_cache"}


def _is_cache_decorator(node: ast.expr) -> bool:
    """@cache, @lru_cache, @lru_cache(maxsize=1), @functools.cache, ...

    All four spellings, because a guard that only knows the one spelling
    currently in the tree is a guard the next author walks straight past.
    """
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr in _CACHE_NAMES
    if isinstance(node, ast.Name):
        return node.id in _CACHE_NAMES
    return False


def process_globals(source: str) -> set[str]:
    """Every module-level binding this source can mutate after import.

    Two forms, because they are the two ways state outlives a call: a `global`
    statement rebinding a module-level name, and a functools cache, which is a
    module-level dict wearing a decorator.

    ast.walk rather than iterating the top level: a `global` inside a nested
    function or a method leaks exactly as hard as one in a plain function, and
    that is precisely where it is easy to miss by eye.
    """
    tree = ast.parse(source)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            found.update(node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(_is_cache_decorator(d) for d in node.decorator_list):
                found.add(node.name)
    return found


def _scan(root: Path = PKG) -> dict[str, set[str]]:
    return {rel(p, root): process_globals(p.read_text()) for p in modules(root)}


def _undispositioned(root: Path = PKG) -> dict[str, list[str]]:
    return {
        fname: sorted(names - set(DISPOSITIONED.get(fname, {})))
        for fname, names in _scan(root).items()
        if names - set(DISPOSITIONED.get(fname, {}))
    }


class TestEveryProcessGlobalIsDispositioned:
    def test_no_undispositioned_process_global_exists(self):
        surprises = _undispositioned()
        assert not surprises, (
            "new process-global state in cassini/ with no recorded disposition: "
            f"{surprises}. This is the shape that produced cassini-5qh three times. Add it to "
            "DISPOSITIONED above with MIGRATE / ALLOWLIST / DEFER<ticket> and a reason, or do not "
            "add the global."
        )

    def test_every_dispositioned_entry_still_exists(self):
        """A ratchet only ratchets if it shrinks.

        Without this, a global that gets removed leaves its allowlist entry
        behind, and the entry then silently pre-authorises a future global that
        happens to reuse the name.
        """
        live = _scan()
        stale = {
            fname: sorted(set(entries) - live.get(fname, set()))
            for fname, entries in DISPOSITIONED.items()
            if set(entries) - live.get(fname, set())
        }
        assert not stale, f"DISPOSITIONED lists globals that no longer exist; remove them: {stale}"


class TestTheSpecificRegressionCannotReturn:
    def test_the_public_docker_socket_is_not_itself_cached(self):
        """cassini-5qh in one line.

        The fix is not "identity.py has a cache" (it still does, deliberately) —
        it is that the cache sits behind a function that can bypass it. Putting
        the decorator back on the public name would restore the exact bug while
        leaving the count of process-globals unchanged, so the guard above
        cannot see it and this one must.
        """
        tree = ast.parse((PKG / "identity.py").read_text())
        public = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "docker_socket"]
        assert public, "identity.docker_socket disappeared; this guard is no longer guarding it"
        assert not any(_is_cache_decorator(d) for n in public for d in n.decorator_list), (
            "identity.docker_socket() is cached again at the public name, so the CACHE_OPT_OUT "
            "branch is unreachable and the suite is order-dependent (cassini-5qh)"
        )


class TestTheScannerItself:
    """Meta-tests. A guard nobody has tried to fool is a guard that passes for
    the wrong reason — every finding in this repo's history that survived
    review did so behind a green test."""

    def test_it_detects_a_plain_global_statement(self):
        assert process_globals("x = 1\ndef f():\n    global x\n    x = 2\n") == {"x"}

    def test_a_global_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2). A disposition names
        a module by its path inside the package, so identity.py's does not
        cover a fleet module of the same name."""
        cached = "from functools import lru_cache\n@lru_cache(maxsize=1)\ndef _cached_docker_socket(): ...\n"
        root = plant(tmp_path, {"identity.py": cached, "fleet/identity.py": cached})

        assert _undispositioned(root) == {"fleet/identity.py": ["_cached_docker_socket"]}

    def test_it_detects_a_bare_cache_decorator(self):
        assert process_globals("from functools import cache\n@cache\ndef f(): ...\n") == {"f"}

    @pytest.mark.parametrize(
        "src",
        [
            "from functools import lru_cache\n@lru_cache(maxsize=1)\ndef f(): ...\n",
            "import functools\n@functools.cache\ndef f(): ...\n",
            "import functools\n@functools.lru_cache()\ndef f(): ...\n",
        ],
        ids=["call-form", "attribute-form", "attribute-call-form"],
    )
    def test_it_detects_every_spelling_of_the_decorator(self, src):
        """The would-be-missed case. The tree currently contains only
        `@lru_cache(maxsize=1)`; a scanner written to that one literal would
        wave through `import functools` + `@functools.cache`."""
        assert process_globals(src) == {"f"}

    def test_it_detects_a_global_buried_in_a_nested_function(self):
        """The other would-be-missed case: iterating only module-level nodes
        looks correct and misses this entirely."""
        src = "y = 1\ndef outer():\n    def inner():\n        global y\n        y = 2\n    return inner\n"
        assert process_globals(src) == {"y"}

    def test_it_stays_silent_on_source_with_no_process_state(self):
        """The negative case — otherwise a scanner that returned everything
        would pass every test above."""
        src = "import os\ndef f(a, b):\n    local = a + b\n    return local + len(os.sep)\n"
        assert process_globals(src) == set()

    def test_a_decorator_that_merely_looks_similar_is_not_flagged(self):
        """Precision matters: a false positive trains people to edit the
        allowlist reflexively, which is how a ratchet stops meaning anything."""
        assert process_globals("@property\ndef f(self): ...\n") == set()
