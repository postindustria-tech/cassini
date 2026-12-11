# Derived expiry and run-scoped sidecars

How long a Docker resource may live, who owns it, and when the reaper removes
it. Epic cassini-rmo4 (children cassini-rmo4.2, cassini-rmo4.3, cassini-rmo4.4,
and cassini-02cw), under cassini-5kal.

## Design

### Expiry is derived, never stamped

A resource's expiry is a Docker timestamp plus a policy constant, evaluated when
someone asks:

- A living resource expires at `State.StartedAt` plus its role's TTL
  (`labels.TTL_BY_ROLE`).
- A stopped resource expires at `State.FinishedAt` plus `CORPSE_TTL`, a shorter
  deadline. Both deadlines read the same source, Docker's own state, and both
  compare as datetimes.
- A network has no `State.StartedAt`. Its expiry derives from `.Created`, which
  `docker network inspect` reports with nanoseconds
  (`2026-11-22 14:29:19.631821515 +0000 UTC`), so it needs its own parser.
- No label carries a deadline, so no deadline can freeze at creation or outlive
  the facts it was computed from.

### Labels record identity, not policy

A label holds what a resource is: its owner, role, worktree, and run id. Those
facts never change after creation, so a label is the right place for them.
`labels.build()` stamps what it is given and refuses nothing by role. The rule
that a recorded test world never carries a state production cannot produce
lives in the capture code (`tests/capture.py`), not in `build()`.

### Sidecars belong to one run

- `ensure_sidecar()` takes the id of the run that owns the sidecar and names the
  database container and its network uniquely per run:
  `{wid}-{run_id[:8]}-pg` and `{wid}-{run_id[:8]}-net`, started with `--rm`.
- Every path that creates a sidecar removes it in a `finally` block, whatever
  the run's exit code: `run_slice_supervised()` for a slice, and the full run's
  own published-port sidecar in `supervisor.py` (cassini-j4a4).
- A run's sidecar has no exemption from age-based reaping; it gets the same TTL
  as any run-scoped resource.
- The cost is a cold Postgres on tmpfs per run, paid only by suites that need a
  database. Measure it before quoting a figure.

### Ownership is read, never guessed

A resource cassini creates carries its real `cassini.run-id`. A target
repository's own compose containers carry no cassini label, and they resolve
through the kind of the candidate run: only a full run (`Kind.RUN`) creates a
compose stack. When neither read resolves an owner, the resource is reported
"unattributed", never assigned to the most recent run.

### The reaper's scope

The reaper removes only Docker resources it can prove cassini owns. It never
sweeps processes or cgroups that Docker does not know: when a daemon dies, its
orphaned processes belong to the daemon's service manager (see
[Topology](topology.md)). The reaper is cassini's own code, a pure function from
candidates to decisions (`reaper.plan()`), because Docker's label filters are
exact-match and AND-only and cannot express a deadline.

## Done when

Derived expiry and run-scoped sidecars are done when every line names a passing
test and the gaps table is empty. The cassini-rmo4.2 lines name their tests;
the others have none on `main` yet. Where the
`arch/runtime-state` branch holds a reference test (`2fc8dc5`, `b30f6f6`,
`a3a5523`, `4363c47`), the line names it. Read one with
`git show arch/runtime-state:tests/<file>`. That branch predates `main`'s reaper
work in cassini-ay66, cassini-u4ku, and cassini-5ffi, so write the code fresh
against `main` and use the branch as reference only.

| Done when | Test | Bead |
|---|---|---|
| A label does not decide a slice's expiry. | `tests/test_reaper.py::TestRunScopedResourcesGoByAgeAlone::test_a_stamped_label_does_not_decide_a_slices_expiry`, `tests/test_a_slice_reaped_at_its_ttl_says_so.py::TestASliceKilledPastItsExpiryIsReportedAsReapedAtItsTtl::test_the_record_names_the_derived_expiry_and_not_the_label` | cassini-rmo4.2 |
| An expired label does not condemn a resource whose derived expiry is in the future. | `tests/test_reaper.py::TestADerivedExpiryOverridesTheLabel::test_an_expired_label_does_not_condemn_a_resource_whose_derived_expiry_is_in_the_future` | cassini-rmo4.2 |
| An unexpired label does not spare a resource whose derived expiry has passed. | `tests/test_reaper.py::TestADerivedExpiryOverridesTheLabel::test_an_unexpired_label_does_not_spare_a_resource_whose_derived_expiry_has_passed` | cassini-rmo4.2 |
| A missing start time is never treated as expired, even with a stale label. | `tests/test_reaper.py::TestADerivedExpiryOverridesTheLabel::test_a_missing_start_time_is_never_treated_as_expired`, `tests/test_reaper.py::TestADerivedExpiryOverridesTheLabel::test_a_missing_start_time_is_never_treated_as_expired_even_with_a_stale_label` | cassini-rmo4.2 |
| The reaper never condemns a resource it does not own, whatever its labels claim. | `tests/test_reaper.py::TestItNeverTouchesWhatItDoesNotOwn::test_a_foreign_resource_is_never_condemned_whatever_its_labels_claim` | cassini-rmo4.2 |
| A resource that cannot exit is never judged on an exit time: a network's absent start and finish times stay absent. | `tests/test_reaper.py::TestTheReaperCanSeeNetworks::test_a_networks_start_and_finish_stay_absent_and_its_own_creation_is_read`, `tests/test_reaper.py::TestANetworkIsNeverJudgedAsACorpse::test_a_live_runs_network_survives_even_at_a_zeroed_corpse_ttl` | cassini-rmo4.2 |
| A network's expiry is judged by its own `.Created` clock, not by `CORPSE_TTL`. | `tests/test_reaper.py::TestANetworkIsNeverJudgedAsACorpse::test_a_networks_expiry_is_its_own_creation_plus_its_ttl_whatever_corpse_ttl_says` | cassini-rmo4.2 |
| On a real daemon, the shipped thresholds condemn an idle network and spare a fresh sidecar that carries a stale label. | `tests/test_scenario_reap.py::test_the_shipped_thresholds_condemn_the_idle_network_and_spare_a_fresh_sidecar_despite_its_stale_label` | cassini-rmo4.2 |
| `labels.build()` has no role-dependent refusals: a worktree-scoped resource accepts a run id, a branch, and the other run facts, and a run-scoped resource without a run id is accepted. | no test yet; reference `test_labels.py` `test_a_worktree_scoped_resource_now_accepts_a_run_id`, `test_a_worktree_scoped_resource_now_accepts_a_branch`, `test_a_worktree_scoped_resource_now_accepts_it`, `test_a_run_scoped_resource_without_a_run_id_is_no_longer_refused` | cassini-rmo4.3 |
| `ensure_sidecar()` requires the run id that owns the sidecar, and the sidecar and its network carry it. | no test yet; reference `test_lifecycle.py` `test_ensure_sidecar_requires_the_run_id_that_owns_it`, `test_the_sidecar_and_its_network_are_labelled_with_the_real_run_id`, `test_the_sidecar_joins_the_network_named_for_the_same_worktree_and_run` | cassini-rmo4.4 |
| Two concurrent runs of one worktree get two distinct sidecars. | no test yet; reference `test_lifecycle.py` `test_two_concurrent_runs_of_the_same_worktree_get_two_distinct_sidecars` | cassini-rmo4.4 |
| `kill` removes the run's own sidecar, and the listing and attribution show it. | no test yet; reference `test_kill_reaches_a_slices_work.py` `test_kill_also_removes_the_runs_own_sidecar`, `test_the_cli_listing_includes_the_slice_and_its_sidecar`, `test_the_sidecar_appears_in_the_attribution` | cassini-rmo4.4 |
| Clean-up at start treats a previous run's sidecar as stale and never the current run's. | no test yet; reference `test_clean_at_start.py` `test_a_sidecar_from_a_previous_run_is_stale`, `test_the_current_runs_own_sidecar_is_never_stale` | cassini-rmo4.4 |
| An expired sidecar is reaped like any other run-scoped resource. | no test yet; reference `test_reaper.py` `test_an_expired_sidecar_is_reaped_like_any_other_run_scoped_resource` | cassini-rmo4.4 |
| `state._group()` holds no recency or count heuristic: a sidecar with nothing else of its run visible is idle, and a concurrent slice never claims a full run's compose containers. | no test yet; reference `test_state.py` `test_a_sidecar_with_nothing_else_of_its_run_visible_is_idle`, `test_a_concurrently_live_slice_never_wins_a_full_runs_own_compose_containers` | cassini-rmo4.4 |
| The full run's sidecar is removed when the full run ends. | no test yet | cassini-rmo4.4 |
| The label schema has no `expires-at`. | no test yet | cassini-02cw |

## Gaps on `main`

The following gaps separate `main` from the design:

| Gap | Where | Bead |
|---|---|---|
| `labels.build()` refuses five field combinations by role, and `tests/test_labels.py` pins those refusals. | `labels.py` | cassini-rmo4.3 |
| Sidecars are warm and shared per worktree, and the reaper protects them with `protected_wids` and attachment counts. | `lifecycle.ensure_sidecar()`, `reaper.py` | cassini-rmo4.4 |
| `state._group()` picks the owner of a sidecar or network by start time. | `state.py` | cassini-rmo4.4 |
| The label schema still has `expires-at`. | `labels.py` | cassini-02cw |

## Order

Build this after the [daemon boundary](daemon-boundary.md) (cassini-ry7g.1).
The expiry and sidecar code is the code the boundary moves behind `Observer` and
`Mutator`, so written after it, it uses typed reads from the start. Within the
epic: cassini-rmo4.2, then cassini-rmo4.3, then cassini-rmo4.4, then
cassini-02cw.
