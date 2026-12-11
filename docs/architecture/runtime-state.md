# Runtime state: how cassini observes runs

How cassini learns what is running on a box and turns it into a run's state.
Epics cassini-5kal and cassini-7d5r; the reader is the
[daemon boundary](daemon-boundary.md) (cassini-ry7g).

## Design

### Docker is the source; cassini derives

The daemon records what exists and when it started and stopped. cassini reads
that, derives a run's state from it, and stores nothing it could re-read.

- **The poll is the resync primitive.** `Observer.poll()` asks the box for every
  cassini container, its inspect fields, its log tail, and the daemon's clock in
  one round trip, with CPU, memory, and health on the same trip. The same trip
  reads each exited supervisor's own record from the workdir its label names.
- **Events carry transitions.** A `docker events` subscriber reports what
  changed between polls, so a short-lived failure is not missed. Events
  supplement the poll: they may resolve a `Reading.UNKNOWN` or mark a poll
  stale, and the poll stays the source (cassini-7d5r.2).
- **A long-lived observer is a cache.** Any process that holds state between
  commands resyncs from the poll when it starts, runs under a service manager
  with restart, and costs only a resync when it dies. It never owns admission:
  the box-wide slot limit is a cross-process property that `slots.py` holds
  with `flock`. Run ids stay identities on labels, never counters an observer
  hands out (cassini-7d5r.3).
- **The model stores observations and derives the rest.** `model.RunState`
  holds the observed fields and computes phase, liveness, and readings.
  `model.Reading` is a tri-state, so "could not tell" is a value.
- **A finished run speaks for itself.** The run's manifest records its exit
  code, the number of tests that ran, and any provisioning error. "Finished with
  failing tests" and "the run broke" are told apart from the manifest, never
  from exit codes alone or from log text (cassini-i8uj, cassini-1hgf). The poll
  uses a record only when its run id matches the supervisor's label, so a later
  run's record in the same workdir never speaks for an earlier run.
  `model.RunState.ended` reads `tests_ran`, `killed`, `broke`, or `unknown`. A
  named signal exit reads `killed` even after tests executed; the count remains
  visible, and the signal alone assigns no OOM or reclaim cause. Signal decoding
  and explanations live in `model`, shared by status, top, and the TUI
  (`tests/test_signal_outcomes.py`, cassini-0gwu). `runs[].phase`
  keeps `failed` for any known nonzero exit, and `top --once` carries `ended`
  beside it. Measured on worker-a-vm on 2026-11-23, with 42 containers and 3
  exited supervisors: reading the records costs no docker call, 35 ms on the box,
  and 2.1 KB of a 43.7 KB reply.
- **Liveness has one definition.** `model.PollStatus.is_live()` answers whether
  a worktree has a live run, from one poll; no caller combines two checks.
  `state.is_live()` polls once and asks it, and a kill asks it after its
  removals.

### One reader

Only the daemon boundary's `Observer` issues Docker reads. The poll, the reaper's
listings, and every status command read through it.

### Ownership is read

A resource's owner comes from its labels, and a run's compose containers resolve
through the kind of the run that created them. When neither resolves an owner,
the resource is "unattributed". See
[Derived expiry and run-scoped sidecars](derived-expiry-and-run-scoped-sidecars.md).

### What the user sees

`cassini stats` is the interactive view (textual). `cassini top --once` and
`--history` render the same rows with `rich` for scripts and logs. Both render
`top.rows()`; neither derives its own state. A run id on screen resolves back to
the run it names.

`cassini stats` draws the runs table transposed: one column per run, headed by
its run key, and one row per field. It has one layout; when the runs do not fit
the screen width, the table scrolls sideways. An action on the selected run,
such as `k` to kill it, finds the run by its `model.RunKey`, never by its
position.

### Adopting events

The measured verdict is **proceed with an additive events supplement**
(cassini-7d5r.2). Keep complete polls as the resynchronization source, and keep
uncertainty across restart or subscription gaps. This is permission to design
and prove the supplement; it does not install a runtime observer or transfer
admission/deletion authority to an event stream.

The Nov 25–Dec 3, 2026 capture covers about 8.16 days on each of worker-a-vm
and worker-vm. The subscriber in `scripts/events_spike/` records its own
polls alongside container and network events, including compose containers
that lack Cassini owner labels. The earlier label-filtered August capture
had no matching poll history and cannot support this comparison.

| Observation | worker-a-vm | worker-vm | Both |
|---|---:|---:|---:|
| Polls | 11,756 | 11,756 | 23,512 |
| Incomplete polls | 25 | 2 | 27 |
| Start/die/destroy transitions in Cassini's view | 7,318 | 1,353 | 8,671 |
| Report-scored transition nonwitnesses (see scoring caveat below) | 2,121 | 617 | 2,738 |
| Supervisor exits | 77 | 52 | 129 |
| Supervisor exits never witnessed before supersession | 15 | 6 | 21 |
| Container die transitions | 2,548 | 453 | 3,001 |
| Die transitions witnessed by a poll | 483 | 68 | 551 |
| Daemon-restart gaps | 0 | 1 | 1 |

The 60-second polling cadence explains the delay: among witnessed supervisor
exits the combined median was 30.633 seconds, the 90th percentile 54.514
seconds, and the maximum 60.267 seconds. An independent raw-record audit,
without importing the report, reproduced all 129 supervisor classifications:
108 witnessed and 21 superseded before the next poll of any completeness.
These exits mix 76 full-run and 53 ad-hoc test supervisors; the 21 missed exits
split into 15 full-run and 6 test supervisors. They are observations of exits,
not evidence of lost runs or user-visible failures. This validated supervisor
subset supports the verdict.

The broader 2,738 nonwitnesses are the report's scores, not an audited count of
genuinely missed transitions. Among them, 35 Example start events have the same
container present in later polls but fail the scorer's fixed one-second
timestamp tolerance: `StartedAt` precedes the event by 1.000134–1.192539
seconds. Of those, 33 have later running rows and two have only exited rows;
two containers remain running through all 28 subsequent polls. Correlating
container generations is a separate scorer correction (cassini-7d5r.4).
The original scores are retained in the measurement summary with this caveat.
The 551 die witnesses include 550 witnesses from complete polls and one
positive row in an incomplete poll. A present row can witness a transition; absence from an
incomplete poll cannot prove destruction.

All 27 incomplete polls occurred while the event stream was unbroken. The
report counted 20 event-view containers that those readings lacked. The
reverse check found no observed appeared/vanished/stopped/started transition
between complete polls without its corresponding event in this capture.
These observations support a supplement, not a proof of lossless delivery.
One 3.014-second Hetzner daemon-restart gap remains explicitly unknown.

Capture validity: three source files per host, 321,314,128 source bytes in
all, copied as bounded file-descriptor prefixes while collectors continued.
All raw and complete-line input hashes were checked; no partial tail was
removed. The existing report found zero torn lines, unparsed lines, malformed
events, duplicate events, or replayed events. Its largest poll-end versus
daemon-observation difference was 19.390 seconds on Example and 5.240 seconds
on Hetzner; this includes observation/collection delay and is not an NTP
measurement. The summed 1,410,611.057 seconds is **host-seconds** across both
captures, not a 16-day wall-clock experiment.

Reproduce the scores with `python -m scripts.events_spike.report LOG [LOG]
--json`, including each log's numbered rotations. Raw captures remain private
operator evidence, not repository fixtures. The report's scoring behavior is
covered by `tests/test_events_spike_report.py`; counts above also have the
independent audit. The [measurement summary](../measurements/events-spike-2026-12-03.json)
retains the counts, independent audit and source-prefix hashes; raw captures
remain private operator evidence linked from the measurement Bead. The recorded verdict is
complete only after independent evidence review.

## Done when

Runtime state is done when every line names a passing test and the gaps table
is empty:

| Done when | Test | Bead |
|---|---|---|
| A failed listing never reads as an empty one. | `tests/test_lifecycle.py::TestASwallowedReapFailureIsNamedNotSilent::test_a_caller_can_tell_failure_from_an_empty_reap`, `tests/test_lifecycle.py::TestASwallowedReapFailureIsNamedNotSilent::test_a_failed_ps_listing_is_not_read_as_an_empty_reap` | none |
| Every status command makes one poll round trip. | no test yet | cassini-4xff |
| A poll never waits on `docker stats` sampling. | no test yet | cassini-4xff |
| Nothing persists a fact the daemon can supply. | no test yet | cassini-5kal |
| An exited container whose output the poll did not read reports `UNKNOWN`, not `NO`. | `tests/test_reached_work_after_teardown.py::TestACompletedRunWhoseSupervisorExited::test_a_finished_torn_down_run_does_not_read_never_reached_work` | none |
| A sidecar's or network's owner comes from its labels, never from start time. | no test yet | cassini-rmo4.4 |
| The `top --once` JSON keeps `reachable` and `poll_complete`, which the fleet's probe reads. | `tests/test_one_status_derivation.py::test_status_top_and_stats_report_the_same_reachability_completeness_and_health` | none |
| The `top --once` JSON keeps `runs[].phase`. | `tests/test_a_finished_run_says_how_it_ended.py::TestASuiteWithFailuresFinished::test_the_json_keeps_phase_and_adds_the_ending` | none |
| The `top --once` JSON keeps `runs[].kind`. | no test yet | cassini-5kal |
| A second repository runs from its own profile and compose file with no change to cassini. | `tests/test_per_repo_facts.py::TestASecondRepoBringsItsOwnFacts::test_its_own_suite_names_are_accepted`, `tests/test_per_repo_facts.py::TestASecondRepoBringsItsOwnFacts::test_its_ids_cannot_collide_with_salesagents` | none |
| The stats app's poll is bounded, and the app shows the poll's age. | no test yet | cassini-cuve |
| A liveness transition between two polls is reported. | no test yet | cassini-7d5r |
| A restarted events subscriber recovers its state from a poll, so an observer can die without losing a fact. | no test yet | cassini-7d5r |
| Whether to adopt events is decided from divergence data recorded on a real box. | Nov 25–Dec 3 measurement and independent raw-record audit above; scoring: `tests/test_events_spike_report.py::test_q3_supervisor_exits_and_how_long_each_went_unwitnessed` | none |

## Gaps on `main`

The following gaps separate `main` from the design:

| Gap | Where | Bead |
|---|---|---|
| `reconcile()` polls twice per call: `is_live()`, then `_note_source_disagreement()`. | `main.py` | cassini-4xff |
| Every poll pays `docker stats --no-stream`, which takes 2.8 seconds to sample. | `daemon.py` (`Observer.poll()`) | cassini-4xff |
| `state._group()` picks the owner of a sidecar or network by start time. | `state.py` | cassini-rmo4.4 |
| No events subscriber. | none | cassini-7d5r |

## Order

Events come after the daemon boundary, so the subscriber is an `Observer` method
from the start, and after run-scoped sidecars (cassini-rmo4.4), so a sidecar's
events carry a run id.
