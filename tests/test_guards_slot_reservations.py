"""Every run slot is taken through the box's reservations, and their script runs on any box (cassini-9rx5.43).

Two runs placed at once both read one free slot, synced, launched, and the
box queued the second. The fix reserves the slot on the box before the sync
and has the run's supervisor adopt it (cassini/slots.py). These keep it
fixed, and this guard pins each it can:

1. Every run slot is acquired with the run's id (`slots.acquire(...,
   reservation=...)`), so the acquire adopts that run's reservation and
   finds another run's taken. An acquire without it takes a reserved slot
   from under the run that reserved it, which then queues.
2. Every fleet placement that can launch reserves its slot. Since
   cassini-2i57.11 that is the placement use case's own step
   (fleet/placement.py), through the BoxSlots port its Session cannot be
   built without, which mypy checks; the `reserve=` hook this guard once
   required of the wait, and counted present even as `reserve=None` (the
   review's TQ-08), is gone.
3. cassini/slots.py imports only the standard library: `cassini run` pipes
   the file to `python3 -` on a box that may have no cassini installed, so
   an import of cassini there fails every reservation, and every run goes
   ahead unreserved.
4. cassini-2i57.22: every run slot is acquired against a stated limit
   (`slots.acquire(..., limit=...)`, None for the box's cap), and every
   launch handed a reservation's run id (`launch(..., run_id=...)`) is
   handed the machine limit that reservation was admitted against
   (`machine_max_runs=`). Without them a placed run whose reservation
   expired, or was never taken, starts beside another run past its
   machine's limit.
5. cassini-2i57.10: only cassini/boxslots.py reads the script it pipes
   (`slots.__file__`). Its verbs take the machine as a parameter; a second
   transport is where a verb that reads the process's REMOTE_TEST_HOST, or a
   script piped short, comes back.

The behavior is pinned by tests/test_fleet_slot_reservations.py through
`cassini run`, the supervisor, and the script itself. AST, not regex: no
spelling slips past it.
"""

from __future__ import annotations

import ast
import sys

from tests.package_scan import PKG, modules, rel

# (callee, the keywords it must pass): a call by attribute (`slots.acquire`)
# or by bare name (`acquire`), wherever it is made.
_MUST_PASS = {"acquire": ("reservation", "limit")}

# (callee, (a keyword, the keyword that must come with it)): a launch handed
# a reservation's run id is handed the limit that reservation was admitted
# against (cassini-2i57.22).
_TOGETHER = {"launch": ("run_id", "machine_max_runs")}

# The one module that pipes the slot script to a box (cassini-2i57.10).
_TRANSPORT = "runtime.py"

# The calls that define, rather than make, the guarded ones.
_DEFINED_IN = {"acquire": "slots.py", "launch": "lifecycle.py"}


def _calls(source: str) -> list[tuple[int, str, str]]:
    """(line, callee, the keyword it lacks) for each guarded call that does
    not pass a keyword it must. A `**kwargs` spread may carry it, so it
    counts as passing."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        if name not in _MUST_PASS and name not in _TOGETHER:
            continue
        if (
            isinstance(func, ast.Attribute)
            and name == "acquire"
            and not (isinstance(func.value, ast.Name) and func.value.id == "slots")
        ):
            continue  # a lock's .acquire(), not the run-slot semaphore
        passed = {k.arg for k in node.keywords}
        if None in passed:
            continue
        required = _MUST_PASS.get(name, ())
        if name in _TOGETHER and _TOGETHER[name][0] in passed:
            required = (*required, _TOGETHER[name][1])
        found.extend((node.lineno, name, keyword) for keyword in required if keyword not in passed)
    return sorted(found)


def _non_stdlib_imports(source: str) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [("." * node.level) + (node.module or "")]
        else:
            continue
        for name in names:
            top = name.split(".")[0]
            if name.startswith(".") or top not in sys.stdlib_module_names:
                found.append((node.lineno, name))
    return found


def _sources():
    for path in modules():
        yield rel(path), path.read_text()


def test_every_run_slot_acquire_and_fleet_wait_takes_the_reservation():
    offenders = [
        f"{rel}:{line} {name}() without {keyword}="
        for rel, source in _sources()
        for line, name, keyword in _calls(source)
        if rel != _DEFINED_IN[name]
    ]
    assert not offenders, (
        "a run slot taken, or a run placed, without the box's reservation lets two runs take one slot "
        "and the box queue one (cassini-9rx5.43); a slot taken against no stated limit, or a reserved run "
        f"launched without its machine's, lets a run start past its machine's limit (cassini-2i57.22): {offenders}"
    )


def test_the_slot_script_imports_only_the_standard_library():
    offenders = _non_stdlib_imports((PKG / "slots.py").read_text())
    assert not offenders, (
        "cassini/slots.py runs on the box as `python3 -`, where cassini may not be installed; "
        f"it may import only the standard library: {offenders}"
    )


def test_the_guarded_calls_still_exist():
    """Not stale: the supervisor acquires its slot, and cassini run
    launches the run it reserved, each with its keywords."""
    made = {
        (rel, node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", ""))
        for rel, source in _sources()
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
    }
    assert ("supervisor.py", "acquire") in made
    assert ("main.py", "launch") in made


def test_the_guard_catches_a_slot_taken_or_a_run_placed_without_the_reservation():
    unreserved = """
def run(base, run_id):
    with slots.acquire(base, count=5, on_wait=narrate) as slot:
        return slot

def bare(base):
    with acquire(base, count=5):
        pass

def unlimited(base, run_id):
    with slots.acquire(base, count=5, reservation=run_id) as slot:
        return slot

def launch_reserved(run_id):
    return lifecycle.launch(kind=RUN, wid="w", run_id=run_id)
"""
    assert [(name, keyword) for _, name, keyword in _calls(unreserved)] == [
        ("acquire", "limit"),
        ("acquire", "reservation"),
        ("acquire", "limit"),
        ("acquire", "reservation"),
        ("acquire", "limit"),
        ("launch", "machine_max_runs"),
    ]
    assert _non_stdlib_imports("import os\nfrom cassini import runtime\nimport boto3\nfrom . import model\n") == [
        (2, "cassini"),
        (3, "boto3"),
        (4, "."),
    ]


def test_the_guard_passes_reserved_calls_and_other_locks():
    reserved = """
def run(base, run_id, lock, limit):
    with slots.acquire(base, count=5, reservation=run_id, limit=limit) as slot:
        lock.acquire()
        threading.Lock().acquire(timeout=1)
        return slot

def start(run_id, placement, **kw):
    lifecycle.launch(kind=RUN, wid="w", run_id=run_id, machine_max_runs=placement.max_runs)
    lifecycle.launch(kind=TEST, wid="w")
    return lifecycle.launch(run_id=run_id, **kw)
"""
    assert _calls(reserved) == []
    assert _non_stdlib_imports("import fcntl\nimport os.path\nfrom collections.abc import Callable\n") == []


def _reads_the_script(source: str) -> list[int]:
    """Lines that read the slot script's path, `slots.__file__`."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and node.attr == "__file__"
        and isinstance(node.value, ast.Name)
        and node.value.id == "slots"
    )


def test_only_the_transport_pipes_the_slot_script():
    offenders = [
        f"{rel}:{line}" for rel, source in _sources() if rel != _TRANSPORT for line in _reads_the_script(source)
    ]
    assert not offenders, (
        f"{offenders} read cassini/slots.py's own path: the slot script reaches a box through "
        "cassini/boxslots.py alone, whose verbs name the machine they ask (cassini-2i57.10)."
    )
    assert _reads_the_script((PKG / _TRANSPORT).read_text()), "runtime.py no longer pipes the slot script"


def test_the_transport_guard_catches_a_second_pipe_and_passes_other_paths():
    second = """
from pathlib import Path
from cassini import slots

def _box_slots(*args):
    return run_remote("python3 - " + " ".join(args), input=Path(slots.__file__).read_text(), pin_docker=False)

def other():
    return Path(__file__).parent, profile.__file__
"""
    assert _reads_the_script(second) == [6]
