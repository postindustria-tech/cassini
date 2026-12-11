"""Every `launch_mod.launch()`/`launch_mod.start_run()` call site names `box=`,
enforced structurally (cassini-ufe3).

Root cause this guards against: `cassini run`'s own launch() call carried NO
`box=` at all for a long time, so a repo's declared `[tool.cassini.env]`/
`[tool.cassini.db]`/`needs_db` never reached a full run -- only `cassini test`
(via `box_facts()`) ever exercised that path. The codebase-scan atom found a
SECOND call site with the exact same gap (`cassini start-run`'s own
`start_run_cmd()`), discovered only by reading every call site by hand.

Testing the CURRENT call sites individually is the wrong instrument for this:
a third full-run entry point, added later by someone who has never read this
file, is the one that matters. So the rule is structural -- an AST walk over
every `launch_mod.launch(...)`/`launch_mod.start_run(...)` call in main.py, not
a scan of main.py's PRESENT set of callers.

Not `box=None` specifically -- a caller may legitimately pass a real BoxFacts
or None (a repo with no profile, per box_facts_for_run()'s own contract).
What this guards is a call that never NAMES `box=` at all, the exact shape
of the original bug.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

MAIN_PY = Path(__file__).resolve().parent.parent / "cassini" / "main.py"

_TARGET_ATTRS = {"launch", "start_run"}


def _launch_calls_missing_box(source: str) -> list[int]:
    """Line numbers of `launch_mod.launch(...)`/`launch_mod.start_run(...)`
    calls in `source` that carry no `box=` keyword argument at all."""
    offenders = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr in _TARGET_ATTRS):
            continue
        if not (isinstance(func.value, ast.Name) and func.value.id == "launch_mod"):
            continue
        if not any(kw.arg == "box" for kw in node.keywords):
            offenders.append(node.lineno)
    return offenders


def test_every_full_run_launch_site_names_box():
    """The real file, today: every `launch_mod.launch()`/`launch_mod.start_run()`
    call in main.py carries a `box=` keyword -- `cassini test`'s (via
    box_facts()), `cassini run`'s and `cassini start-run`'s (both via
    box_facts_for_run()) alike."""
    offenders = _launch_calls_missing_box(MAIN_PY.read_text())
    assert not offenders, (
        f"cassini/main.py:{offenders} call launch_mod.launch()/start_run() with no box= at all -- "
        "a repo's own [tool.cassini.env]/needs_db facts cannot reach whatever this call launches "
        "(cassini-ufe3's own bug, reintroduced). Pass box=box_facts(...) or box=box_facts_for_run(...), "
        "even if the right answer for this call site happens to be box=None."
    )


def test_the_detector_actually_catches_a_missing_box_call():
    """Negative meta-test: a call site that forgets `box=` must be flagged --
    proving the AST walk above is a real detector, not a vacuously-passing
    scan of a file that already happens to be clean."""
    offending_source = textwrap.dedent(
        """
        from cassini import launch as launch_mod

        def some_new_full_run_entry_point():
            name = launch_mod.launch(
                kind=labels.Kind.RUN,
                wid=wid,
                worktree=worktree,
                branch=branch,
                base=base,
                workdir=workdir,
                suites=suites,
                command=command,
            )
            return name
        """
    )
    offenders = _launch_calls_missing_box(offending_source)
    assert offenders, "the detector failed to catch a launch_mod.launch() call with no box= at all"


def test_the_detector_does_not_flag_an_explicit_box_none():
    """Positive meta-test's inverse: `box=None` is a real, legitimate answer
    (box_facts_for_run() returns None for a repo with no profile) and must
    NOT be flagged -- only the absence of the keyword itself is the bug."""
    clean_source = textwrap.dedent(
        """
        from cassini import launch as launch_mod

        def some_full_run_entry_point():
            name = launch_mod.launch(
                kind=labels.Kind.RUN,
                wid=wid,
                command=command,
                box=box_facts_for_run(prof, suites),
            )
            return name
        """
    )
    assert not _launch_calls_missing_box(clean_source)
