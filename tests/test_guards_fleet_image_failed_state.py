"""Every CloudImage the fleet builds says whether it failed (cassini-9rx5.20).

CloudImage once carried `ready` alone, so a snapshot the provider gave up
writing read as one still being written, and reconcile kept the dead
server it was taken from billing until retention removed the snapshot.
`failed` defaults to False, which is exactly that old reading, so an
adapter that never sets it compiles, passes its own tests, and brings the
bug back. The behaviour is pinned by tests/test_fleet_snapshot.py and the
adapter tests; this guard makes every construction under cassini/ name
`ready`, `failed` and `writing`, so each state is decided, never defaulted.
`writing` joined them with cassini-2i57.27's review: it once read as
"neither ready nor failed", so a disabled AMI aged out as one still being
written and was deleted; an adapter that left it to its default would make
an image being written never age out instead.

AST, not text: a docstring may name the class without building one.
"""

from __future__ import annotations

import ast
import pathlib

from tests.package_scan import PKG, modules, plant, rel

_STATES = frozenset({"ready", "failed"})
# What every construction names: the two states above, and whether the
# provider is still writing it (cassini-2i57.27).
_FIELDS = _STATES | {"writing"}


def _offences(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name != "CloudImage":
            continue
        if any(keyword.arg is None for keyword in node.keywords):
            # CloudImage(**fields): what it sets cannot be read here.
            found.append(f"{node.lineno}: CloudImage(**...)")
            continue
        missing = _FIELDS - {keyword.arg for keyword in node.keywords}
        if missing:
            found.append(f"{node.lineno}: CloudImage(...) without {', '.join(sorted(missing))}=")
    return found


def test_every_cloud_image_names_whether_it_is_ready_and_whether_it_failed():
    offenders = [f"{rel(path)}:{offence}" for path in modules() for offence in _offences(path.read_text())]
    assert not offenders, (
        "pass ready=, failed= and writing= from the provider's own state, so a failed image is never read "
        "as one still being written, nor one in another state as being written:\n  " + "\n  ".join(offenders)
    )


def test_the_guard_scans_the_adapters_that_build_images():
    """The guard is not vacuous: the adapters and the fake build CloudImages."""
    builders = {rel(path) for path in modules() if "CloudImage(" in path.read_text() and rel(path) != "fleet/ports.py"}
    assert {"fleet/aws.py", "fleet/hetzner.py", "fleet/fake.py"} <= builders


def test_the_guard_catches_an_image_that_leaves_failed_to_its_default():
    """Positive: the form every adapter had before cassini-9rx5.20, under a
    plain and a qualified name, one that hides its fields, and the form
    every adapter had before cassini-2i57.27's review, without writing=."""
    old = (
        "CloudImage(id='1', description='', created_at=now, ready=status == 'available', writing=w)\n"
        "ports.CloudImage(id='1', description='', created_at=now, failed=False, writing=w)\n"
        "CloudImage(**fields)\n"
        "CloudImage(id='1', description='', created_at=now, ready=r, failed=f)\n"
    )
    assert _offences(old) == [
        "1: CloudImage(...) without failed=",
        "2: CloudImage(...) without ready=",
        "3: CloudImage(**...)",
        "4: CloudImage(...) without writing=",
    ]


def test_the_guard_passes_an_image_that_names_both():
    """Negative: all three named, and a call that is not a CloudImage."""
    new = (
        "CloudImage(id='1', description='', created_at=now, ready=ready, failed=failed and not ready, writing=w)\n"
        "Image(id=1)\n"
        "describe(CloudImage)\n"
    )
    assert _offences(new) == []


# --- every reader of `ready` decides `failed` too (cassini-9rx5.41) ----------------------
#
# Naming both at construction is half of it. A reader of `ready` alone
# misses an image the provider gave up writing: the bake's prune and its
# ready wait once did, so such an image was never deleted and was waited on
# to the timeout (tests/test_fleet_bake.py and tests/test_fleet_bake_aws.py
# pin both). A function under cassini/fleet that reads `.ready` reads
# `.failed` too, or says here why `ready` alone is its whole question.

# (module, innermost function) -> why reading `ready` alone is right there.
# A module is named by its path inside the package (cassini-2i57.2).
READY_ALONE = {
    ("fleet/policy.py", "newest_ready"): "picks the image a server boots, which is only ever a ready one",
    # The applied bake moved out of bake() into _carry_out (cassini-2i57.17).
    ("fleet/bake.py", "_carry_out"): "calls _Waiter.ready, which fails on `failed`, and deletes any image not ready",
    ("fleet/fake.py", "_resolve"): "the image a create boots, as hetzner.py resolves it: ready ones only",
    # _act's copy and snapshot moved into _preserve_then_delete when the delete
    # gate came to span the copy (cassini-2i57.9).
    ("fleet/reconcile.py", "_preserve_then_delete"): (
        "a snapshot just requested; the next tick's policy.snapshot_cover reads failed"
    ),
}


def _readers(source: str) -> dict[str | None, set[str]]:
    """Innermost function -> which of `ready` / `failed` it reads as an attribute."""
    found: dict[str | None, set[str]] = {}

    def visit(node: ast.AST, function: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Attribute) and child.attr in _STATES:
                found.setdefault(function, set()).add(child.attr)
            visit(child, function)

    visit(ast.parse(source), None)
    return found


def _ready_alone(root: pathlib.Path = PKG) -> set[tuple[str, str | None]]:
    """(module, function) for every function under fleet/, its subpackages
    included, that reads `ready` and not `failed`."""
    return {
        (rel(path, root), function)
        for path in modules(root / "fleet")
        for function, states in _readers(path.read_text()).items()
        if states == {"ready"}
    }


def test_every_fleet_reader_of_ready_also_decides_failed():
    offenders = sorted(_ready_alone() - set(READY_ALONE), key=str)
    assert not offenders, (
        "read `.failed` beside `.ready`, so an image the provider gave up on is neither waited on nor kept, "
        "or add the function to READY_ALONE with why `ready` alone answers it:\n  "
        + "\n  ".join(f"{module}:{function}" for module, function in offenders)
    )


def test_every_ready_alone_entry_still_reads_ready_alone():
    """The allowlist cannot outlive its reason."""
    stale = sorted(set(READY_ALONE) - _ready_alone(), key=str)
    assert not stale, f"READY_ALONE entries that no longer read `ready` alone: {stale}"


def test_the_reader_scan_flags_a_wait_that_reads_ready_alone():
    """Positive: the ready wait as it was before cassini-9rx5.41, and a
    prune filter in a nested function."""
    old = (
        "def ready(self, image):\n"
        "    while True:\n"
        "        if current.ready:\n"
        "            return current\n"
        "def plan():\n"
        "    def keep(i):\n"
        "        return i.ready and i.labels\n"
    )
    readers = _readers(old)
    assert readers["ready"] == {"ready"} and readers["keep"] == {"ready"}


def test_the_reader_scan_reads_every_level_of_the_fleet(tmp_path):
    """The scan reads fleet subpackages too (cassini-2i57.2), and names a
    module by its path inside the package, so READY_ALONE's `fleet/bake.py`
    entry does not cover a `fleet/aws/bake.py`."""
    wait = "def _carry_out(image):\n    if current.ready:\n        return current\n"
    root = plant(tmp_path, {"fleet/bake.py": wait, "fleet/aws/bake.py": wait, "bake.py": wait})

    assert _ready_alone(root) == {("fleet/bake.py", "_carry_out"), ("fleet/aws/bake.py", "_carry_out")}
    assert _ready_alone(root) - set(READY_ALONE) == {("fleet/aws/bake.py", "_carry_out")}


def test_the_reader_scan_passes_a_function_that_reads_both():
    """Negative: both read, a string that names them, and a call of
    something else called ready."""
    new = (
        "def ready(self, image):\n"
        "    if current.ready:\n"
        "        return current\n"
        "    if current.failed:\n"
        "        raise Failed('ready')\n"
        "def other():\n"
        "    ready(x)\n"
    )
    readers = _readers(new)
    assert readers["ready"] == {"ready", "failed"} and "other" not in readers
