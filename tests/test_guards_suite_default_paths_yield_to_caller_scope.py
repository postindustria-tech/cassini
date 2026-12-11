"""cassini-hrvs: a suite's own DEFAULT collection paths must never be unioned
with a caller-supplied scope.

cassini-c9w.1 made `prof.suites[suite]`'s declared string reach
`slice_argv()`'s direct-pytest branch unconditionally -- correct for the
bare-suite-name case (`cassini test unit`), but it never accounted for a
caller who ALSO supplies their own scope (a path, or a `-k`/`--pyargs`
selector). pytest UNIONS every positional path it is given rather than
scoping within one, so any suite that declares a bare collection path (only
`unit`, in `cassini/profiles/salesagent.toml`, today) always collected the
whole suite regardless of what the caller asked for -- `cassini test unit
<file>` ran 6000+ tests instead of the file's own ~14.

This is a BEHAVIORAL disease, not a source-text one -- pinning it by scanning
code shape would prove nothing about what `slice_argv()` actually returns.
So this guard drives the REAL function against the REAL shipped profiles
(`profile.shipped()`, not a synthetic fixture) for every suite it discovers
declaring a bare path, plus one synthetic profile proving the mechanism holds
for a suite that does not exist yet -- the "future instance" the sweep-verify
atom requires a guard against. Non-regex (drives production code, not a
pattern match), so positive + negative meta-tests suffice; there is no
regex-slip case to cover.
"""

from __future__ import annotations

import shlex

from cassini import main, profile


def _suites_declaring_a_bare_path(prof: profile.Profile) -> list[str]:
    """Which of this profile's suites declare at least one bare (non-flag)
    collection-path token -- the shape this guard exists to police. Uses
    `main._looks_like_a_path`, the SAME helper `slice_argv()` itself uses to
    tell a suite's default scope apart from its flags, so the guard and the
    code it guards can never quietly drift apart into two answers for the
    same question."""
    return [
        suite
        for suite, declared in prof.suites.items()
        if any(main._looks_like_a_path(t) for t in shlex.split(declared))
    ]


class TestASuitesDeclaredBarePathsYieldToACallerSuppliedScope:
    def test_every_shipped_profiles_bare_path_suites_are_found_by_the_scan(self) -> None:
        """Not vacuous: proves the scan below actually finds a real instance
        (salesagent's `unit`) before trusting it to police every profile."""
        found = {(p.name, suite) for p in profile.shipped() for suite in _suites_declaring_a_bare_path(p)}
        assert ("salesagent", "unit") in found, (
            f"scanner failed to detect the known bare-path suite salesagent/unit -- found {found} -- "
            "the guard below would pass vacuously"
        )

    def _extra_declared_paths(self, prof: profile.Profile, suite: str) -> list[str]:
        """The suite's declared bare paths that are NOT also
        `lifecycle.slice_command()`'s own no-path fallback (`tests/{suite}`).

        That fallback is separate, stable, documented production behavior
        (pinned by its own tests) that legitimately re-introduces
        `tests/{suite}` whenever the caller supplies a selector (`-k`) with
        no path of its own -- a coincidental overlap for any suite whose
        first declared dir happens to equal it, not evidence of the union
        this guard exists to catch. A SECOND declared dir (unit's own
        `tests/harness`) has no such legitimate reason to appear once the
        caller has supplied their own scope, so that is what this guard
        checks for.
        """
        declared_paths = [t for t in shlex.split(prof.suites[suite]) if main._looks_like_a_path(t)]
        return [p for p in declared_paths if p != f"tests/{suite}"]

    def test_a_callers_own_path_never_collects_the_suites_declared_defaults_too(self) -> None:
        """For EVERY bare-path suite in EVERY shipped profile: once the
        caller names their own path, none of the suite's own EXTRA declared
        paths may appear in the built argv -- the caller's path is the whole
        scope, not one more thing unioned into it."""
        offenders = []
        for prof in profile.shipped():
            for suite in _suites_declaring_a_bare_path(prof):
                extra_declared = self._extra_declared_paths(prof, suite)
                caller_path = f"tests/{suite}/test_a_single_file.py"
                argv = main.slice_argv(prof, suite=suite, pytest_args=[caller_path], workdir="/srv/x")
                leaked = [p for p in extra_declared if p in argv]
                if leaked:
                    offenders.append(f"{prof.name}/{suite}: declared paths {leaked} leaked into {argv}")
        assert not offenders, f"suite default paths unioned with a caller-supplied path: {offenders}"

    def test_a_callers_k_selector_also_never_collects_the_suites_declared_defaults_too(self) -> None:
        """Same property, for a `-k` selector instead of a path -- `-k` is
        how a caller names scope WITHOUT a path, so it must suppress the
        suite's own EXTRA declared defaults exactly the same way."""
        offenders = []
        for prof in profile.shipped():
            for suite in _suites_declaring_a_bare_path(prof):
                extra_declared = self._extra_declared_paths(prof, suite)
                argv = main.slice_argv(prof, suite=suite, pytest_args=["-k", "some_name"], workdir="/srv/x")
                leaked = [p for p in extra_declared if p in argv]
                if leaked:
                    offenders.append(f"{prof.name}/{suite}: declared paths {leaked} leaked into {argv}")
        assert not offenders, f"suite default paths unioned with a caller -k selector: {offenders}"

    def test_the_declared_defaults_still_apply_when_the_caller_supplies_no_scope(self) -> None:
        """The other direction, so this guard cannot be satisfied by simply
        never emitting the suite's declared paths at all: with no caller
        scope, every declared bare path must still be present (cassini-c9w.1's
        own fix, still honored)."""
        missing = []
        for prof in profile.shipped():
            for suite in _suites_declaring_a_bare_path(prof):
                declared_paths = [t for t in shlex.split(prof.suites[suite]) if main._looks_like_a_path(t)]
                argv = main.slice_argv(prof, suite=suite, pytest_args=[], workdir="/srv/x")
                gone = [p for p in declared_paths if p not in argv]
                if gone:
                    missing.append(f"{prof.name}/{suite}: declared paths {gone} missing from {argv}")
        assert not missing, f"suite default paths dropped even though the caller supplied no scope: {missing}"

    def test_negative_a_future_profile_with_a_new_bare_path_suite_is_covered_too(self) -> None:
        """Proves the guard is not scoped to salesagent/unit by name -- a
        synthetic profile with a suite this repo does not ship today still
        gets its declared defaults suppressed once a caller supplies a path,
        which is the actual "future instance" this atom exists to bank
        against."""
        synthetic = profile.Profile(
            name="synthetic",
            source="test",
            markers=(),
            id_prefix="zz-",
            compose_file="x.yml",
            service="app",
            suites={"contract": "tests/contract tests/contract_shared"},
        )
        argv = main.slice_argv(
            synthetic, suite="contract", pytest_args=["tests/contract/test_one.py"], workdir="/srv/x"
        )
        assert argv == ["pytest", "tests/contract/test_one.py"]
        assert "tests/contract_shared" not in argv
