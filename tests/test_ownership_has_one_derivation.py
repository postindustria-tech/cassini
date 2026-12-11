"""STRUCTURAL GUARD for cassini-fudf's disease, scanning the whole tree.

The epic's finding was that cassini answered "which containers belong to this
run" with a DIFFERENT ad hoc heuristic in every command that needed it, and that
each heuristic covered a different part of the real population -- so fixing one
kept exposing the next. A fix confined to the sites a review happened to cite
would leave the pattern alive at the sites it did not, and the next PR would
re-open the family.

So this guards the SHAPE, not the sites. Each test names one private signal the
scan actually found in this codebase, and fails if any of them returns anywhere
under cassini/ -- including in a file that does not exist yet.

Allowlists here may only SHRINK. If one of these fires on new code, the answer
is to route that code through model.wid_from_workdir / model.kind_from_workdir /
lifecycle.containers_for, not to add a name to a set.
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

from tests.package_scan import PKG, modules, rel

PY_FILES = modules()

# cassini-mbsr: the label key must be BOUNDED by a quote (the plain
# `"cassini.role"` shape) OR `=` on EITHER side -- Docker's own `--filter
# label=KEY=VALUE` shape, e.g. `'label=cassini.role=supervisor'`, has neither
# a leading NOR a trailing quote: `label=` precedes the key and `=VALUE`
# follows it. The old pattern required a literal quote on both sides, which
# is why it missed this shape on both ends, not just the trailing one.
_CASSINI_LABEL_LITERAL_RE = r'[\'"=]cassini\.(owner|wid|role|kind|run-id|workdir)(?=[\'"=])'
# The pre-fix pattern, kept ONLY so the regex-slip meta-test below can prove
# it really did miss the docker --filter shape -- never used for the real scan.
_OLD_CASSINI_LABEL_LITERAL_RE = r'[\'"]cassini\.(owner|wid|role|kind|run-id|workdir)[\'"]'


def _code_lines(path: pathlib.Path) -> list[tuple[int, str]]:
    """Source lines with comments and docstrings removed.

    A comment SAYING what the old bug was is not the bug -- several of the fixes
    deliberately leave one behind, and a text grep that cannot tell the
    difference would force those comments to be deleted, which is the opposite
    of what is wanted.
    """
    src = path.read_text()
    tree = ast.parse(src)
    doc_ranges: list[range] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    doc_ranges.append(range(body[0].lineno, (body[0].end_lineno or body[0].lineno) + 1))
    out = []
    for i, line in enumerate(src.splitlines(), start=1):
        if any(i in r for r in doc_ranges):
            continue
        code = line.split("#", 1)[0]
        if code.strip():
            out.append((i, code))
    return out


def _hits(pattern: str, *, skip: set[str] = frozenset()) -> list[str]:
    rx = re.compile(pattern)
    found = []
    for path in PY_FILES:
        if rel(path) in skip:
            continue
        for lineno, code in _code_lines(path):
            if rx.search(code):
                found.append(f"{path.relative_to(PKG.parent)}:{lineno}: {code.strip()}")
    return found


class TestIdentityIsNeverParsedOutOfAContainerName:
    """_compose_candidates (now state.compose_candidates) derived the LIVE SUPERVISOR set with
    `n.split("-supervisor-")[0]`, and that set is what tells
    reaper.orphaned_stacks which stacks still have an owner. A rename at the one
    site that builds the name would have made every stack look orphaned and
    condemned it. Readable names are fine; reading identity back out of one is
    the disease.
    """

    def test_no_module_splits_a_container_name_to_get_a_wid(self):
        hits = _hits(r'split\(\s*[\'"]-(supervisor|slice|pg|net)-?')
        assert not hits, "identity parsed out of a container name again:\n" + "\n".join(hits)

    def test_no_module_strips_a_container_name_prefix_to_get_a_wid(self):
        hits = _hits(r'removeprefix\(\s*f?[\'"]\{?wid|removesuffix\(\s*[\'"]-(supervisor|tests|slice)')
        assert not hits, "identity derived from a container name again:\n" + "\n".join(hits)


class TestTheMirrorRootsAreSpelledOnce:
    """Ten names for two paths is what made a single-root reader structurally
    blind to every slice."""

    def test_only_model_py_contains_the_root_literals(self):
        hits = _hits(r'[\'"]/srv/sa-(runs|tests)[\'"]', skip={"model.py"})
        assert not hits, "a module re-spelled a mirror root instead of importing it:\n" + "\n".join(hits)

    def test_only_model_py_contains_the_compose_label_literals(self):
        hits = _hits(r'[\'"]com\.docker\.compose\.[a-z_.]+[\'"]', skip={"model.py"})
        assert not hits, "a module re-spelled a compose label key instead of importing it:\n" + "\n".join(hits)

    def test_only_labels_py_contains_the_cassini_label_literals(self):
        hits = _hits(_CASSINI_LABEL_LITERAL_RE, skip={"labels.py"})
        assert not hits, "a module re-spelled a cassini label key instead of importing it:\n" + "\n".join(hits)


class TestTheLabelLiteralGuardCatchesTheDockerFilterShape:
    """cassini-mbsr. state.py hardcoded `label=cassini.role=supervisor` --
    Docker's own `--filter label=KEY=VALUE` shape -- four times, and
    TestTheMirrorRootsAreSpelledOnce's own guard above never caught it: the
    OLD pattern required a literal quote immediately BEFORE and AFTER the
    label key, and this shape has neither -- `label=` precedes the key
    instead of a quote, and `=supervisor` follows it instead of one. The
    regex-slip case this class pins.
    """

    def test_the_old_pattern_would_have_missed_the_docker_filter_shape(self):
        """Pinning the bug, not just the fix: the narrow pattern this guard
        used to run genuinely does not see 'label=KEY=VALUE'."""
        offender = "'label=cassini.role=supervisor'"
        assert not re.search(_OLD_CASSINI_LABEL_LITERAL_RE, offender), (
            "the pre-fix pattern now matches the docker --filter shape -- this test's own premise "
            "is stale, update it rather than deleting it"
        )

    def test_the_widened_pattern_catches_the_docker_filter_shape(self):
        offender = "'label=cassini.role=supervisor'"
        assert re.search(_CASSINI_LABEL_LITERAL_RE, offender), (
            "the widened guard still misses Docker's own --filter label=KEY=VALUE shape"
        )

    def test_the_widened_pattern_still_catches_the_plain_quoted_form(self):
        """Non-regression: the shape the guard already caught must still be caught."""
        offender = '"cassini.role"'
        assert re.search(_CASSINI_LABEL_LITERAL_RE, offender)

    def test_the_widened_pattern_does_not_false_positive_on_an_unrelated_suffix(self):
        """A key that merely STARTS with one of the tracked names but continues
        into something else (neither a quote nor '=') must not be flagged."""
        safe = '"cassini.role_extra"'
        assert not re.search(_CASSINI_LABEL_LITERAL_RE, safe)


class TestOnlyOneRuleInvertsAWorkdir:
    """`<root>/<wid>` has exactly one inverse, and it knows BOTH roots. Every
    hand-rolled prefix test was single-root and therefore blind to slices."""

    def test_no_module_prefix_tests_a_workdir_by_hand(self):
        hits = _hits(r'startswith\(\s*f?[\'"]\{?(RUN_ROOT|RUN_BASE|SLICE_ROOT|SLICE_BASE)')
        assert not hits, (
            "a workdir was resolved by a hand-rolled root prefix test instead of "
            "model.wid_from_workdir (which knows BOTH roots):\n" + "\n".join(hits)
        )

    def test_the_inverse_exists_and_answers_for_both_roots(self):
        """The guard above is only meaningful if the thing it redirects to works."""
        from cassini import model

        assert model.wid_from_workdir(f"{model.RUN_ROOT}/sa-abc/x") == "sa-abc"
        assert model.wid_from_workdir(f"{model.SLICE_ROOT}/sa-abc") == "sa-abc"
        assert model.wid_from_workdir("/tmp/not-ours/sa-abc") is None


class TestOnlyTheCanonicalLookupExpandsAComposeProject:
    """A compose project NAME is not cassini's to own -- scripts/test-stack.sh
    exports `adcp-test-$$`, a PID from the supervisor's own namespace, so two
    concurrent runs can collide on one name. Expanding a project into containers
    is therefore only safe when the workdir bounds it, which is what
    lifecycle.containers_for does and what model.Reach records per member.
    """

    def test_a_bare_project_expansion_is_either_bounded_or_marked_unremovable(self):
        """A `--filter label=<COMPOSE_PROJECT>=` is allowed in exactly two shapes:

        bounded  -- a COMPOSE_WORKDIR term on the same query, so the project only
                    FINDS candidates and the workdir authorises them; or
        marked   -- the results are tagged Reach.PROJECT_ONLY, which
                    Member.removable excludes, so they are reported and never
                    destroyed (or it is the network/volume branch, which acts
                    only where a bounded container already resolved: `earned`).

        What must never appear is a bare project expansion whose ids flow into a
        removal. That is how killing worktree A could destroy worktree B's stack
        when both landed on `adcp-test-30` -- a PID from the supervisor's own
        namespace, which two of the box's five concurrent runs can share.
        """
        offenders = []
        for path in PY_FILES:
            code = "".join(c for _, c in _code_lines(path))
            for m in re.finditer(r"COMPOSE_PROJECT\}=\{", code):
                window = code[max(0, m.start() - 600) : m.start() + 600]
                if not any(k in window for k in ("COMPOSE_WORKDIR", "PROJECT_ONLY", "earned")):
                    offenders.append(
                        f"{rel(path)}: a compose project is expanded with no workdir bound, "
                        f"no PROJECT_ONLY marking, and no earned-workdir gate"
                    )
        assert not offenders, "\n".join(offenders)


class TestNoSecondDefinitionOfLiveness:
    """state.is_live's own docstring is the argument: 'Every consumer imports
    this one. That is the whole point: the previous four could not import each
    other, so they were kept in step by hand, and they were not.'"""

    KNOWN = {
        "is_live",  # state.py -- THE definition
        "is_running",  # model.RunState -- work-or-supervisor, is_live's basis
        "is_running_work",  # model.Observation -- the per-container predicate
        "has_running_supervisor",  # model.Attribution projection
        "has_running_work",  # model.Attribution projection
        "occupies_box",  # model.Attribution projection
        "is_live_cmd",  # main.py -- the CLI surface, which DELEGATES to state.is_live
    }

    def test_no_new_liveness_predicate_appeared(self):
        found = set()
        for path in PY_FILES:
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    n = node.name
                    if re.fullmatch(r"(is|has)_(live|running|busy|active|occupied).*|.*_is_live", n):
                        found.add(n)
        extra = found - self.KNOWN
        assert not extra, (
            f"new liveness predicate(s) {sorted(extra)} -- there are three named projections over "
            f"model.Attribution and one state.is_live. A fifth answer is how this bug family started."
        )


@pytest.mark.parametrize("name", ["containers_for", "wid_from_workdir", "kind_from_workdir"])
def test_the_canonical_primitives_still_exist(name):
    """The guards above redirect callers to these. If one is renamed away, the
    guards would start passing for the wrong reason."""
    from cassini import lifecycle, model, state

    assert hasattr(lifecycle, name) or hasattr(model, name) or hasattr(state, name), (
        f"{name} is gone; the guards above now protect nothing"
    )
