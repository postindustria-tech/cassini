"""profile.py's own contract: a repo that declares a profile owes the fields
this tool cannot guess on its behalf.

`compose_file` and `service` used to default to "docker-compose.e2e.yml" and
"tests" — salesagent's own values — whenever a profile omitted them. An
unprofiled-on-this-point second repo (or a `.cassini.toml` with a typo'd key)
silently inherited salesagent's shape rather than being told what it left out,
which is exactly the class of bug tests/test_per_repo_facts.py exists to keep
closed for the fields that DID get carried through correctly. This file is the
narrower gate for the two that, until now, did not have to be declared at all
(cassini-59s.3).

Pure and offline: no docker, no git, no supervisor. `profile.load()` only
reads a TOML file off disk, so a `tmp_path` directory is the entire fixture.
"""

from __future__ import annotations

import pytest

from cassini import profile


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    """`$CASSINI_PROFILE` is the first place `load()` looks — clearing it makes
    every test here depend only on the `.cassini.toml` it writes, not on
    whatever the invoking shell happens to export."""
    monkeypatch.delenv(profile.ENV_VAR, raising=False)


def write_profile(root, body: str) -> None:
    (root / profile.LOCAL_NAME).write_text(body)


class TestAProfileMissingARequiredFieldFailsLoud:
    """The acceptance criterion, read literally: a profile that omits
    `compose_file` or `service` must raise naming the field, not build
    salesagent's image under this repo's name."""

    def test_a_profile_with_no_compose_file_names_it_in_the_error(self, tmp_path):
        write_profile(tmp_path, '[tool.cassini]\nservice = "app"\n')
        with pytest.raises(profile.ProfileError, match="compose_file"):
            profile.load(str(tmp_path))

    def test_a_profile_with_no_service_names_it_in_the_error(self, tmp_path):
        write_profile(tmp_path, '[tool.cassini]\ncompose_file = "x.yml"\n')
        with pytest.raises(profile.ProfileError, match="service"):
            profile.load(str(tmp_path))

    def test_a_profile_with_neither_field_names_the_first_one_checked(self, tmp_path):
        """Declaring nothing at all is the same bug at its most complete: the
        profile exists (so `load()` does not read this repo as unprofiled) but
        says nothing usable about either field."""
        write_profile(tmp_path, '[tool.cassini]\nname = "bare"\n')
        with pytest.raises(profile.ProfileError):
            profile.load(str(tmp_path))

    def test_an_empty_string_is_treated_as_missing(self, tmp_path):
        """`compose_file = ""` parses as present but names no real file — the
        same silent-inheritance risk as leaving the key out altogether, so it
        must fail exactly the same way rather than sail through the `or`
        fallbacks that used to sit on these two fields."""
        write_profile(tmp_path, '[tool.cassini]\ncompose_file = ""\nservice = "app"\n')
        with pytest.raises(profile.ProfileError, match="compose_file"):
            profile.load(str(tmp_path))

    def test_the_error_names_the_source_file(self, tmp_path):
        """ "Which file did it read?" is the question `source` exists to answer
        (profile.py's own module docstring) — the failure on a missing field
        must answer it too, not just the field name."""
        write_profile(tmp_path, '[tool.cassini]\nservice = "app"\n')
        with pytest.raises(profile.ProfileError, match=str(tmp_path / profile.LOCAL_NAME)):
            profile.load(str(tmp_path))


class TestACompleteProfileIsUnaffected:
    """The fix must not turn "declares everything" into a new failure mode."""

    def test_a_profile_declaring_both_fields_loads_normally(self, tmp_path):
        write_profile(tmp_path, '[tool.cassini]\ncompose_file = "x.yml"\nservice = "app"\n')
        prof = profile.load(str(tmp_path))
        assert prof is not None
        assert prof.compose_file == "x.yml"
        assert prof.service == "app"

    def test_the_shipped_salesagent_profile_still_loads(self):
        """cassini's own shipped profile is a real consumer of this same
        constructor path; if the fix regressed it, every salesagent worktree
        would fail before anything else did."""
        shipped = {p.name: p for p in profile.shipped()}
        assert "salesagent" in shipped
        sa = shipped["salesagent"]
        assert sa.compose_file == "docker-compose.e2e.yml"
        assert sa.service == "tests"


class TestSyncIncludeIsParsedFromItsOwnSubtable:
    """cassini-g3sf: `[tool.cassini.sync] include = [...]` reaches
    `Profile.sync_include`, and a profile that declares none behaves exactly
    as it did before the field existed (the empty-tuple default)."""

    def test_declared_globs_reach_sync_include(self, tmp_path):
        write_profile(
            tmp_path,
            '[tool.cassini]\ncompose_file = "x.yml"\nservice = "app"\n'
            '[tool.cassini.sync]\ninclude = ["tests/storyboard/runner/adcp-*/"]\n',
        )
        prof = profile.load(str(tmp_path))
        assert prof is not None
        assert prof.sync_include == ("tests/storyboard/runner/adcp-*/",)

    def test_a_profile_with_no_sync_table_defaults_to_empty(self, tmp_path):
        write_profile(tmp_path, '[tool.cassini]\ncompose_file = "x.yml"\nservice = "app"\n')
        prof = profile.load(str(tmp_path))
        assert prof is not None
        assert prof.sync_include == ()

    def test_the_shipped_salesagent_profile_declares_the_adcp_bundle_as_its_sync_include(self):
        """cassini-g3sf's own close notes named this the loop that was still
        open: the mechanism landed, but no profile actually declared it. This
        pins the exact glob so a future edit can't silently drop or widen it
        back into the pre-g3sf false-green (storyboard collects one skip)."""
        shipped = {p.name: p for p in profile.shipped()}
        assert shipped["salesagent"].sync_include == ("tests/storyboard/runner/adcp-*/",)


class TestANeedsDbSuiteWithoutFullDbFactsFailsLoud:
    """cassini-txgi.2: the other half of the contract. `needs_db` naming a
    suite without a complete `[tool.cassini.db]` used to reach the
    supervisor as empty-string flags and only fail once a slot was already
    held and an image already built (lifecycle._require_db(), cassini-
    txgi.1) — this is the strictly earlier, client-side refusal for the
    exact same misconfiguration.
    """

    def test_needs_db_with_no_db_table_at_all_is_refused(self, tmp_path):
        write_profile(
            tmp_path,
            '[tool.cassini]\ncompose_file = "x.yml"\nservice = "app"\nneeds_db = ["all"]\n',
        )
        with pytest.raises(profile.ProfileError, match="needs_db"):
            profile.load(str(tmp_path))

    def test_needs_db_with_a_partial_db_table_names_what_is_missing(self, tmp_path):
        write_profile(
            tmp_path,
            '[tool.cassini]\ncompose_file = "x.yml"\nservice = "app"\nneeds_db = ["all"]\n'
            '[tool.cassini.db]\nimage = "postgres:17-alpine"\n',
        )
        with pytest.raises(profile.ProfileError, match="user"):
            profile.load(str(tmp_path))

    def test_needs_db_with_a_complete_db_table_loads_normally(self, tmp_path):
        write_profile(
            tmp_path,
            '[tool.cassini]\ncompose_file = "x.yml"\nservice = "app"\nneeds_db = ["all"]\n'
            '[tool.cassini.db]\nimage = "img"\nuser = "u"\npassword = "p"\ndb = "d"\ntmpfs_size = "1g"\n',
        )
        prof = profile.load(str(tmp_path))
        assert prof is not None
        assert prof.db.image == "img"

    def test_no_needs_db_never_demands_a_db_table_at_all(self, tmp_path):
        """The common case, unaffected: a repo whose suites never touch a
        database still never has to write `[tool.cassini.db]`."""
        write_profile(tmp_path, '[tool.cassini]\ncompose_file = "x.yml"\nservice = "app"\n')
        prof = profile.load(str(tmp_path))
        assert prof is not None
        assert prof.needs_db == ()


class TestAMalformedProfileFileIsRefusedNotSilentlyUnprofiled:
    """cassini-txgi.2: profile.py's own module docstring used to name this
    exact gap (`_read()`'s old docstring: "None rather than an exception: a
    malformed profile ... must not stop cassini working"). A `.cassini.toml`
    that exists but fails to PARSE is a repo that tried to declare itself —
    treating that the same as "never wrote one" and falling through to
    `shipped()`'s marker match is how a broken file could end up silently
    handing back salesagent's own facts.
    """

    def test_unparseable_toml_is_refused_naming_the_file(self, tmp_path):
        write_profile(tmp_path, "[tool.cassini\ncompose_file = \n")  # unclosed table, bare value
        with pytest.raises(profile.ProfileError, match=str(tmp_path / profile.LOCAL_NAME)):
            profile.load(str(tmp_path))

    def test_a_missing_file_is_still_the_quiet_none_it_always_was(self, tmp_path):
        """Absence is not malformation — a repo that never wrote a profile at
        all must stay exactly as unprofiled as before this ticket."""
        assert profile.load(str(tmp_path)) is None

    def test_a_broken_shipped_profile_does_not_take_every_repo_down(self, tmp_path, monkeypatch):
        """The one place a parse failure is still allowed to read as absence:
        cassini's OWN packaged file, not a caller's. Proven by pointing
        PROFILE_DIR at a directory holding one broken and one good file."""
        broken_dir = tmp_path / "profiles"
        broken_dir.mkdir()
        (broken_dir / "broken.toml").write_text("[tool.cassini\n")
        (broken_dir / "salesagent.toml").write_text('[tool.cassini]\ncompose_file = "x.yml"\nservice = "app"\n')
        monkeypatch.setattr(profile, "PROFILE_DIR", broken_dir)
        names = {p.name for p in profile.shipped()}
        assert names == {"salesagent"}, "the broken file should be skipped, not crash every caller of shipped()"


class TestNoRequiredFieldSilentlyDefaultsAtTheDataclassLevel:
    """A defence against the same bug reappearing through a code path other
    than TOML parsing: constructing a `Profile` directly, with neither field
    named, must fail at construction rather than resurrect the old defaults."""

    def test_constructing_a_profile_without_either_field_raises(self):
        with pytest.raises(TypeError):
            profile.Profile()  # type: ignore[call-arg]

    def test_constructing_a_profile_with_both_fields_named_succeeds(self):
        prof = profile.Profile(compose_file="x.yml", service="app")
        assert prof.compose_file == "x.yml"
        assert prof.service == "app"


BASE = '[tool.cassini]\ncompose_file = "x.yml"\nservice = "app"\n'


class TestMachineTypesCarryMeasuredRunVariables:
    """cassini-9rx5.32: `[tool.cassini.machine_types."<type>"]` holds the run
    variables measured on one machine type, each entry citing its measurement.
    A repo that declares none gets none; an entry cassini cannot use is
    refused naming the file, the type and the key."""

    def test_an_entry_reaches_the_profile_with_its_values_as_the_shell_sees_them(self, tmp_path):
        write_profile(
            tmp_path,
            BASE
            + '[tool.cassini.machine_types."c7a.24xlarge"]\n'
            + 'measured = "bead-1, 2026-11-22"\n'
            + 'env = { BDD_XDIST_N = 32, BDD_DIST = "load" }\n'
            + "[tool.cassini.machine_types.worker-a-vm]\n"
            + 'measured = "bead-2"\n',
        )
        prof = profile.load(str(tmp_path))
        assert prof is not None
        assert prof.machine_types["c7a.24xlarge"].env == {"BDD_XDIST_N": "32", "BDD_DIST": "load"}
        assert prof.machine_types["c7a.24xlarge"].measured == "bead-1, 2026-11-22"
        assert prof.machine_types["worker-a-vm"].env == {}

    def test_a_profile_with_none_has_none(self, tmp_path):
        write_profile(tmp_path, BASE)
        prof = profile.load(str(tmp_path))
        assert prof is not None
        assert prof.machine_types == {}

    @pytest.mark.parametrize(
        "entry, complaint",
        [
            ("env = { BDD_XDIST_N = 32 }", "measured"),
            ('measured = ""\nenv = { BDD_XDIST_N = 32 }', "measured"),
            ('measured = "m"\nenv = { "BDD-XDIST-N" = 32 }', "BDD-XDIST-N"),
            ('measured = "m"\nenv = { BDD_XDIST_N = true }', "BDD_XDIST_N"),
            ('measured = "m"\nenv = { BDD_XDIST_N = 2.5 }', "BDD_XDIST_N"),
            ('measured = "m"\nenv = { BDD_XDIST_N = "" }', "BDD_XDIST_N"),
            ('measured = "m"\nenv = "BDD_XDIST_N=32"', "env"),
            ('measured = "m"\nworkers = 32', "workers"),
        ],
        ids=["no-measured", "empty-measured", "bad-name", "bool", "float", "empty-value", "env-not-a-table", "unknown"],
    )
    def test_an_entry_cassini_cannot_use_is_refused(self, tmp_path, entry, complaint):
        write_profile(tmp_path, BASE + '[tool.cassini.machine_types."c7a.24xlarge"]\n' + entry + "\n")
        with pytest.raises(profile.ProfileError, match=complaint) as caught:
            profile.load(str(tmp_path))
        assert "c7a.24xlarge" in str(caught.value)
        assert str(tmp_path / profile.LOCAL_NAME) in str(caught.value)

    def test_an_entry_that_is_not_a_table_is_refused(self, tmp_path):
        write_profile(tmp_path, BASE + "[tool.cassini.machine_types]\nc7a = 32\n")
        with pytest.raises(profile.ProfileError, match="c7a"):
            profile.load(str(tmp_path))

    def test_every_shipped_entry_cites_its_measurement(self):
        (salesagent,) = [p for p in profile.shipped() if p.name == "salesagent"]
        assert set(salesagent.machine_types) == {
            "c7a.24xlarge",
            "ccx63",
            "c8a.16xlarge",
            "c8a.24xlarge",
            "m7a.12xlarge",
            "m8a.12xlarge",
            "m8azn.12xlarge",
            "m8azn.24xlarge",
            "worker-a-vm",
        }
        assert all("cassini-9rx5.8" in entry.measured for entry in salesagent.machine_types.values())
