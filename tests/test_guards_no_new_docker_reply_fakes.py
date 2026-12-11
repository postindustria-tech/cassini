"""No new test replaces the docker transport; the ones that still do only shrink.

cassini-5zqh. A stand-in for `daemon._cli`, the one argv entry point left
since cassini-ry7g.5 deleted `runtime.docker_cli`, makes up Docker's replies, so a test built on one proves
agreement with its author's belief about Docker, not with Docker
(docs/architecture/test-strategy.md: "No test invents Docker's replies"). The
replacement exists: tests/engine_replay.py replays bytes a real daemon sent
to the real docker CLI, and tests/engine_scenarios.py records them.

The lint rule that would refuse these outright -- SLF001 with no exemption
for tests/ (docs/architecture/daemon-boundary.md) -- cannot be switched on
while the sites below remain, and the exemption also covers ~220 unrelated
private accesses. TID251 already refuses `daemon._cli` by attribute in every
test file but two (pyproject.toml, cassini-ry7g.5), so an assignment is
refused before this runs; `monkeypatch.setattr(daemon, "_cli", fake)` names
the seam as a string, which no lint rule reads. Until then this is the ratchet: a file may hold at most as
many transport replacements as it holds today, a file not listed may hold
none, and a ceiling above the current count must come down.

Counted by AST, not text, so a comment or docstring that names the pattern
is not a site: `<mod>._cli = ...` assignments and
`setattr(<mod>, "_cli", ...)` calls, for `<mod>` in
lifecycle, runtime, daemon, or any name a file imports one of them as.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parent
_MODULES = frozenset({"lifecycle", "runtime", "daemon"})
_SEAMS = frozenset({"_cli"})

# The count each file held when the ratchet was set (cassini-5zqh, after the
# slice-path and purge migrations). Lower an entry when a test moves onto a
# recording; delete it at zero.
CEILING: dict[str, int] = {
    "test_a_dead_slice_is_not_graded_by_the_previous_slices_report.py": 1,
    "test_image_digest_confirmation.py": 20,
    "test_kill_falls_through_when_scope_misses_live_work.py": 5,
    "test_kill_reaches_a_slices_work.py": 1,
    "test_lifecycle.py": 38,
    "test_logs_command.py": 1,
    "test_one_daemon_per_invocation.py": 1,
    "test_ownership_is_one_answer.py": 1,
    "test_srccache.py": 1,
    "test_supervisor.py": 8,
    "test_write_side_queries.py": 9,
}

# Not fakes. capture.passthrough() swaps both seams for a TEE that calls the
# real transport and keeps what the real daemon answered -- it is how
# qay8_write_side.json is recorded, not a source of made-up replies.
NOT_FAKES = frozenset({"capture.py"})


def _module_names(tree: ast.Module) -> frozenset[str]:
    """The names a file binds to lifecycle, runtime or daemon, aliases
    included: `from cassini import daemon as _daemon` replaces the same seam
    as `daemon`, and a count blind to the alias undercounts by exactly the
    sites that most need counting."""
    names = set(_MODULES)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "cassini":
            names.update(a.asname for a in node.names if a.name in _MODULES and a.asname)
        elif isinstance(node, ast.Import):
            names.update(a.asname for a in node.names if a.name.removeprefix("cassini.") in _MODULES and a.asname)
    return frozenset(names)


def _sites(source: str) -> int:
    count = 0
    tree = ast.parse(source)
    modules = _module_names(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr in _SEAMS
                    and isinstance(target.value, ast.Name)
                    and target.value.id in modules
                ):
                    count += 1
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if name == "setattr" and len(node.args) >= 2:
                owner, attr = node.args[0], node.args[1]
                if (
                    isinstance(owner, ast.Name)
                    and owner.id in modules
                    and isinstance(attr, ast.Constant)
                    and attr.value in _SEAMS
                ):
                    count += 1
    return count


def _counts() -> dict[str, int]:
    out = {}
    for path in sorted(TESTS.glob("*.py")):
        if path.name in NOT_FAKES or path.name == Path(__file__).name:
            continue
        n = _sites(path.read_text())
        if n:
            out[path.name] = n
    return out


def test_no_test_file_replaces_the_docker_transport_more_than_it_did():
    over = {name: (n, CEILING.get(name, 0)) for name, n in _counts().items() if n > CEILING.get(name, 0)}
    assert not over, (
        f"these files replace daemon._cli more often than the ratchet allows (count, ceiling): {over}. "
        "Replay a recording instead: tests/engine_replay.py, and record the scenario with "
        "`python tests/capture.py --scenario <name>` (tests/engine_scenarios.py)."
    )


def test_the_ceiling_only_shrinks():
    """A ceiling above today's count is debt already repaid; lower it so it
    cannot be spent again."""
    counts = _counts()
    stale = {name: (counts.get(name, 0), ceiling) for name, ceiling in CEILING.items() if counts.get(name, 0) < ceiling}
    assert not stale, f"lower these ceilings to the current count (count, ceiling): {stale}"


class TestTheGuardSeesWhatItClaims:
    """Meta-tests. AST-based, so the two shapes and their negatives are all
    there is to pin."""

    def test_positive_a_monkeypatched_seam_is_counted(self):
        assert _sites('monkeypatch.setattr(lifecycle, "_cli", fake)\n') == 1
        assert _sites('monkeypatch.setattr(daemon, "_cli", fake)\n') == 1

    def test_positive_a_seam_reached_through_an_import_alias_is_counted(self):
        """Would-be-missed: three files reached daemon._cli as `_daemon._cli`,
        and the count saw none of them."""
        source = (
            "from cassini import daemon as _daemon\n"
            "import cassini.lifecycle as life\n"
            'monkeypatch.setattr(_daemon, "_cli", fake)\n'
            "life._cli = fake\n"
        )
        assert _sites(source) == 2

    def test_positive_an_assigned_seam_is_counted(self):
        assert _sites("lifecycle._cli = fake\ndaemon._cli = fake\n") == 2

    def test_negative_a_replay_and_prose_are_not_counted(self):
        source = (
            '"""This test no longer does monkeypatch.setattr(daemon, "_cli", fake)."""\n'
            "# daemon._cli = fake\n"
            "with er.replayed(monkeypatch, 'slice-exits', 'exit-0', config_dir=d):\n"
            "    lifecycle.run_slice_supervised(**kw)\n"
            "x = daemon._cli\n"
            'monkeypatch.setattr(lifecycle, "ensure_image", stub)\n'
        )
        assert _sites(source) == 0
