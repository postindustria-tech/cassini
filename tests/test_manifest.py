"""A report must name the run that produced it.

The bug this closes was a false-GREEN, which is the worst kind. `run_all_tests.sh`
copies per-suite JSON out of `.tox`, and `.tox` stopped being a per-run volume
and became a persistent bind mount. So a suite that did NOT run in this
invocation still leaves its previous report sitting there to be collected, and
a wildcard copy publishes it as this run's result.

Three consecutive runs were read that way before an SDK version inside a report
contradicted the SDK actually installed. The sharp case is an opt-in suite
absent from tox's env_list: a bare run never invokes it, yet its hours-old
numbers render indistinguishably from freshly measured ones.

`summarize()` already mitigates this by cross-checking a `.suites` file and
marking suspect suites STALE. That is a good mitigation and it is still a
mitigation: it infers which suites ran. A manifest states it.

## The naming split (cassini-8aob)

`load()` used to do double duty: an UNCHECKED read when no expected_run_id was
given, and a SILENTLY-DOWNGRADING check when one was -- a manifest that parsed
fine but belonged to a different run collapsed to the exact same bare `None`
as "no manifest here at all", leaving every caller unable to tell the two
apart. This module now has two names for those two contracts:
`read_unchecked()` (no expected_run_id parameter at all -- there is nothing
here to silently skip) and `read_verified()` (requires a real expected_run_id,
and RAISES `ManifestMissing`/`ManifestRunMismatch` rather than folding either
into an Optional a caller could read past).
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime

import pytest

from cassini import manifest as cassini_manifest
from cassini.manifest import (
    Manifest,
    ManifestMissing,
    ManifestRunMismatch,
    from_dict,
    path_for,
    read_unchecked,
    read_verified,
    write,
)


class TestWriteIsCrossIdentityWritable:
    """cassini-mn98: results_dir and the manifest file inside it must both be
    reachable by a DIFFERENT real identity than whichever one wrote them --
    WORLD-writable, not merely group-writable. cassini-qwv9 measured that
    group-writable does not actually cross identities under rootless Docker
    (a container's user namespace maps only its own invoker's uid; a file or
    directory owned by a different real identity is outside that mapping and
    evaluated as "other" from inside the container, regardless of a shared
    host Unix group)."""

    def test_results_dir_is_world_writable(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="run-abc", wid="sa-aaa", suites=("unit",), exit_code=0))
        mode = os.stat(str(tmp_path)).st_mode
        assert mode & 0o002, f"{tmp_path} is not world-writable: {oct(mode)}"

    def test_the_manifest_file_is_world_writable(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="run-abc", wid="sa-aaa", suites=("unit",), exit_code=0))
        mode = os.stat(path_for(str(tmp_path))).st_mode
        assert mode & 0o002, f"the manifest file is not world-writable: {oct(mode)}"


class TestAReportNamesItsRun:
    def test_a_manifest_records_the_run_that_produced_it(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="run-abc", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.run_id == "run-abc"

    def test_results_from_a_different_run_are_detectable(self, tmp_path):
        """The whole point: 'are these numbers mine?' becomes answerable
        instead of inferable."""
        write(str(tmp_path), Manifest(run_id="run-OLD", wid="sa-aaa", suites=("bdd",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.run_id != "run-NEW"

    def test_a_directory_with_no_manifest_reads_as_unknown(self, tmp_path):
        """Every result directory produced before this change. A reader that
        raises on them cannot ship, and one that assumes they are current
        recreates the bug."""
        assert read_unchecked(str(tmp_path)) is None


class TestReadVerifiedDistinguishesMissingFromMismatched:
    """cassini-8aob: read_verified() must never collapse "no manifest here"
    and "a manifest here, but it names a different run" into the same
    returned/raised shape -- a caller needs to react to them differently, and
    a reader that folds both into one Optional (this module's OLD load(), or
    a bare exception with no distinguishing type) leaves every caller unable
    to tell them apart, however carefully the function itself is named."""

    def test_a_matching_expected_run_id_returns_the_manifest_unchanged(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="run-NEW", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_verified(str(tmp_path), expected_run_id="run-NEW")
        assert got.run_id == "run-NEW"

    def test_a_mismatched_expected_run_id_raises_manifestrunmismatch(self, tmp_path):
        """A manifest genuinely exists here -- it is simply not the one asked
        about. This must be a DIFFERENT exception, naming both ids, from the
        'nothing here at all' case below -- collapsing the two was
        cassini-8aob's own disease, one level deeper than the ticket's
        headline symptom."""
        write(str(tmp_path), Manifest(run_id="run-OLD", wid="sa-aaa", suites=("unit",), exit_code=0))
        with pytest.raises(ManifestRunMismatch) as excinfo:
            read_verified(str(tmp_path), expected_run_id="run-NEW")
        assert excinfo.value.found_run_id == "run-OLD"
        assert excinfo.value.expected_run_id == "run-NEW"

    def test_no_manifest_at_all_raises_manifestmissing_not_manifestrunmismatch(self, tmp_path):
        """The other half of the split: nothing to check identity against at
        all is a DIFFERENT fact from a manifest that disagrees, and must
        raise a different exception -- not the same bare None load() used to
        return for both, and not ManifestRunMismatch either (there is no
        'found_run_id' to name)."""
        with pytest.raises(ManifestMissing) as excinfo:
            read_verified(str(tmp_path), expected_run_id="run-NEW")
        assert excinfo.value.results_dir == str(tmp_path)

    def test_a_corrupt_manifest_also_raises_manifestmissing(self, tmp_path):
        """Corruption is a form of 'nothing usable here', not a form of
        mismatch -- there is no found_run_id to report."""
        (tmp_path / "manifest.json").write_text("{not json")
        with pytest.raises(ManifestMissing):
            read_verified(str(tmp_path), expected_run_id="run-NEW")

    def test_an_empty_run_id_on_the_manifest_does_not_invalidate_a_real_expectation(self, tmp_path):
        """Falsy-safe, mirroring lifecycle.py's stale_from_previous_runs
        idiom: a manifest written before it knew its own run_id (empty
        string, per the JSON payload below) means 'cannot decide', not
        'mismatch' -- it must NOT raise."""
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0})
        )
        got = read_verified(str(tmp_path), expected_run_id="run-NEW")
        assert got.run_id == ""

    def test_an_empty_expected_run_id_is_rejected_rather_than_silently_permissive(self, tmp_path):
        """The OTHER side of the falsy-safe rule is deliberately NOT
        symmetric: read_verified()'s entire purpose is proving identity, and
        it cannot prove anything against an empty string. A caller with
        nothing to check must call read_unchecked() instead of passing one
        in -- this function refuses rather than silently becoming an
        unchecked read wearing a verified name."""
        write(str(tmp_path), Manifest(run_id="run-OLD", wid="sa-aaa", suites=("unit",), exit_code=0))
        with pytest.raises(ValueError):
            read_verified(str(tmp_path), expected_run_id="")


class TestItRecordsWhatActuallyRan:
    def test_suites_are_stated_not_inferred(self, tmp_path):
        """summarize() infers this from a .suites file and marks mismatches
        STALE — a good mitigation, but still an inference. The manifest is the
        run's own statement of what it invoked."""
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit", "integration"), exit_code=1))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.suites == ("unit", "integration")

    def test_the_exit_code_is_the_runs_own(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("bdd",), exit_code=137))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.exit_code == 137

    def test_a_suite_absent_from_the_manifest_did_not_run(self, tmp_path):
        """The opt-in-suite case that produced the original false green: a
        report file exists on disk for a suite this run never invoked."""
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert "storyboard" not in got.suites


class TestItSurvivesTheThingsThatBreakReaders:
    def test_a_corrupt_manifest_reads_as_unknown_rather_than_raising(self, tmp_path):
        (tmp_path / "manifest.json").write_text("{not json")
        assert read_unchecked(str(tmp_path)) is None

    def test_a_manifest_missing_fields_reads_as_unknown(self, tmp_path):
        (tmp_path / "manifest.json").write_text(json.dumps({"wid": "sa-aaa"}))
        assert read_unchecked(str(tmp_path)) is None

    def test_writing_is_atomic_enough_to_survive_a_kill(self, tmp_path):
        """A half-written manifest read as valid would attribute a partial run's
        numbers to a complete one. Written via a temp file and renamed, so a
        reader sees either the old manifest or the new one."""
        write(str(tmp_path), Manifest(run_id="r1", wid="sa-aaa", suites=("unit",), exit_code=0))
        write(str(tmp_path), Manifest(run_id="r2", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None and got.run_id == "r2"
        assert not list(tmp_path.glob("*.tmp")), "left a temp file behind"


class TestRoundTrip:
    @pytest.mark.parametrize("exit_code", [0, 1, 137])
    def test_every_field_survives(self, tmp_path, exit_code):
        m = Manifest(run_id="run-xyz", wid="sa-aaa", suites=("unit", "bdd"), exit_code=exit_code)
        write(str(tmp_path), m)
        assert read_unchecked(str(tmp_path)) == m


class TestUnhealthyRequiredIsCapturedNotInferred:
    """cassini-zho8: `results.stack_unreachable_verdict()` used to be a
    SECOND, independent oracle for 'a required service was unreachable',
    disjoint from `model.RunState.unhealthy_required` (the live poll's own
    verdict). This field is that live fact, captured into the manifest at
    write-time, so a post-run reader can consume it directly."""

    def test_the_captured_signal_survives_a_round_trip(self, tmp_path):
        m = Manifest(
            run_id="run-xyz",
            wid="sa-aaa",
            suites=("bdd",),
            exit_code=1,
            unhealthy_required=({"service": "adcp-server", "since_s": 120, "exact": True},),
        )
        write(str(tmp_path), m)
        got = read_unchecked(str(tmp_path))
        assert got == m
        assert got.unhealthy_required == ({"service": "adcp-server", "since_s": 120, "exact": True},)

    def test_a_manifest_predating_this_field_still_loads(self, tmp_path):
        """Every manifest on disk before this field existed. A reader that
        raises on it cannot ship."""
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.unhealthy_required == ()

    def test_a_malformed_captured_value_degrades_to_empty_not_unusable(self, tmp_path):
        """A poll that captured garbage must not invalidate the rest of an
        otherwise-good manifest -- the CORE fields (run_id, suites, exit_code)
        still parsed fine."""
        (tmp_path / "manifest.json").write_text(
            json.dumps(
                {"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0, "unhealthy_required": "nope"}
            )
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.unhealthy_required == ()

    def test_nothing_declared_unhealthy_writes_an_empty_tuple(self, tmp_path):
        """The common case: the run finished with no declared required
        service flagged, so the manifest states that explicitly."""
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.unhealthy_required == ()


class TestResultsDirsAreStatedNotInferred:
    """cassini-8aob: the field this whole ticket exists for -- which of a
    run's own workdir/test-results/ directories are ITS, by name, so a
    client-side reader over a shared worktree never has to infer attribution
    from timing/path-existence/rsync side-effects again."""

    def test_a_manifest_records_its_own_results_dirs(self, tmp_path):
        write(
            str(tmp_path),
            Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0, results_dirs=("innet_200826_1725",)),
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.results_dirs == ("innet_200826_1725",)

    def test_a_manifest_predating_this_field_reads_as_empty_not_missing(self, tmp_path):
        """Every manifest written before cassini-8aob. Absent must read as
        'nothing enumerated', which downstream (results.attributed_results())
        means 'nothing to attribute' -- never as a licence to fall back to
        inferring the directory some other way."""
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.results_dirs == ()

    def test_a_malformed_results_dirs_value_degrades_to_empty(self, tmp_path):
        (tmp_path / "manifest.json").write_text(
            json.dumps(
                {"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0, "results_dirs": "not-a-list"}
            )
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.results_dirs == ()

    def test_the_empty_default_round_trips(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.results_dirs == ()


class TestProvisioningErrorIsStatedNotInferred:
    """cassini-q1tg: supervisor.run() used to have no failure boundary at
    all between slot acquisition and its own manifest.write() -- any
    exception in ensure_image/ensure_sidecar/the slice-report check
    produced NO manifest whatsoever, which read exactly like every other
    'nothing arrived' cause (cassini-i480's 'could not determine' branch).
    This field is the run's own statement that an exception pre-empted it,
    following the SAME additive/tri-state precedent as `executed` and
    `results_dirs` above: None means 'no failure recorded' (the ordinary
    completion case), never conflated with an empty string."""

    def test_a_manifest_records_its_provisioning_error(self, tmp_path):
        write(
            str(tmp_path),
            Manifest(
                run_id="r",
                wid="sa-aaa",
                suites=(),
                exit_code=1,
                provisioning_error=(
                    "CalledProcessError: ['docker', 'exec', ...] exited 1: pg_isready: could not connect"
                ),
            ),
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.provisioning_error == (
            "CalledProcessError: ['docker', 'exec', ...] exited 1: pg_isready: could not connect"
        )

    def test_a_manifest_predating_this_field_reads_as_none_not_missing(self, tmp_path):
        """Every manifest written before this field existed. A reader that
        raises on it, or that reads absence as an empty string (a false
        claim of 'no failure'), cannot ship."""
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.provisioning_error is None

    def test_a_malformed_provisioning_error_value_degrades_to_none(self, tmp_path):
        """A malformed value must not invalidate the rest of an otherwise
        good manifest -- the CORE fields still parsed fine."""
        (tmp_path / "manifest.json").write_text(
            json.dumps(
                {"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0, "provisioning_error": ["nope"]}
            )
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.provisioning_error is None

    def test_the_none_default_round_trips(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.provisioning_error is None


class TestLogPathIsStatedNotInferred:
    """cassini-sk6l: before this field, a reaped run left NOTHING retrievable
    beyond this manifest's own one-line cause -- no supervisor stdout/stderr
    was persisted anywhere. This is the run's own statement of the relative
    name, beside this manifest, where its full-run stdout/stderr actually
    landed -- same additive/tri-state precedent as `provisioning_error`
    above: None means 'no persisted log for this run', never an empty string
    claiming one was captured but naming nowhere to find it."""

    def test_a_manifest_records_its_own_log_path(self, tmp_path):
        write(
            str(tmp_path),
            Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=1, log_path=".cassini-supervisor.log"),
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.log_path == ".cassini-supervisor.log"

    def test_a_manifest_predating_this_field_reads_as_none_not_missing(self, tmp_path):
        """Every manifest written before this field existed. A reader that
        raises on it, or reads absence as an empty string (a false claim
        that a log was captured), cannot ship."""
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.log_path is None

    def test_a_malformed_log_path_value_degrades_to_none(self, tmp_path):
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0, "log_path": ["nope"]})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.log_path is None

    def test_the_none_default_round_trips(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.log_path is None


class TestImageEventsPathIsStatedNotInferred:
    """cassini-unhj (identity roadmap step 4, change 3): the run's own
    statement of the relative name, beside this manifest, where a captured
    `docker events --filter type=image` window landed -- same additive/
    tri-state precedent as log_path above: None means 'no window captured
    for this run', never an empty string claiming one was captured but
    naming nowhere to find it."""

    def test_a_manifest_records_its_own_image_events_path(self, tmp_path):
        write(
            str(tmp_path),
            Manifest(
                run_id="r", wid="sa-aaa", suites=("unit",), exit_code=1, image_events_path=".cassini-image-events.log"
            ),
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.image_events_path == ".cassini-image-events.log"

    def test_a_manifest_predating_this_field_reads_as_none_not_missing(self, tmp_path):
        """Every manifest written before this field existed. A reader that
        raises on it, or reads absence as an empty string (a false claim
        that a window was captured), cannot ship."""
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.image_events_path is None

    def test_a_malformed_image_events_path_value_degrades_to_none(self, tmp_path):
        (tmp_path / "manifest.json").write_text(
            json.dumps(
                {"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0, "image_events_path": ["nope"]}
            )
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.image_events_path is None

    def test_the_none_default_round_trips(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.image_events_path is None


class TestFailureExcerptIsStatedNotInferred:
    """cassini-armt: a full run that produced no suite reports left a caller
    with nothing but 'check the supervisor log' -- advice that dies with the
    container, and did: for the reported run ids no log survived on the box at
    all. This field carries the run's own last output INSIDE the record, so
    the evidence outlives the container that produced it.

    Same additive/tri-state precedent as every field above: None means 'no
    excerpt captured', never an empty string, which would falsely claim the
    run's output was captured and said nothing.

    Distinct from provisioning_error, and the round trip below pins that they
    do not share a slot: an exception's message and a command's own dying
    output are different facts, and a run can legitimately record both."""

    def test_a_manifest_records_its_own_failure_excerpt(self, tmp_path):
        write(
            str(tmp_path),
            Manifest(
                run_id="r",
                wid="sa-aaa",
                suites=("unit",),
                exit_code=1,
                failure_excerpt="run_all_tests.sh: line 186: docker: command not found",
            ),
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.failure_excerpt == "run_all_tests.sh: line 186: docker: command not found"

    def test_a_manifest_predating_this_field_reads_as_none_not_missing(self, tmp_path):
        """Every manifest written before this field existed. A reader that
        raises on it, or reads absence as an empty string (a false claim that
        output was captured and was empty), cannot ship."""
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.failure_excerpt is None

    def test_a_malformed_failure_excerpt_value_degrades_to_none(self, tmp_path):
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0, "failure_excerpt": ["no"]})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.failure_excerpt is None

    def test_the_none_default_round_trips(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.failure_excerpt is None

    def test_it_does_not_displace_a_recorded_provisioning_error(self, tmp_path):
        """The two fields answer different questions -- 'what exception was
        raised inside run()' and 'what did the run's own command say before it
        died' -- so a run that has both must keep both. Folding the second
        into the first was the rejected alternative; this pins the rejection."""
        write(
            str(tmp_path),
            Manifest(
                run_id="r",
                wid="sa-aaa",
                suites=("unit",),
                exit_code=1,
                provisioning_error="RuntimeError: sa-aaa-pg has no published port",
                failure_excerpt="+ docker compose up -d\nerror: no such image",
            ),
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.provisioning_error == "RuntimeError: sa-aaa-pg has no published port"
        assert got.failure_excerpt == "+ docker compose up -d\nerror: no such image"


class TestADisplacedRunsRecordIsPreservedNotDestroyed:
    """cassini-98i4 leg A: `manifest.json` is ONE mutable slot per worktree,
    and `write()` is a tempfile+os.replace -- so the moment a LATER run of the
    same worktree finishes, the previous run's own verdict stops existing.
    `cassini status <that run>` can then only report UNKNOWN, and the hour of
    box time the displaced run cost produces no answer at all.

    This is the ONE choke point where that loss is observable: the write that
    is about to destroy the record, on the box, with direct filesystem access.
    The old payload is copied aside under a RUN-SCOPED name
    (`manifest-displaced-<its own run id>.json`) plus two additive stamps
    saying who displaced it and when, so the answer survives the overwrite.
    """

    def _displaced(self, tmp_path, run_id: str) -> dict:
        return json.loads((tmp_path / f"manifest-displaced-{run_id}.json").read_text())

    def test_a_different_runs_manifest_is_preserved_with_who_and_when(self, tmp_path):
        write(
            str(tmp_path),
            Manifest(
                run_id="run-OLD",
                wid="sa-98i4",
                suites=("unit", "bdd"),
                exit_code=1,
                executed=2857,
                results_dirs=("innet_080926_1154",),
                failure_excerpt="= 365 failed, 2125 passed =",
            ),
        )

        write(str(tmp_path), Manifest(run_id="run-NEW", wid="sa-98i4", suites=("unit",), exit_code=0))

        got = self._displaced(tmp_path, "run-OLD")
        assert got["run_id"] == "run-OLD", "the preserved copy is not the displaced run's own record"
        assert got["displaced_by"] == "run-NEW"
        # A real, parseable UTC instant -- "when" is half of what cassini-98i4
        # AC2 asks for, and a stamp nobody can parse answers neither half.
        assert datetime.fromisoformat(got["displaced_at"]).tzinfo is not None

    def test_the_preserved_copy_carries_the_displaced_runs_own_verdict(self, tmp_path):
        """AC2's third half: not merely THAT it was displaced, but what the
        displaced run itself had concluded before it was."""
        write(
            str(tmp_path),
            Manifest(
                run_id="run-OLD",
                wid="sa-98i4",
                suites=("unit", "bdd"),
                exit_code=1,
                executed=2857,
                results_dirs=("innet_080926_1154",),
                provisioning_error="RuntimeError: sa-98i4-pg has no published port",
                failure_excerpt="= 365 failed, 2125 passed =",
            ),
        )

        write(str(tmp_path), Manifest(run_id="run-NEW", wid="sa-98i4", suites=(), exit_code=0))

        recovered = from_dict(self._displaced(tmp_path, "run-OLD"))
        assert recovered is not None
        assert recovered.exit_code == 1
        assert recovered.suites == ("unit", "bdd")
        assert recovered.executed == 2857
        assert recovered.results_dirs == ("innet_080926_1154",)
        assert recovered.provisioning_error == "RuntimeError: sa-98i4-pg has no published port"
        assert recovered.failure_excerpt == "= 365 failed, 2125 passed ="
        assert recovered.displaced_by == "run-NEW"

    def test_the_new_manifest_still_lands(self, tmp_path):
        """Preservation is a side errand of the write, never a replacement for
        it: the displacing run's own record must be exactly what it always
        was."""
        write(str(tmp_path), Manifest(run_id="run-OLD", wid="sa-98i4", suites=("unit",), exit_code=1))
        write(str(tmp_path), Manifest(run_id="run-NEW", wid="sa-98i4", suites=("bdd",), exit_code=0))

        got = read_unchecked(str(tmp_path))
        assert got is not None and got.run_id == "run-NEW"
        assert got.displaced_by is None and got.displaced_at is None, (
            "the displacing run's OWN record wrongly claims it was displaced"
        )

    def test_a_rewrite_by_the_same_run_preserves_nothing(self, tmp_path):
        """The provisional-then-final pair cassini-3jj6 D2 writes is exactly
        this shape -- two writes, one run. A preserved file here would turn
        every run into its own displacer."""
        write(str(tmp_path), Manifest(run_id="run-SAME", wid="sa-98i4", suites=("unit",), exit_code=0))
        write(str(tmp_path), Manifest(run_id="run-SAME", wid="sa-98i4", suites=("unit",), exit_code=1))

        assert not list(tmp_path.glob("manifest-displaced-*.json")), (
            "a run rewriting its own manifest preserved a copy of itself as a displaced run"
        )

    def test_a_manifest_with_no_run_id_of_its_own_preserves_nothing(self, tmp_path):
        """Same falsy-safe rule `read_verified()` already makes: a record that
        never named a run cannot be filed under one, and inventing a name for
        it would be a fabricated identity in the one file that exists to prove
        identity."""
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "", "wid": "sa-98i4", "suites": ["unit"], "exit_code": 0})
        )

        write(str(tmp_path), Manifest(run_id="run-NEW", wid="sa-98i4", suites=(), exit_code=0))

        assert not list(tmp_path.glob("manifest-displaced-*.json"))

    def test_a_first_write_into_an_empty_directory_preserves_nothing(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="run-FIRST", wid="sa-98i4", suites=("unit",), exit_code=0))
        assert not list(tmp_path.glob("manifest-displaced-*.json"))

    def test_a_failed_preservation_does_not_fail_the_new_runs_own_write(self, tmp_path, monkeypatch):
        """Best-effort, and the direction matters: losing the PREVIOUS run's
        record is bad, and losing the CURRENT run's record to an errand on its
        behalf would be the same bug with one more victim."""
        write(str(tmp_path), Manifest(run_id="run-OLD", wid="sa-98i4", suites=("unit",), exit_code=1))

        def boom(*a, **k):
            raise OSError("read-only file system")

        monkeypatch.setattr(cassini_manifest, "displaced_path_for", boom)

        write(str(tmp_path), Manifest(run_id="run-NEW", wid="sa-98i4", suites=("bdd",), exit_code=0))

        got = read_unchecked(str(tmp_path))
        assert got is not None and got.run_id == "run-NEW"

    def test_every_displaced_runs_record_is_kept(self, tmp_path):
        """cassini-eqqd: a run's records are kept for as long as its mirror root
        exists (docs/architecture/results-and-identity.md). A preserved record
        is what `cassini status` reads for a run a later one displaced, so
        dropping the oldest turns that run back into UNKNOWN, the loss this
        record exists to close. Twenty runs of one worktree, as
        `lifecycle.launch()` mints their ids: every displaced one keeps its
        own verdict."""
        run_ids = [uuid.uuid4().hex for _ in range(20)]
        for i, run_id in enumerate(run_ids):
            write(str(tmp_path), Manifest(run_id=run_id, wid="sa-eqqd", suites=("unit",), exit_code=i % 2))

        for i, run_id in enumerate(run_ids[:-1]):
            path = tmp_path / cassini_manifest.displaced_name(run_id)
            assert path.exists(), f"run {i} of {len(run_ids)} lost its preserved record"
            got = from_dict(json.loads(path.read_text()))
            assert got is not None and got.run_id == run_id and got.exit_code == i % 2
            assert got.displaced_by == run_ids[i + 1]

    def test_a_write_never_deletes_a_file_no_run_wrote(self, tmp_path):
        """cassini-eqqd: the old bound counted every name starting
        `manifest-displaced-` and ending `.json` and deleted the oldest, so a
        file no run wrote was deleted as if it were a run's record. A write
        removes nothing in the mirror root; the next launch's sweep decides
        what is residue, by `sync.clean_sweep_protects()`."""
        lookalike = tmp_path / "manifest-displaced-notes.json"
        lookalike.write_text('{"kept": true}')
        os.utime(lookalike, (0, 0))

        for _ in range(12):
            write(str(tmp_path), Manifest(run_id=uuid.uuid4().hex, wid="sa-eqqd", suites=("unit",), exit_code=0))

        assert lookalike.exists(), "a write deleted a file whose name only starts and ends like a displaced record"
        assert lookalike.read_text() == '{"kept": true}'

    def test_the_preserved_copy_is_cross_identity_readable(self, tmp_path):
        """Same reasoning as `write()`'s own mode (cassini-qwv9/mn98): a
        record several identities share is useless if only its author can read
        it."""
        write(str(tmp_path), Manifest(run_id="run-OLD", wid="sa-98i4", suites=("unit",), exit_code=1))
        write(str(tmp_path), Manifest(run_id="run-NEW", wid="sa-98i4", suites=(), exit_code=0))

        mode = os.stat(tmp_path / "manifest-displaced-run-OLD.json").st_mode & 0o777
        assert mode == 0o666, oct(mode)


class TestDisplacementStampsAreStatedNotInferred:
    """The additive/tri-state contract every field on this record makes:
    absent reads as None ('this record does not say it was displaced'), never
    as a fabricated stamp."""

    def test_the_stamps_round_trip(self, tmp_path):
        write(
            str(tmp_path),
            Manifest(
                run_id="r",
                wid="sa-aaa",
                suites=("unit",),
                exit_code=0,
                displaced_by="run-NEW",
                displaced_at="2026-09-08T12:33:25.000001+00:00",
            ),
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.displaced_by == "run-NEW"
        assert got.displaced_at == "2026-09-08T12:33:25.000001+00:00"

    def test_a_manifest_predating_these_fields_reads_as_none_not_missing(self, tmp_path):
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.displaced_by is None and got.displaced_at is None

    def test_malformed_stamps_degrade_to_none(self, tmp_path):
        (tmp_path / "manifest.json").write_text(
            json.dumps(
                {
                    "run_id": "r",
                    "wid": "sa-aaa",
                    "suites": ["unit"],
                    "exit_code": 0,
                    "displaced_by": ["nope"],
                    "displaced_at": 17,
                }
            )
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.displaced_by is None and got.displaced_at is None


class TestFinalizedIsStatedNotInferred:
    """cassini-3jj6 D2: the supervisor writes a PROVISIONAL manifest the
    moment its exit code is known, and its FINAL one after the grading steps
    that can still worsen that code. `finalized: false` is the provisional
    record saying so about itself.

    Tri-state, and the third state is load-bearing: absent means 'the record
    does not say', which is every manifest written before this field existed
    and every FINAL write -- neither of which may read as provisional. Only an
    explicit `false` marks a record whose grading never ran."""

    def test_a_provisional_record_says_so(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0, finalized=False))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.finalized is False

    def test_a_manifest_predating_this_field_reads_as_none_not_false(self, tmp_path):
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.finalized is None, "an old record was read as provisional, which its writer never claimed"

    def test_a_malformed_value_degrades_to_none(self, tmp_path):
        (tmp_path / "manifest.json").write_text(
            json.dumps({"run_id": "r", "wid": "sa-aaa", "suites": ["unit"], "exit_code": 0, "finalized": "no"})
        )
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.finalized is None

    def test_the_none_default_round_trips(self, tmp_path):
        write(str(tmp_path), Manifest(run_id="r", wid="sa-aaa", suites=("unit",), exit_code=0))
        got = read_unchecked(str(tmp_path))
        assert got is not None
        assert got.finalized is None
