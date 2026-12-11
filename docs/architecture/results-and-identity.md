# Results and identity

How cassini names a run, binds every artifact to it, and decides what a run's
results say.

## Design

### A run's identity is its run id

- **The launch mints the run id and returns it.** `lifecycle.launch()` returns
  `Launched(name, run_id)`, so the process that started a run never has to find
  it again by matching a poll (cassini-c5h1).
- **Every artifact carries the run id of the invocation that produced it.** The
  manifest, the run-started marker, and a slice's junit report are keyed by run
  id. A result without a run id can be misread as fresh.
- **Ownership questions read the identity.** `manifest.read_verified()` checks a
  record against the run id the caller expects and raises on a mismatch. Never
  answer "does this belong to this run" from timing, file existence, or a
  boolean (bd memory `cassini-shared-directory-no-ownership-marker`).
- **A display string round-trips as an identity, or is visibly a different
  type.** `model.RunKey(wid, run_id)` is the one run key: the screen shows `wid:`
  and eight hex characters, every command resolves that prefix back to the run,
  and a prefix two runs share is refused with both full ids named.
- **A run's placement is recorded at launch, keyed by run id.** When runs can
  land on different machines, `status`, `fetch`, `follow`, `logs`, and `kill`
  route by the run's recorded placement, through one resolver,
  `main.resolve_run_host`. A placement never changes after launch, so the record
  cannot go stale. A record keyed by worktree alone collides when two runs of
  one worktree land on different machines.

### A run's record speaks for it

- **The manifest is the run's own statement** of its exit code, the number of
  tests that ran, its suites, and any provisioning error. Readers derive verdicts
  from it.
- **No verdict without a witness.** A full run that graded nothing is never
  green, and a slice that produced no report says so instead of claiming a
  verdict (cassini-s9p9).
- **A run whose supervisor dies still has an identity.** The supervisor writes
  `run-started.json` before anything else, and `cassini status` names a run that
  started but left no record (cassini-cuhw). The marker is a
  different record type from the manifest, never reads as a finished run, and
  survives the next launch's clean-up.
- **The next launch's clean-up keeps every run's records.** The sweep of the
  mirror root removes sync residue and nothing a run wrote: the manifest, the
  run-started marker, the displaced records, the slice reports, the
  supervisor's run log and image-events log, and the latest-run pointer.
  `sync.clean_sweep_protects()` spares them by cassini's own rule, never by the
  target repository's ignore rules. One rule covers every per-run file: the
  slice reports, the displaced records, the run logs and the image-events logs.
  Such a file is spared only when its whole name is the prefix, a run id as
  `lifecycle.launch()` mints it, and the suffix, at the top of the mirror root,
  so a lookalike that a repository or an older sync left there, such as a file
  under a directory named like a slice report, is still removed (cassini-p1dx,
  cassini-3y1j).
- **A run's records are kept for as long as its mirror root exists.** Retention
  is one rule for every record above, not a bound per file. The reaper's TTL
  does not reach them: the reaper acts on the Docker resources it owns, and a
  file's age cannot tell a live run's log from a dead run's. Nothing else
  removes them either: `manifest.write()` used to keep only the newest ten
  displaced records, so `cassini status` lost the verdict of an older displaced
  run, and the bound deleted any file whose name began and ended like one
  (cassini-eqqd). On 2026-11-23 the busiest box, worker-a-vm, held 121 run logs
  in 10 MB beside 155 MB of slice reports. Its 525 displaced records, capped at
  ten per mirror root, held 400 KB, about 0.8 KB each. At one displaced record
  per run, the 1046 runs whose slice reports and run logs it holds come to
  under 1 MB, so no kind of file gets a bound.
- **A death is named by its cause when the evidence exists.** A slice that the
  reaper removed at its TTL says so, with the expiry time, instead of a guess
  at the OOM killer (cassini-fcfa).

### The runner owns its reports

The target repository's runner writes the suite reports, so the runner makes
them durable. salesagent writes each suite's JSON report straight into the
bind-mounted per-run results directory, so no supervisor death can lose it
(cassini-aixo). cassini's side is diagnostic: it names what was lost.

### One verdict, many renderers

A decision, such as what a kill did, is a record built once. `kill.kill_run`
returns a `Killed` record whose verdict holds the outcome and every line of
text, the spared stack included; `cassini kill` and the stats TUI render it, and
neither derives its own message. A renderer chooses the channel, never the
verdict.

## Done when

Results and identity are done when every line names a passing test and the gaps
table is empty:

| Done when | Test | Bead |
|---|---|---|
| A manifest names its run, so results from another run are detectable. | `tests/test_manifest.py::TestAReportNamesItsRun::test_results_from_a_different_run_are_detectable` | none |
| `manifest.read_verified()` refuses a record from another run. | `tests/test_manifest.py::TestReadVerifiedDistinguishesMissingFromMismatched::test_a_mismatched_expected_run_id_raises_manifestrunmismatch`, `tests/test_a_finished_run_says_how_it_ended.py::TestNoRecordMeansUnknown::test_a_record_naming_another_run_is_not_this_runs` | none |
| A run's log names its run on its first line. | `tests/test_a_log_names_the_run_it_belongs_to.py::TestThePersistedArtefactNamesItsOwnRun::test_the_first_line_of_the_teed_log_names_the_run` | none |
| A shown run key resolves to its run, and a prefix two runs share is refused. | `tests/test_a_shown_run_id_resolves.py::TestTheShownRunIdResolvesToTheRunItNames::test_every_live_view_run_cell_resolves_to_its_own_row`, `tests/test_a_shown_run_id_resolves.py::TestTheShownRunIdResolvesToTheRunItNames::test_a_kill_is_refused_on_a_prefix_two_runs_share` | none |
| `cassini status` names a run whose supervisor died before it wrote a record. | `tests/test_a_run_whose_supervisor_dies_says_so.py::TestTheKilledRunIsNamedAsStartedWithNoRecord::test_a_bare_status_says_the_run_started_and_its_supervisor_died` | none |
| A displaced run still reads its own preserved record. | `tests/test_scenario_a_finished_run_reads_its_record.py::test_a_displaced_run_reads_its_own_preserved_record` | none |
| `cassini kill` and the stats TUI show the one verdict the kill returned. | `tests/test_one_kill_verdict.py::TestCassiniKillPrintsTheVerdict::test_every_line_of_the_verdict_is_printed_and_the_exit_code_follows_it`, `tests/test_stats_app.py::TestTheTuiRendersTheKillsOneVerdict::test_the_toast_is_the_verdict_cassini_kill_prints` | none |
| On a real box, a run whose supervisor is killed mid-run keeps the reports of its finished suites. | no test yet | cassini-aixo |
| A run killed by a signal after its tests ran does not read as finished. | no test yet | cassini-0gwu |
| A run whose ending is unknown never shows in green. | no test yet | cassini-vdc8 |
| A finished run's cell says how many tests failed. | no test yet | cassini-tz3m |
| A run's placement is recorded at launch, keyed by run id, so two runs of one worktree on different machines keep their own machines. | `tests/test_fleet_routing.py::TestTwoFullRunsOfOneWorktreeOnTwoMachinesKeepTheirOwnMachines::test_each_named_run_is_read_on_its_own_machine`, `tests/test_fleet_routing.py::TestTwoFullRunsOfOneWorktreeOnTwoMachinesKeepTheirOwnMachines::test_kill_of_a_named_run_stops_that_run_on_its_machine` | none |

## Gaps on `main`

The following gaps separate `main` from the design:

| Gap | Where | Bead |
|---|---|---|
| salesagent copies suite reports out of a Docker volume only after every suite, in the supervisor's shell, so a supervisor death loses all of them. | salesagent `run_all_tests.sh` | cassini-aixo |
