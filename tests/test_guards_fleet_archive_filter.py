"""Every tree copy names what it copies (cassini-9rx5.44), and every
results copy what it leaves out (cassini-9rx5.45).

`rsync_pull_tree` copies a whole directory unless it is given filter rules,
and the archive once called it with none: one `cassini fleet kill` moved 2.8
GB, uv's cache, each run's virtualenv, source and mypy cache, for 247 MB of
results. The behaviour is pinned by tests/test_fleet_archive_results.py;
this guard makes every call under cassini/ pass `filters=`, so a new copy
decides what it takes instead of inheriting "everything".

A results copy that passes no skips archives files a run's client already
pulled and recorded on the server; tests/test_fleet_archive_skips_pulled_runs.py
pins the behaviour, and the second guard below makes every `results_filter`
call pass the skips it was given.

AST, not text: a docstring may name the function without calling it.
"""

from __future__ import annotations

import ast

from tests.package_scan import modules, rel


def _offences(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name != "rsync_pull_tree":
            continue
        if any(keyword.arg is None for keyword in node.keywords):
            # rsync_pull_tree(**options): what it passes cannot be read here.
            found.append(f"{node.lineno}: rsync_pull_tree(**...)")
        elif "filters" not in {keyword.arg for keyword in node.keywords}:
            found.append(f"{node.lineno}: rsync_pull_tree(...) without filters=")
    return found


def test_every_tree_copy_names_what_it_copies():
    offenders = [f"{rel(path)}:{offence}" for path in modules() for offence in _offences(path.read_text())]
    assert not offenders, (
        "pass filters= naming what the copy takes, so caches, virtualenvs and source stay on the server:\n  "
        + "\n  ".join(offenders)
    )


def test_the_guard_scans_the_archive():
    """Not vacuous: the archive calls rsync_pull_tree."""
    callers = {rel(path) for path in modules() if "rsync_pull_tree(" in path.read_text()}
    assert "fleet/archive.py" in callers


def test_the_guard_catches_a_copy_without_filters():
    """Positive: the archive's call before cassini-9rx5.44, under a plain
    and a qualified name, and one that hides its options."""
    old = (
        "sync.rsync_pull_tree(alias, remote, local, remote_sudo=True)\n"
        "rsync_pull_tree(alias, remote, local)\n"
        "sync.rsync_pull_tree(alias, remote, local, **options)\n"
    )
    assert _offences(old) == [
        "1: rsync_pull_tree(...) without filters=",
        "2: rsync_pull_tree(...) without filters=",
        "3: rsync_pull_tree(**...)",
    ]


def test_the_guard_passes_a_copy_with_filters_and_ignores_a_mention():
    """Negative: a call that names its filters, the definition itself, a
    reference that is not a call, and the name in text."""
    fine = (
        "sync.rsync_pull_tree(alias, remote, local, remote_sudo=True, filters=results_filter(skips))\n"
        "def rsync_pull_tree(host, remote_dir, local_dir, *, filters=()):\n    pass\n"
        "pull = sync.rsync_pull_tree\n"
        "'rsync_pull_tree(alias, remote, local)'\n"
    )
    assert _offences(fine) == []


def _skipless(source: str) -> list[str]:
    """`results_filter` calls that pass nothing for the pulled runs' skips."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name == "results_filter" and not node.args and not node.keywords:
            found.append(f"{node.lineno}: results_filter() without skips")
    return found


def test_every_results_copy_names_what_it_leaves_out():
    offenders = [f"{rel(path)}:{offence}" for path in modules() for offence in _skipless(path.read_text())]
    assert not offenders, (
        "pass the pulled runs' skips (archive.pulled_skips), so a run's client's files stay out:\n  "
        + "\n  ".join(offenders)
    )


def test_the_skips_guard_catches_a_results_copy_without_skips():
    """Positive: the archive's call before cassini-9rx5.45, plain and
    qualified."""
    old = "filters = results_filter()\nfilters = archive.results_filter()\n"
    assert _skipless(old) == ["1: results_filter() without skips", "2: results_filter() without skips"]


def test_the_skips_guard_passes_a_copy_with_skips_and_ignores_a_mention():
    """Negative: positional and keyword skips, the definition, a reference,
    and the name in text."""
    fine = (
        "filters = results_filter(pulled_skips(local))\n"
        "filters = archive.results_filter(skip=())\n"
        "def results_filter(skip):\n    pass\n"
        "make = archive.results_filter\n"
        "'results_filter()'\n"
    )
    assert _skipless(fine) == []
