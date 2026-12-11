"""cassini-8aob's own backstop, not its primary defense.

The primary defense is the design itself: results.attributed_results()
requires an already-identity-verified manifest.Manifest object as an
argument, not a bare path, so there is no code path left that can read a
run's suite reports without first proving whose they are. That is enforced
by the type signature, not by a test.

This guard exists only to stop someone quietly UNDOING that design later --
re-exporting the raw, identity-free directory reader (`_latest_stamp_dir_
unchecked`) as results.py's public surface again, the way `latest_stamp_dir`/
`suite_totals` used to be before this ticket. It is deliberately narrow: a
name/privacy check, not a whole-tree scan for every way someone might infer
attribution -- that broader approach was tried for this disease's earlier
siblings (cassini-2y18's own guard) and explicitly rejected as the primary
fix, because it is bounded by however many wrong shapes someone thought to
enumerate (cassini-wico's different proxy, in the SAME function, was
invisible to it the same day).

`_suite_totals_unchecked` -- the thin wrapper that used to call
`_latest_stamp_dir_unchecked` on executed_total()'s behalf -- is gone
entirely (cassini-a0ah: that use WAS an instance of the identity-free-read
disease, alive at manifest-write time; executed_total() now takes its
caller's own before/after results_dirs diff instead of guessing). No test
pins its existence any more, and none should.
"""

from __future__ import annotations

from cassini import manifest, results


class TestTheRawPathOnlyReadersStayPrivate:
    def test_the_old_public_names_no_longer_exist(self) -> None:
        assert not hasattr(results, "latest_stamp_dir"), (
            "latest_stamp_dir was re-exposed as a public, identity-free reader -- "
            "the exact footgun cassini-8aob's design closes. Use "
            "results.attributed_results(manifest, root) instead."
        )
        assert not hasattr(results, "suite_totals"), (
            "suite_totals was re-exposed as a public, identity-free reader -- "
            "the exact footgun cassini-8aob's design closes. Use "
            "results.attributed_results(manifest, root) instead."
        )

    def test_the_private_replacement_still_exists_underscore_prefixed(self) -> None:
        """Sanity: this guard is pinning that it stays PRIVATE, not that it
        was deleted outright -- it is still independently useful (and
        independently tested) for its own chronological-ordering behaviour.
        `_suite_totals_unchecked`, the wrapper that used to call this on
        executed_total()'s behalf, is gone outright (cassini-a0ah) -- that
        USE was the identity-free-read disease, not this function's own
        ordering logic."""
        assert callable(results._latest_stamp_dir_unchecked)
        assert not hasattr(results, "_suite_totals_unchecked"), (
            "_suite_totals_unchecked should have been removed outright by cassini-a0ah, "
            "not merely renamed or left dead beside its retired caller"
        )

    def test_the_only_public_ways_to_read_suite_reports_require_a_manifest_object(self) -> None:
        """attributed_results() and attribute() are the module's public
        surface for this now -- both require identity (a Manifest object, or
        an expected_run_id to verify one against) as an argument, never a
        bare path alone."""
        import inspect

        attributed_params = list(inspect.signature(results.attributed_results).parameters)
        assert attributed_params[0] == "m", (
            f"attributed_results()'s first parameter is no longer a Manifest object: {attributed_params}"
        )

        attribute_params = list(inspect.signature(results.attribute).parameters)
        assert "expected_run_id" in attribute_params, (
            f"attribute() no longer takes an expected_run_id to verify identity against: {attribute_params}"
        )


class TestManifestsRawReaderIsNamedForItsUncheckedContract:
    def test_load_no_longer_exists(self) -> None:
        """cassini-8aob's naming split: load() used to do double duty (an
        unchecked read AND a silently-downgrading check), the exact
        ambiguity that let a caller reach for the wrong contract. Both
        halves now have distinct names -- read_unchecked() and
        read_verified() -- and the shared, ambiguous name is gone."""
        assert not hasattr(manifest, "load"), (
            "manifest.load() still exists -- the naming split that separates the UNCHECKED reader from the "
            "VERIFIED accessor is meant to remove this ambiguous shared name entirely, not add beside it"
        )

    def test_read_unchecked_and_read_verified_both_exist(self) -> None:
        assert callable(manifest.read_unchecked)
        assert callable(manifest.read_verified)
