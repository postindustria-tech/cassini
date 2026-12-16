# Fleet billing contracts

The controller journal is authoritative. `costs.report` reads it through
the fixed controller SSH reader, or locally on the controller. It does not
list providers, probe workers, read cloud credentials, or call Cost Explorer.
`Journal.history()` transports current and canonical/legacy rotated JSON
records with a 64 MiB/250,000 record/4096 file bound and a stable snapshot
check. Malformed records make the report incomplete. Rotation carries are
interpreted only in `transitions.billing_history`, never charged twice.

`billing.py` is a standard-library-only domain module: immutable resource,
usage, charge and report types with Decimal currency arithmetic. Transitions
may import these types while continuing to perform no I/O. `billing_service`
is an application service using the provider and journal ports. Applying
reconcile invokes it under the existing reconcile lock; it cannot grant
deletion authority or change labels. `costs.py` is the reporting use case
called by CLI; wire and render continue to own the output contract.

For builders, both bake cleanup and the stale-builder sweep record the
provider's termination evidence against the exact server generation. Hetzner
uses the successful delete action's finish time. EC2 distinguishes a request
in `shutting-down` from a terminal reading and preserves any earlier compute
stop independently of the resource lifetime. When only the observation time
is available, the report marks the interval as observed. An unconfirmed
request leaves settlement pending.

A stronger builder termination receipt may replace an observed end before
any amount has been priced. Published amounts freeze the billing interval.
An adapter returns exact net USD or EUR catalogue charge components,
rates, rule and provenance. Durable successful charge keys are idempotent;
failed components retry on a later applying look. A whole validated charge
set is one atomic semantic JSONL envelope; an independently appended first
component cannot be mistaken for a completed bill. Envelopes and worker
replies are bounded to 4096 charges and 4 MiB, matching the history reader.
Reports never price.

Resource metadata uses one fill-only merge for exact provider/pool/ID/name
and provider creation time. A closed record can learn missing type, location
and immutable price dimensions while retaining any known charge.
Conflicting known facts are refused and reported.
Provider listing/read facts are captured even when the workload probe fails;
listed-gone resources are included. Sparse legacy receipts cannot cross
multiple generations. AWS CreateFleet's local reply clock stays provisional,
never a guessed LaunchTime generation. Provider-clock create receipts are
journalled before any workload probe. The bounded fixed witness can recover
missing fields of an exact still-readable closed instance; deleted instances
without facts remain unpriced. An earlier unknown compute stop is not erased
by a later GONE clock. Only a complete positive open-to-open stop receipt can
resolve that uncertainty.

Settlement runs after complete controller observations and cleanup. Each
invocation selects at most two resources with a durable fair cursor and a
ten-second total budget. SDK calls run only in a fixed local Python child;
runtime owns its process group, explicit environment and timeout cleanup.
AWS pricing has a secondary eight-SDK-request limit. A killed or malformed
child cannot publish charges; the parent validates the whole response and
appends successful facts. Image backfill writes at most seven daily records
per selected image. No old missing price can starve the next resource.
Historical absence of identity, rate, physical storage size or lifecycle
evidence remains unpriced or unattributed. An observed-gone timestamp can
lag actual provider termination; catalogue totals are not invoice totals.

Run project/canonical initiator metadata rides immutable supervisor labels
through the top wire into journal usage. Instance creator is separate from
run user. Configured `billing_identity` precedes local Git `user.email`;
neither an OS login nor a creator is substituted for missing run identity.
`system:controller` and `system:bake` are explicit automated initiators.
The provider label contains a stable SHA-256-derived identifier; canonical
mapping stays in durable journal/run evidence. No permissions depend on it.

UTC intervals split at run starts, run ends and midnight. Concurrent runs
share each interval equally; idle and bake are separate categories. Money
uses Decimal and 12 fractional currency places with HALF_EVEN rounding;
the last interval receives the residual so totals conserve each charge.
Human display rounds to cents; JSON keeps exact decimal strings. USD and
EUR are always separate and no exchange rate is invented.

Timing is a separate accounting projection (`Report.times`), never derived
from a charge's allocation weight. `elapsed_seconds` sums each run's real
recorded start-to-finish interval, and `allocated_machine_seconds` shares
overlapping machine intervals equally. Two concurrent one-hour runs each
have 3600 elapsed seconds and 1800 allocated machine seconds; a USD1 bill
still assigns USD0.50 to each. Cloud, unpriced cloud and permanent runs use
the same timing calculation. Idle and bake have their own interval totals;
image-storage components have no machine time. Elapsed group totals sum
run durations, so concurrent runs can exceed the server's elapsed clock.

Canonical time rows split at UTC midnight and `--since`, independently of
rate windows, storage components, currencies and price statuses. JSON
`time_rows` exposes these facts once; `groups` carries both explicit timing
fields plus separate currency `amounts` and calculation `statuses`. Machine
shares round to 12 fractional seconds, with the last share receiving the
residual to conserve machine time. Open/unknown ends remain null with `time_status=incomplete`;
pricing's imputed resource end never becomes a run's actual elapsed time.
The human table names both seconds columns. Internal `CostRow.seconds`
retains legacy bookkeeping (cloud component allocation weight, permanent
elapsed bookkeeping) and is not serialized or used for canonical timing.

`computed` means a catalogue calculation, `estimated` also marks an
observation-derived end or Hetzner tariff without historical coverage, and
`unpriced` has no money value. No result is `bill-reconciled` without actual
provider-bill evidence; current reports state `bill_reconciled=false`.

AWS spot history starts at the floor UTC hour of launch, uses the effective
predecessor and all pages of
[DescribeSpotPriceHistory](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeSpotPriceHistory.html),
whose horizon is 90 days. The rate in effect at each UTC hour applies to
that hour's per-second quantity, with a 60-second minimum. A first-hour EC2
interruption waiver requires actual Linux/UNIX product, provider cause and
positive provider end/launch clocks; missing evidence is unpriced, never
assumed zero. EBS has separate provisioned-storage costs. On-demand and root
storage query exact Price List products; terms that start after the observed
lifetime cannot supply a historical rate. Hetzner uses net EUR tariff data
from GET /pricing, started hours and a calendar-month cap. The API does not
provide tariff history, so late pricing cannot claim an invoice match.

Deployment acceptance remains open until an actual day is compared with
AWS billing and the Hetzner invoice. Cost allocation tags need owner
activation. Snapshot/AMI billed storage requires physical/incremental size
and lifecycle evidence; lack of these facts must be shown as incomplete
coverage, never zero. Tax, credits, data transfer and discounts are not
inferable from compute catalogue rates.

Nightly versioned S3 backup is an owner-managed infrastructure prerequisite.
`journal_backup_bucket` and `journal_backup_prefix` name an existing bucket;
the owner must provision versioning and controller PutObject/ListBucket and
client GetObject/GetObjectVersion permissions scoped to the prefix. No name,
bucket, credential, policy application or backup success is invented here.
The current query architecture continues to use the controller, not a local
Mac journal or an implicitly selected S3 copy.

## Done when

| Done when | Test | Bead |
|---|---|---|
| Concurrent runs retain their own elapsed time while sharing machine time. | `tests/test_fleet_cost_duration.py::test_two_overlapping_runs_keep_elapsed_and_share_machine_time` | none |
| Offline captured-schema metadata reaches an actual SDK charge and CLI report. | `tests/test_fleet_pricing_pipeline.py::test_offline_aws_blank_history_fixed_worker_sdk_charge_and_real_cli`, `tests/test_fleet_pricing_pipeline.py::test_offline_hetzner_gone_metadata_real_pricing_sdk_journal_cli` | none |
| Concurrent use and idle conserve each currency's bill. | `tests/test_fleet_costs.py::test_concurrent_usage_and_idle_conserve_bill_separate_from_creator` | none |
| Unknown prices preserve actual run identity and duration. | `tests/test_fleet_costs.py::test_unpriced_server_preserves_known_run_time_project_and_separate_idle` | none |
| The actual fixed controller reader serves CLI grouping without provider calls. | `tests/test_fleet_costs_controller.py::test_actual_cli_remote_reader_outputs_exact_json_and_grouping` | none |
| Finished supervisor identity/time reaches the durable report and bad mappings stay unattributed. | `tests/test_fleet_costs_review_boundaries.py::test_finished_supervisor_real_top_parse_journal_account_roundtrip` | none |
| Torn charge publication cannot become partial success. | `tests/test_fleet_costs_review_boundaries.py::test_torn_envelope_never_publishes_half_success_and_retries` | none |
| Old failures cannot monopolize reconciliation; owned SDK timeouts leave no child. | `tests/test_fleet_pricing_budget.py::test_failed_old_resource_does_not_starve_later_resources`, `tests/test_fleet_pricing_budget.py::test_real_owned_pricing_child_timeout_leaves_no_child` | none |
| Journal pipes cannot block current or rotated history reads. | `tests/test_fleet_costs_review_boundaries.py::test_actual_reader_refuses_current_or_rotated_fifo_without_hanging` | none |
| Fractional provider creation clocks close the exact billed generation. | `tests/test_fleet_costs_review_boundaries.py::test_actual_fractional_provider_reading_journal_settlement_preserves_one_generation` | none |
| Billing records preserve phase, intent and live run links. | `tests/test_fleet_costs_review_boundaries.py::test_billing_metadata_never_changes_phase_intent_or_live_run_links` | none |
| Missing image storage facts remain bounded daily unpriced evidence. | `tests/test_fleet_billing_settlement.py::test_image_backfill_is_bounded_daily_unpriced_and_only_while_witnessed` | none |

## Gaps on `main`

| Gap | Where | Bead |
|---|---|---|
| Actual provider-derived priced controller data and live cost acceptance; offline SDK fixtures are insufficient. | Root operational validation, no live priced proof yet | cassini-2i57.63.12.5 |
| Owner-provisioned versioned S3 backup, nightly copying and verified restore. | Controller deployment/Terraform, no test yet | cassini-2i57.63.5 |
| Live-day AWS/Hetzner bill comparison and physical/incremental image storage coverage. | Operational billing evidence, no test yet | cassini-2i57.63.6 |
