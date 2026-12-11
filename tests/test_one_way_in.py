"""There is ONE way to put work on the box, enforced structurally.

Not because the current code is right, but because testing cannot keep it right.
`cassini run` and `cassini test` drifted into two entry points with different
guarantees — one acquired a run slot, the other did not — and no test caught it,
because a test suite only covers the paths someone thought to write. The third
entry point, added six months from now by someone who has never read this file,
is the one that matters.

So the rule is structural: exactly one function starts remote work,
`lifecycle.launch()`, and everything it guarantees is guaranteed by
construction. A new path cannot silently skip the slot, the labels, the expiry
or the manifest, because nothing else may reach past it.

Creating a container at all is the daemon boundary's to refuse: only
`daemon.Mutator` writes, ruff refuses `daemon._cli` outside daemon.py (TID251,
SLF001), and the only docker commands written as shell text are daemon.py's
and the transport's own handshake in runtime.py (cassini-ry7g.6). The
container scan this file used to carry was deleted with that last route.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# The module whose `launch()` is the single entry point, so the one module that
# may call `start_run`.
LAUNCHER = "launch.py"


def test_launch_is_the_documented_entry_point():
    src = (PKG / LAUNCHER).read_text()
    assert "def launch(" in src, "the single entry point is gone"
    assert "THE way remote work starts" in src, "its contract is no longer stated where it lives"


def test_launch_guarantees_a_supervisor_for_every_kind():
    """`run` and `test` differ in the COMMAND, not in what owns them.

    STRENGTHENED after a review found this assertion too weak to bind: it
    checked only that "start_run(" appeared, so a launch() that BRANCHED —
    supervisor for one kind, something else for another — would retire the
    guarantee while keeping this test green. That branch is precisely what was
    proposed and rejected: a local flock hold cannot survive what a supervisor
    hold survives (docker run without -d does not die with its client, so a
    dropped ssh frees the slot while pytest keeps running), and slots.acquire is
    flock on a path that only exists ON THE BOX.

    So the assertion is now about the SHAPE: exactly one executor, no branching.
    """
    import inspect

    from cassini import launch as launch_mod

    src = inspect.getsource(launch_mod.launch)
    assert "start_run(" in src, "launch no longer routes through the supervisor"
    assert "kind=kind" in src, "launch drops the kind rather than stamping it"

    # PARSED, not grepped. Every text-scanning version of this tripped on the
    # DOCSTRING, which names the things it forbids in order to explain why —
    # the fifth time in one session a scanner matched prose about a rule
    # instead of code breaking it.
    tree = ast.parse(textwrap.dedent(src)).body[0]
    code = [n for n in tree.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]

    named = [
        n.func.id for stmt in code for n in ast.walk(stmt) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    ]
    attrs = [
        f"{n.func.value.id}.{n.func.attr}"
        for stmt in code
        for n in ast.walk(stmt)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
    ]

    assert named.count("start_run") == 1, f"expected exactly one way to launch, found {named}"
    assert not any(isinstance(n, ast.If) for stmt in code for n in ast.walk(stmt)), (
        "launch branches — the executor must not depend on what is being run"
    )
    assert "slots.acquire" not in attrs, (
        "launch acquires a slot itself. The slot must be held by the thing doing "
        "the work for its whole duration; a client-side hold is released by a "
        "dropped pipe while the container keeps running."
    )


class TestBothCommandsGoThroughTheOneEntryPoint:
    """cassini-zp4: `cassini test` bypassed the supervisor AND the slot semaphore.

    RECORDED HONESTLY: this test was written AFTER the fix, not red-first. The
    bug was found by the user asking why the display treated the two commands
    differently, and fixed in the same session. Compensated by mutation testing
    below — the assertions are proven to fail when the bypass is restored, which
    is the evidence red-first would otherwise have given.

    Root cause, one sentence: `slots.acquire` existed only inside the
    supervisor, and `cassini test` built a bare container instead of a
    supervisor, so the box's concurrency policy applied to only one of the two
    ways of putting work on it.
    """

    def test_the_test_command_launches_through_the_single_entry_point(self):
        import inspect

        from cassini import main

        src = inspect.getsource(main.test)
        assert "launch_mod.launch(" in src, "cassini test does not go through the one entry point"

    def test_the_test_command_does_not_build_its_own_container(self):
        """The bypass was a bare `docker run` assembled here rather than a
        supervisor: no slot, no expiry, no manifest, no recorded exit code."""
        import inspect

        from cassini import main

        # Code, not prose: the comment in main.test NAMES run_slice while
        # explaining why it is gone, and an earlier version of this assertion
        # tripped on that. Same trap as scanning a Dockerfile for "docker.io"
        # inside the comment warning against it.
        code = "\n".join(ln for ln in inspect.getsource(main.test).splitlines() if not ln.strip().startswith("#"))
        assert "run_slice" not in code, "the bare-container path is back"

    def test_the_bare_container_implementation_is_gone(self):
        """Deleted, not deprecated. A second implementation is the leak surface
        whether or not anything currently calls it."""
        from cassini import lifecycle

        assert not hasattr(lifecycle, "run_slice")
        assert not hasattr(lifecycle, "_run_slice_legacy")

    def test_launch_always_acquires_a_slot_via_the_supervisor(self):
        """The slot is held by the supervisor, so routing through launch() is
        what makes the concurrency cap apply to every workload rather than
        half of them."""
        import inspect

        from cassini import launch as launch_mod
        from cassini import supervisor

        assert "slots.acquire" in inspect.getsource(supervisor.run)
        assert "start_run(" in inspect.getsource(launch_mod.launch)


def _start_run_callers(root: Path = PKG) -> dict[str, list[int]]:
    """Lines, in every module but the launcher, subpackages included, that
    call `<something>.start_run(...)`."""
    offenders: dict[str, list[int]] = {}
    for f in modules(root):
        if rel(f, root) == LAUNCHER:
            continue
        tree = ast.parse(f.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "start_run":
                offenders.setdefault(rel(f, root), []).append(node.lineno)
    return offenders


def test_a_start_run_call_in_the_fleet_is_caught(tmp_path):
    """The scan reads subpackages (cassini-2i57.2). Only the package's own
    launch.py is the launcher (cassini-ry7g.2), not a fleet module of the
    same name."""
    source = "def place(spec):\n    return launch.start_run(spec)\n"
    root = plant(tmp_path, {"launch.py": source, "fleet/launch.py": source, "fleet/service.py": source})

    assert _start_run_callers(root) == {"fleet/launch.py": [2], "fleet/service.py": [2]}


def test_only_lifecycle_calls_start_run():
    """`launch()` is the one way in only if nothing reaches past it.

    Found by sweeping call sites after the epic's exit condition passed:
    `cassini start-run` called `lifecycle.start_run` DIRECTLY, so the
    unification that fixed `cassini test` had left the full-run path outside it.
    Functionally identical at the time — and that is exactly how the first
    divergence started, with `run_slice` doing the same thing start_run did
    until one of them gained a guarantee the other did not.

    It had already begun: `box=` (the per-repo profile) reaches the supervisor
    through launch(), so a full run launched around it would carry no profile
    and nobody would learn that from a failing test.

    Text-scanned on CODE only, for the reason this file has hit six times: the
    docstrings above name `start_run` while explaining it.
    """
    offenders = _start_run_callers()
    assert offenders == {}, (
        f"{offenders} call start_run directly. Go through lifecycle.launch() — "
        f"it is what makes a guarantee added there apply to every kind of run."
    )


def test_every_flag_the_supervisor_reads_is_one_something_sends():
    """The supervisor's argv is a WIRE, and a wire has two ends.

    `--slice-suite`, `--worktree`, `--branch`, the six `--db-*` flags and
    `--compose-file` were all added to the supervisor's parser and to
    lifecycle's argv builder in the same change — but nothing made that
    pairing necessary. An option parsed and never sent is a default silently
    standing in for a repo's fact; an option sent and never parsed is an
    argparse error at launch, on the box, where nobody is watching.

    This project has now shipped that shape three times in one epic: a producer
    whose consumer was deleted (env forwarding, so BDD_XDIST_N=8 went inert), a
    consumer whose producer was orphaned (ensure_image), and a guard pinning a
    call to a subcommand that did not exist. Each looked healthy from its own
    end.

    Only one direction is checked. lifecycle legitimately emits docker's own
    flags too, so "sent but not parsed" cannot be read off a literal scan —
    while "parsed but never sent" is exactly the silent case.
    """
    sup = ast.parse((PKG / "supervisor.py").read_text())
    parsed = set()
    for node in ast.walk(sup):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and str(node.args[0].value).startswith("--")
        ):
            parsed.add(str(node.args[0].value))

    life = ast.parse((PKG / "lifecycle.py").read_text())
    emitted = {
        n.value
        for n in ast.walk(life)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith("--")
    }

    missing = sorted(parsed - emitted)
    assert not missing, (
        f"the supervisor parses {missing} and nothing in lifecycle sends them. "
        f"An unsent option is a default quietly standing in for a real value."
    )
