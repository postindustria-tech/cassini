"""The two mirror roots are pinned HERE and spelled once in production.

cassini-fudf found TEN names for two paths: model.RUN_ROOT, lifecycle.SLICE_BASE,
main.BASE, main.RUN_BASE, state.RUN_BASE (a same-module alias), tests/worlds.
WORK_ROOT, main.run_base()'s REMOTE_TEST_BASE override, and lifecycle.mount_root's
path surgery. A caller that knew only /srv/sa-runs was structurally blind to every
slice, which is the mechanical reason state.is_live() could not see half a slice.

Why the VALUE is pinned here rather than by making every fixture read the constant:
a test that reads the same constant production reads cannot disagree with it. The
~60 bare "/srv/sa-runs/..." literals across the suite are fixture INPUTS and they
are independent evidence — they keep pinning the real path even if the constant is
changed to something wrong. Collapsing them into the constant would delete that
evidence and call it deduplication. So the literals stay, and this file is the one
place that asserts what the constant must equal.
"""

import pytest

from cassini import lifecycle, main, model, state


class TestTheRootsArePinned:
    def test_the_run_root_is_what_the_box_provisions(self):
        assert model.RUN_ROOT == "/srv/sa-runs"

    def test_the_slice_root_is_what_the_box_provisions(self):
        assert model.SLICE_ROOT == "/srv/sa-tests"

    def test_both_roots_are_what_every_ownership_lookup_walks(self):
        assert model.cassini_roots() == ("/srv/sa-runs", "/srv/sa-tests")


class TestNoModuleCarriesItsOwnCopy:
    """Aliases are allowed; a second LITERAL is not."""

    def test_main_aliases_rather_than_respells(self):
        assert main.BASE is model.SLICE_ROOT
        assert main.RUN_BASE is model.RUN_ROOT

    def test_lifecycle_no_longer_defines_a_slice_root(self):
        assert not hasattr(lifecycle, "SLICE_BASE"), "lifecycle re-spelled the slice root again"

    def test_state_no_longer_aliases_the_run_root(self):
        assert not hasattr(state, "RUN_BASE"), "state exported a second name for the run root again"

    def test_the_dead_ownership_boundary_is_gone(self):
        """state.run_dir called itself 'The ownership boundary', encoded the
        single-root rule, and had zero readers anywhere."""
        assert not hasattr(state, "run_dir")


class TestTheOverrideIsVisibleToAttribution:
    """REMOTE_TEST_BASE is salesagent's contract, so it must keep working — but
    it is applied in model.run_root(), NOT only in main.run_base(). An override
    the attribution path could not see produced containers under a root no
    ownership lookup would ever walk: unattributable by construction.
    """

    def test_an_overridden_root_is_attributable(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_BASE", "/tmp/elsewhere")
        assert model.cassini_roots() == ("/tmp/elsewhere", "/srv/sa-tests")
        assert model.wid_from_workdir("/tmp/elsewhere/sa-abc/x") == "sa-abc"

    def test_the_cli_and_the_rule_agree_under_an_override(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_BASE", "/tmp/elsewhere")
        assert main.run_base() == model.run_root() == "/tmp/elsewhere"


class TestTheOverrideMustNameADistinctRoot:
    """cassini-20i0: a full `cassini run` inherited REMOTE_TEST_BASE=/srv/sa-tests
    (SLICE_ROOT) from its environment and silently launched into the slice
    scratch namespace -- shared, concurrently-mutated space no full run owns --
    then reported exit=0 after pulling nothing.

    cassini_roots() is documented as "every root a run may live under": that
    only holds if run_root() and SLICE_ROOT are always distinct. Collapsing
    them isn't a special case of ONE bad value, it's a break of that
    invariant -- so the guard lives where the two meet (run_root() itself),
    not as an enumerated ban on /srv/sa-tests specifically.
    """

    def test_an_override_equal_to_the_slice_root_is_refused(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_BASE", model.SLICE_ROOT)
        with pytest.raises(ValueError, match="SLICE_ROOT"):
            model.run_root()

    def test_the_cli_refuses_too_rather_than_reporting_a_false_success(self, monkeypatch):
        from typer.testing import CliRunner

        monkeypatch.setenv("REMOTE_TEST_BASE", model.SLICE_ROOT)
        out = CliRunner().invoke(main.app, ["run-base"])
        assert out.exit_code != 0
        assert isinstance(out.exception, ValueError)

    def test_a_genuinely_distinct_override_is_unaffected(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_BASE", "/tmp/elsewhere")
        assert model.run_root() == "/tmp/elsewhere"

    def test_no_override_at_all_is_unaffected(self, monkeypatch):
        monkeypatch.delenv("REMOTE_TEST_BASE", raising=False)
        assert model.run_root() == model.RUN_ROOT


class TestTheRootCarriesTheKind:
    """Throwing the root away is what made a `kind=` scope unsafe: a container
    attributed by workdir carries no cassini.kind label, so asking 'is a RUN
    live' of an orphaned full-run stack answered False while it was plainly up.
    """

    def test_the_run_root_means_a_full_run(self):
        from cassini.labels import Kind

        assert model.kind_from_workdir("/srv/sa-runs/sa-abc") is Kind.RUN

    def test_the_slice_root_means_a_slice(self):
        from cassini.labels import Kind

        assert model.kind_from_workdir("/srv/sa-tests/sa-abc") is Kind.TEST

    def test_a_path_under_neither_root_has_no_kind_and_no_wid(self):
        assert model.kind_from_workdir("/tmp/foo/bar") is None
        assert model.wid_from_workdir("/tmp/foo/bar") is None


class TestTheInverseSeesBothRoots:
    """The founding blindness: _wid_from_workdir was the ONLY both-roots inverse
    and it was private to lifecycle, which state.py could not import."""

    def test_a_full_run_workdir_resolves(self):
        assert model.wid_from_workdir("/srv/sa-runs/sa-858f3b3a/x") == "sa-858f3b3a"

    def test_a_slice_workdir_resolves(self):
        assert model.wid_from_workdir("/srv/sa-tests/sa-858f3b3a") == "sa-858f3b3a"

    def test_the_root_itself_is_not_a_wid(self):
        assert model.wid_from_workdir("/srv/sa-runs") is None
        assert model.wid_from_workdir("/srv/sa-runs/") is None

    def test_no_module_keeps_its_own_copy(self):
        assert not hasattr(lifecycle, "_wid_from_workdir")


class TestMountRootMatchesRatherThanGuesses:
    """mount_root derived the root by path surgery, so /tmp/foo/bar 'succeeded'
    and returned /tmp/foo — a root that is not one."""

    def test_a_real_root_is_matched(self):
        assert lifecycle.mount_root("/srv/sa-tests/sa-abc") == "/srv/sa-tests"
        assert lifecycle.mount_root("/srv/sa-runs/sa-abc") == "/srv/sa-runs"

    def test_a_nested_workdir_still_yields_the_root_not_its_parent(self):
        assert lifecycle.mount_root("/srv/sa-runs/sa-abc/deeper") == "/srv/sa-runs"
