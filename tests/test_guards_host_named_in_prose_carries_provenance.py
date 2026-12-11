"""cassini-dche, widened by cassini-sh0c: a line that NAMES an env-overridable
ADDRESSING FACT in prose must say where that value came from.

Two such facts exist, and the guard is parameterised over both (`_FACTS`)
rather than hardcoded to the first:

    host()      the BOX   overridden by REMOTE_TEST_HOST   cassini-dche
    run_base()  the ROOT  overridden by REMOTE_TEST_BASE   cassini-sh0c

The root's blast radius is genuinely smaller -- a wrong base yields a clean "no
run found" rather than someone else's plausible numbers -- which is why it was
not covered preemptively. It is the same defect in kind, and the whole reason
this guard is now written per-FACT is so the third one costs a tuple entry.

## The disease

`runtime.host()` returns `worker-vm` both when a caller asked for it and
when nothing set `REMOTE_TEST_HOST` at all. Every surface that printed that
value into a sentence — the `cassini test` banner, the `cassini run` banner,
the `status`/`fetch` header — therefore produced a true statement that could
not be distinguished from the same statement about a box nobody chose. An
agent ran `REMOTE_TEST_HOST=worker-a-vm cassini test unit`, its environment
never reached the process, and it read a completely ordinary report about
another machine's copy of another worktree.

`main.host_phrase()` is the cure: it renders the host WITH its provenance
(`'worker-a-vm' (from REMOTE_TEST_HOST)` / `'worker-vm' (default —
REMOTE_TEST_HOST unset)`). This guard is what stops the next prose line from
going back to the bare value.

## What counts as an offence

A `note(...)`/`print(...)` call whose f-string interpolates `host()` (or a
local directly assigned from it) in a PROSE position, without also calling
`host_phrase()` in the same call.

"Prose position" is the complement of the ADDRESS shape `f"{host()}:{path}"`
that tests/test_guards_sync_transport_verified_daemon.py already reasons
about, and it is exempt here for a positive reason, not by omission: a
`worker-vm:/srv/sa-tests/sa-1de88128` address exists to be COPIED into an
rsync or ssh command, and prose spliced into it would break the paste. Those
lines keep their provenance on a line of their own, beside them.

Also not an offence, and deliberately: `print(host())` in `cassini host`.
That command's stdout is a machine-readable single value —
bin/salesagent-remote-run does `HOST="$(cassini host)"` and
tests/test_wrapper_behaviour.py pins `output.strip() == runtime.host()` — so
it is not prose at all, and there is no f-string for this scan to see.

## What this guard canNOT catch

An output surface that names NO host or root at all (`cassini logs`'s header
before this bead; `cassini stats`/`top`, which still print the box's cores, load
and disk without ever saying which box). An absent line has no AST node. That
gap is real and is recorded on cassini-dche as a follow-up; nothing structural
can close it -- it is precisely why cassini-sh0c's own missing `base` lines had
to be found by reading, not by this guard failing.

## Why AST rather than a text scan

Same reason the sibling guards give: this file's own docstring above quotes
the offending shape several times, and a text scan would grade its own
explanation as an offender. `ast.walk` never sees a comment, and sees a
docstring only as a `Constant` it never re-parses. Being shape-based rather
than regex-based, the positive/negative meta-tests below suffice on their own
-- there is no regex for a "would-be-missed variant" to slip past -- but the
one genuine INDIRECTION (reading the host into a local first) is meta-tested
anyway, because that one is a shape, not a spelling.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# (filename, function name) -> why a prose mention of the host may stand there
# with no provenance beside it.
#
# EMPTY, and that is the point: every prose surface that names the box now
# renders it through `host_phrase()`. Adding an entry is a decision -- it must
# say why, and it means one more place an agent can read a box name without
# learning whether anyone chose it.
ALLOWLIST: dict[tuple[str, str], str] = {}

_OUTPUT_CALLS = {"note", "print"}


class _Fact:
    """One env-overridable ADDRESSING fact, and how to tell prose from address.

    Parameterised rather than hardcoded to the host (cassini-sh0c). The disease
    is not "a bare host()" -- it is "a value whose origin an override decides,
    printed with no origin beside it", and cassini has two of them:

        host()      the BOX      overridden by REMOTE_TEST_HOST (cassini-dche)
        run_base()  the ROOT     overridden by REMOTE_TEST_BASE (cassini-sh0c)

    `sep` is the character that begins the ADDRESS position for this fact --
    `f"{host()}:{path}"` for the box, `f"{run_base()}/{wid}"` for the root.
    Address positions are exempt for the positive reason the module docstring
    gives: those strings exist to be pasted into an rsync/ssh command, and prose
    spliced into one would break the paste. They keep their provenance on a line
    of their own.
    """

    def __init__(self, call: str, module: str, phrase: str, sep: str) -> None:
        self.call = call
        self.module = module
        self.phrase = phrase
        self.sep = sep


_FACTS = (
    _Fact(call="host", module="runtime", phrase="host_phrase", sep=":"),
    _Fact(call="run_base", module="main", phrase="base_phrase", sep="/"),
)


def _is_fact_call(node: ast.AST, fact: _Fact) -> bool:
    """A real, argument-less `host()` / `runtime.host()` (or `run_base()` /
    `main.run_base()`) Call -- never a string that merely contains the word."""
    if not (isinstance(node, ast.Call) and not node.args and not node.keywords):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == fact.call
    if isinstance(func, ast.Attribute):
        return func.attr == fact.call and isinstance(func.value, ast.Name) and func.value.id == fact.module
    return False


def _calls_phrase(node: ast.AST, fact: _Fact) -> bool:
    """`host_phrase()` / `main.host_phrase()` (or the base equivalent) anywhere
    inside `node`."""
    for n in ast.walk(node):
        if not isinstance(n, ast.Call):
            continue
        func = n.func
        if isinstance(func, ast.Name) and func.id == fact.phrase:
            return True
        if isinstance(func, ast.Attribute) and func.attr == fact.phrase:
            return True
    return False


def _aliases(node: ast.AST, fact: _Fact) -> set[str]:
    """Locals directly assigned a `host()`/`run_base()` call in `node`'s body.

    `resolved = host()` then `note(f"on {resolved}")` is the SAME prose
    mention as the inline form, and a regression that reads the value into a
    variable first must not slip the guard purely by that indirection -- the
    same reasoning (and the same shape) as
    test_guards_sync_transport_verified_daemon.py's own alias tracking.
    """
    aliases = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Assign) and _is_fact_call(n.value, fact):
            for target in n.targets:
                if isinstance(target, ast.Name):
                    aliases.add(target.id)
    return aliases


def _references(expr: ast.AST, fact: _Fact, aliases: set[str]) -> bool:
    if _is_fact_call(expr, fact):
        return True
    return isinstance(expr, ast.Name) and expr.id in aliases


def _names_it_in_prose(joined: ast.JoinedStr, fact: _Fact, aliases: set[str]) -> bool:
    """True when the f-string interpolates the fact somewhere OTHER than its
    own destination-address position."""
    values = joined.values
    for i, value in enumerate(values):
        if not (isinstance(value, ast.FormattedValue) and _references(value.value, fact, aliases)):
            continue
        following = values[i + 1] if i + 1 < len(values) else None
        is_address = (
            isinstance(following, ast.Constant)
            and isinstance(following.value, str)
            and following.value.startswith(fact.sep)
        )
        if not is_address:
            return True
    return False


def _is_output_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in _OUTPUT_CALLS
    return isinstance(func, ast.Attribute) and func.attr in _OUTPUT_CALLS


def offending_functions(source: str, filename: str = "<source>") -> list[str]:
    """Every function in `source` printing an overridable addressing fact in
    prose with no provenance in the same call, and not named in `ALLOWLIST`."""
    tree = ast.parse(source, filename=filename)
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if (filename, node.name) in ALLOWLIST:
            continue
        for fact in _FACTS:
            aliases = _aliases(node, fact)
            hit = False
            for call in ast.walk(node):
                if not _is_output_call(call) or _calls_phrase(call, fact):
                    continue
                if any(
                    isinstance(arg, ast.JoinedStr) and _names_it_in_prose(arg, fact, aliases) for arg in ast.walk(call)
                ):
                    # The offender string keeps EXACTLY the shape cassini-dche's
                    # meta-tests already pin -- widening which facts are scanned
                    # must not silently reword what a failure looks like. The
                    # line number names the site; the assertion message below
                    # names both facts a site could be offending on.
                    offenders.append(f"{filename}:{call.lineno}: {node.name}()")
                    hit = True
                    break
            if hit:
                break
    return offenders


def package_offenders(root: Path = PKG) -> list[str]:
    offenders: list[str] = []
    for path in modules(root):
        offenders += offending_functions(path.read_text(), filename=rel(path, root))
    return offenders


def test_no_output_line_names_an_overridable_address_without_saying_where_it_came_from():
    offenders = package_offenders()
    assert offenders == [], (
        f"{offenders}\n\nA note()/print() line that names the box (or the run ROOT) in prose must "
        f"render it through main.host_phrase()/main.base_phrase(), not a bare runtime.host()/"
        f"run_base() -- cassini-dche, generalised by cassini-sh0c. A bare value reads identically "
        f"whether the caller asked for it or nothing set REMOTE_TEST_HOST/REMOTE_TEST_BASE, which "
        f"is how an agent came to read another worktree's numbers as its own. Destination "
        f"addresses (f'{{host()}}:{{path}}', f'{{run_base()}}/{{wid}}') are exempt and keep their "
        f"provenance on a line of their own."
    )


def test_the_allowlist_only_shrinks():
    assert len(ALLOWLIST) == 0, (
        f"the allowlist is empty by construction and must stay that way unless a genuinely "
        f"machine-readable output surface appears: {ALLOWLIST}"
    )


class TestTheGuardItselfIsSound:
    def test_a_bare_host_in_prose_is_caught(self):
        source = """
def test():
    note(f" BOX RUN -- {suite} slice on '{host()}', NOT this Mac.")
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py:3: test()"]

    def test_a_bare_host_in_fleet_prose_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        source = "def test():\n    note(f\"slice on '{host()}', NOT this Mac.\")\n"

        assert package_offenders(plant(tmp_path, {"fleet/cli.py": source})) == ["fleet/cli.py:2: test()"]

    def test_the_qualified_form_is_caught_too(self):
        source = """
def status():
    print(f"reading {runtime.host()} now")
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py:3: status()"]

    def test_reading_the_host_into_a_local_first_does_not_slip_it(self):
        """The one real indirection: same prose mention, one assignment away."""
        source = """
def test():
    resolved = host()
    note(f" BOX RUN -- slice on '{resolved}', NOT this Mac.")
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py:4: test()"]

    def test_a_line_rendering_the_provenance_is_not_caught(self):
        source = """
def test():
    note(f" BOX RUN -- {suite} slice on {host_phrase()}, NOT this Mac.")
"""
        assert offending_functions(source, filename="fixed.py") == []

    def test_a_destination_address_is_not_caught(self):
        """`worker-vm:/srv/sa-tests/sa-1de88128` is meant to be pasted into
        an rsync/ssh command; prose inside it would break the paste."""
        source = """
def test():
    note(f"    remote   : {host()}:{dest}")
"""
        assert offending_functions(source, filename="fixed.py") == []

    def test_the_machine_readable_host_command_is_not_caught(self):
        """`cassini host` prints a value a shell substitutes, not a sentence."""
        source = """
def host_cmd():
    print(host())
"""
        assert offending_functions(source, filename="fixed.py") == []

    def test_prose_about_the_host_that_never_calls_it_is_not_caught(self):
        """A docstring or message merely containing the word, which is what a
        text scan would have flagged -- including this guard's own file."""
        source = '''
def unrelated():
    """host() is discussed here at length, and f"{host()}" appears as text."""
    note("could not reach the daemon on the box")
'''
        assert offending_functions(source, filename="fine.py") == []


class TestTheGuardCoversTheRunRootToo:
    """cassini-sh0c widened this guard from "a bare host" to "a bare
    env-overridable ADDRESSING fact". The root is the second one: `run_base()`
    is overridden by REMOTE_TEST_BASE and, until sh0c, appeared in no provenance
    line anywhere -- the identical shape the host had before cassini-dche."""

    def test_a_bare_run_base_in_prose_is_caught(self):
        source = """
def status():
    note(f"reading runs under {run_base()} on the box")
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py:3: status()"]

    def test_the_qualified_form_is_caught_too(self):
        source = """
def status():
    print(f"root is {main.run_base()} today")
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py:3: status()"]

    def test_reading_the_root_into_a_local_first_does_not_slip_it(self):
        source = """
def status():
    base = run_base()
    note(f"runs live under {base}")
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py:4: status()"]

    def test_a_line_rendering_the_base_provenance_is_not_caught(self):
        source = """
def status():
    note(f"base   : {base_phrase()}")
"""
        assert offending_functions(source, filename="fixed.py") == []

    def test_a_root_used_as_a_path_prefix_is_not_caught(self):
        """`/srv/sa-runs/sa-1de88128` is a PATH being built, not a sentence --
        the same exemption, for the same reason, that the host's
        `f"{host()}:{dest}"` address form gets. The separator differs because
        the address shape does: "/" joins a root to a wid, ":" joins a host to a
        path."""
        source = """
def status():
    note(f"    remote   : {host_phrase()} {run_base()}/{wid}")
"""
        assert offending_functions(source, filename="fixed.py") == []

    def test_the_machine_readable_run_base_command_is_not_caught(self):
        """`cassini run-base` prints a value a shell substitutes, not a
        sentence -- exactly the carve-out `cassini host` already has, and the
        reason it survives is the same: there is no f-string to see."""
        source = """
def run_base_cmd():
    print(run_base())
"""
        assert offending_functions(source, filename="fixed.py") == []

    def test_one_function_offending_on_both_facts_is_reported_once(self):
        """The scan is per-fact but the report is per-function, unchanged from
        before the widening -- a caller reading the failure gets one line per
        site, not one per fact it happens to name."""
        source = """
def status():
    note(f"box {host()} root {run_base()}")
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py:3: status()"]
