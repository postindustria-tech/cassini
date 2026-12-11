"""A run slot is given out in one place, and the thing that holds it for a run is a reservation (cassini-2i57.3).

cassini-9rx5.43 found a slot judged free in two places, placement's snapshot
and the box, and runs queued. Its fix then judged a slot free twice more on
the box: `take_lease` for the reservation `cassini run` takes, and
`acquire()` for the supervisor, each with its own copy of the cap override,
the flock, the "another run's live reservation" test and the all-taken
error (review DRY-01). A change to either copy alone over-admits, which is
the bug the reservation exists to fix. And the one thing had two names:
"lease" in slots.py and the supervisor, "reservation" everywhere else
(CON-01), so a search for either word missed half of it.

The behaviour is pinned by tests/test_slots.py (one occupancy table through
both entries, two takes at once, the machine's limit) and
tests/test_fleet_slot_reservations.py (`cassini run`). What this pins is the
shape that keeps it one decision:

1. Exactly one function in cassini/slots.py both reads a reservation and
   judges it against a run: it calls `.blocks(...)`, or spells the same test
   out (a comparison of a `.run_id` together with `.expired(...)`). The
   reservation's own methods, which define the test, are not callers of it.
2. That function is called from exactly one function, the loop that counts
   the slots, so the limit is counted in one place too.
3. Both public entries, `reserve` and `acquire`, reach that loop.
4. The word "lease" (and "leased", "leases", "leasing") appears in no
   identifier, string or comment under cassini/.

AST for 1-3, words for 4: no spelling of a call slips past the first, and
every token of every file is read by the second.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

SLOTS = PKG / "slots.py"

# The class whose methods define the judgement itself.
_RECORD = "Reservation"

_LEASE = {"lease", "leased", "leases", "leasing"}


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    """Every function and method in the module by name, except the
    reservation record's own methods."""
    found: dict[str, ast.FunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == _RECORD:
            continue
        for inner in ast.walk(node):
            if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.setdefault(inner.name, inner)  # type: ignore[arg-type]
    return found


def _called(fn: ast.AST) -> set[str]:
    """The names a function calls, by bare name or by attribute."""
    names = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def _judges(fn: ast.AST) -> bool:
    """Whether `fn` judges a reservation against a run: calls `.blocks()`,
    or compares a `.run_id` and calls `.expired()` in one body."""
    calls = _called(fn)
    if "blocks" in calls:
        return True
    compares_run_id = any(
        isinstance(node, ast.Compare)
        and any(isinstance(side, ast.Attribute) and side.attr == "run_id" for side in [node.left, *node.comparators])
        for node in ast.walk(fn)
    )
    return compares_run_id and "expired" in calls


def _deciders(source: str) -> list[str]:
    """The functions that read a reservation and judge it against a run."""
    functions = _functions(ast.parse(source))
    return sorted(name for name, fn in functions.items() if _judges(fn) and "read_reservation" in _called(fn))


def _judging_elsewhere(source: str) -> list[str]:
    """Functions that judge a reservation without reading it themselves:
    a second judgement fed by another reader."""
    functions = _functions(ast.parse(source))
    return sorted(name for name, fn in functions.items() if _judges(fn) and "read_reservation" not in _called(fn))


def _callers(source: str, name: str) -> list[str]:
    functions = _functions(ast.parse(source))
    return sorted(caller for caller, fn in functions.items() if name in _called(fn) and caller != name)


def _reaches(source: str, entry: str, target: str) -> bool:
    """Whether `entry` calls `target`, directly or through the module's own
    functions."""
    functions = _functions(ast.parse(source))
    seen, todo = set(), [entry]
    while todo:
        name = todo.pop()
        if name == target:
            return True
        if name in seen or name not in functions:
            continue
        seen.add(name)
        todo.extend(_called(functions[name]))
    return False


def _words(text: str) -> list[tuple[int, str]]:
    """(line, word) for every word in `text`, identifiers split at `_` and
    at a lowercase-to-uppercase change, so `take_lease`, `LEASE_TTL_S`,
    `releaseLease` and `sa-lease-0` each yield their parts."""
    found = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for token in re.findall(r"[A-Za-z]+", line):
            for word in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", token):
                found.append((lineno, word.lower()))
    return found


def _lease_words(root: Path = PKG) -> list[str]:
    return [
        f"{rel(path, root)}:{lineno} {word}"
        for path in modules(root)
        for lineno, word in _words(path.read_text())
        if word in _LEASE
    ]


def test_one_function_in_slots_reads_a_reservation_and_judges_it():
    source = SLOTS.read_text()
    deciders = _deciders(source)
    assert len(deciders) == 1, (
        "a run slot is given out in one place: exactly one function in cassini/slots.py may read a "
        f"reservation and judge it against a run, and these do: {deciders} (cassini-2i57.3, DRY-01)"
    )
    assert _judging_elsewhere(source) == [], (
        f"{_judging_elsewhere(source)} judge a reservation another function read: a second admission"
    )


def test_the_judgement_is_made_in_one_loop_that_both_entries_reach():
    source = SLOTS.read_text()
    [decider] = _deciders(source)
    loops = _callers(source, decider)
    assert len(loops) == 1, f"{decider} is called from {loops}: the slots are counted in more than one place"
    [loop] = loops
    for entry in ("reserve", "acquire"):
        assert _reaches(source, entry, loop), f"slots.{entry} does not reach {loop}: it admits a run some other way"


def test_the_reservation_is_never_called_a_lease_under_the_package():
    offenders = _lease_words()
    assert not offenders, (
        "the slot reservation is a reservation in every identifier, string and comment (CON-01, cassini-2i57.3); "
        f"'lease' is the word a search for it would miss: {offenders}"
    )


# --- The guard's own cases --------------------------------------------------

_ONE_ADMISSION = """
class Reservation:
    def blocks(self, run_id, now):
        return self.run_id != run_id and not self.expired(now)

def read_reservation(base, index): ...

def _claim(base, index, run_id, now):
    held = read_reservation(base, index)
    if held is not None and held.blocks(run_id, now):
        return "taken"
    return held

def _admit(base, count, run_id, limit, now):
    return [_claim(base, i, run_id, now) for i in range(count)]

def reserve(base, run_id, count, limit, now):
    with _admission(base):
        return _admit(base, count, run_id, limit, now)

def acquire(base, count, reservation=None):
    return _hold(base, count, reservation)

def _hold(base, count, reservation):
    return _admit(base, count, reservation, count, 0)

def release(base, run_id):
    return [r for r in _reservations(base) if r.run_id == run_id]

def reap_reservations(base, now):
    return [r for r in _reservations(base) if r.expired(now)]
"""


def test_the_guard_passes_one_admission_and_the_readers_that_admit_nothing():
    assert _deciders(_ONE_ADMISSION) == ["_claim"]
    assert _judging_elsewhere(_ONE_ADMISSION) == []
    assert _callers(_ONE_ADMISSION, "_claim") == ["_admit"]
    assert _reaches(_ONE_ADMISSION, "reserve", "_admit") and _reaches(_ONE_ADMISSION, "acquire", "_admit")
    assert _words("release_slot released RELEASE please") == [
        (1, "release"),
        (1, "slot"),
        (1, "released"),
        (1, "release"),
        (1, "please"),
    ]


def test_the_guard_catches_a_second_admission_and_the_word_lease():
    # acquire() with its own loop spelling the judgement out: the shape before cassini-2i57.3.
    inlined = _ONE_ADMISSION.replace(
        "    return _hold(base, count, reservation)\n",
        "    for i in range(count):\n"
        "        held = read_reservation(base, i)\n"
        "        if held is not None and held.run_id != reservation and not held.expired(now()):\n"
        "            continue\n"
        "        return i\n",
    )
    assert _deciders(inlined) == ["_claim", "acquire"]

    # A second loop calling the one judgement: the limit counted twice.
    second_loop = _ONE_ADMISSION.replace(
        "    return _admit(base, count, reservation, count, 0)\n",
        "    return [_claim(base, i, reservation, 0) for i in range(count)]\n",
    )
    assert _callers(second_loop, "_claim") == ["_admit", "_hold"]
    assert not _reaches(second_loop, "acquire", "_admit")

    # A judgement fed by another reader.
    fed = _ONE_ADMISSION + "\ndef sneak(held, run_id, now):\n    return held.blocks(run_id, now)\n"
    assert _judging_elsewhere(fed) == ["sneak"]

    words = [word for _, word in _words("take_lease LEASE_TTL_S releaseLease 'sa-lease-0' # leased, leasing")]
    assert [word for word in words if word in _LEASE] == ["lease", "lease", "lease", "lease", "leased", "leasing"]


def test_the_word_scan_reads_subpackages(tmp_path):
    root = plant(tmp_path, {"slots.py": "RESERVATION_TTL_S = 900\n", "fleet/service.py": "# the box's lease\n"})
    assert _lease_words(root) == ["fleet/service.py:1 lease"]
