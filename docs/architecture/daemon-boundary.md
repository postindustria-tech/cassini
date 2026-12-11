# Daemon boundary: an observer and a mutator instead of ambient docker access

How cassini code is allowed to talk to Docker. Epic cassini-ry7g (children
cassini-ry7g.1 to cassini-ry7g.5). [Runtime state](runtime-state.md) and
[Derived expiry](derived-expiry-and-run-scoped-sidecars.md) build on it.

## Why

A module-level function that takes a raw argument list, such as
`runtime.docker_cli(args: list[str])`, is ambient authority: any module reaches
the daemon with one import, and nothing separates a read from a write. Moving
call sites into one module does not hold, because the next feature needs one
`inspect` and the function is one import away. Seven tickets that each moved
call sites into one place decayed this way. The capability itself has to
become impossible to reach.

## Design

1. **One module speaks Docker's command line.** `cassini/daemon.py` holds the
   only argument-list entry point, `_cli`, private to that module
   (cassini-ry7g.1).
2. **Reads go through an `Observer`.** It is the only code that runs a read verb
   (`inspect`, `ps`, `port`, `images`, `logs`, `events`) and returns typed
   answers. A failed read is a different type from an empty one: `Listing` and
   `ImageInspect` carry a `failed` property, so "the daemon refused" never reads
   as "nothing there".
3. **Writes go through a `Mutator`** whose arguments are references the process
   resolved from a daemon answer: `ContainerRef`, `NetworkName`, `ImageRef`. A
   caller obtains a reference only from an `Observer` answer or from the
   `Mutator` call that created the thing, because the constructor refuses any
   caller outside `daemon.py`, so it cannot name a container it did not
   resolve. A `NewType` alone is checked only statically and does not give this
   property. A create's inputs (the new container's name, the network it joins,
   the image it runs) are names, because the create is what makes or resolves
   them, and it returns the reference. One write takes a name the caller
   composed, and says so: `Mutator.remove_leftover_container()` removes a
   container an earlier run may have left under a name, before a create by
   that name or when a create never returned.
4. **`lifecycle.py` receives a mutator and no observer.** Its functions take
   `model.Observation` and `model.RunState` as parameters, so nothing in their
   scope produces an observation (cassini-ry7g.2).
5. **`main.py` constructs each capability once per invocation and passes it
   down** (cassini-ry7g.3).
6. **The linter enforces the boundary.** Ruff's `TID251` (banned imports)
   refuses `cassini.daemon._cli` outside `daemon.py`, and the deleted
   `cassini.runtime.docker_cli` and docker-py everywhere, by import or by
   attribute, and `SLF001` refuses private access across modules, for tests
   too. `TID251` also refuses `daemon.observer()` and `daemon.mutator()`: an
   entry point marks each line that builds a capability with
   `# noqa: TID251`, which lifts that line alone, and tests build them
   through `tests/capabilities.py` (cassini-ry7g.3). Enforcement runs in the
   lint step of `make quality`, before any test. The guard tests the linter
   makes redundant are deleted (cassini-ry7g.4), and a ratchet holds raw
   references at zero (cassini-ry7g.5).
7. **Refusal behaviour is unchanged.** `_cli` calls `runtime.verified_daemon()`
   before every invocation and raises `DaemonRefused` for reads and writes alike
   (cassini-4ly5).
8. **`Observer` methods land with their call sites.** A method exists only when
   code calls it, because `test_every_constant_has_a_reader` forbids a producer
   without a consumer. The full set, 22 observer methods, is in cassini-ry7g.1's
   notes.

9. **Shell execution is private too.** `runtime._run_remote()` belongs only
   to `runtime.py` and `daemon.py`. Ruff refuses it and the removed public
   `run_remote` / `ssh` aliases from consumers. Host operations accept data:
   paths, slot arguments, a cap or a controller reader request; their
   fixed scripts live in runtime. Paths are quoted even when expanding `~/`.
   `Observer.poll(include_host=True, include_disk=True)` chooses fixed host probes
   on the same round trip and accepts no caller-supplied prefix.
10. **The fleet bake has a distinct builder capability.** `daemon.Builder`
    owns the fresh builder's three fixed Docker operations: probe,
    supervisor image build and fingerprint check. A probe binds a typed
    `BuilderEndpoint` to the explicit host, its SSH user's local rootless socket,
    daemon Name and daemon ID, and requires `name=rootless` in SecurityOptions.
    Runtime owns the shared shell expression deriving the remote user's uid.
    The `rootless` context must address that local socket. Build and check
    reverify those facts with a 30-second bound and use the explicit endpoint,
    so context changes cannot redirect an operation. Their identity is carried
    per build, never cached under another host or inferred from the workload
    daemon. The initial wait retains its caller's budget, and source cleanup
    still runs on refusal after shipment. `fleet/context.py` constructs
    it once and injects it into the existing `SupervisorBuild` adapter. It
    addresses the builder explicitly; invocation operations keep their
    existing verified endpoint and daemon pin. Controller journal/archive
    reads ship fixed bundled stdlib readers with JSON data, never caller code.

11. **Detached preparation is also a fixed operation.**
    `runtime.start_preparation(PreparationRequest(...), lock_fd=..., log_path=...)`
    owns its Python executable, source and `run` subcommand. A request holds
    worktree/run identity, literal repository arguments and a fleet wait value;
    it cannot select a process or supply source/environment. Runtime inherits
    the invocation environment and stamps the existing worker identity keys.
    The same inherited flock, new session, private log and completion/error
    callback preserve preparation handoff and cancellation.

12. **Central ingestion uses fixed request operations.**
    `controller.read_completed_inventory` sends JSON data to the bundled
    worker inventory. `controller.ingest` accepts machine name, provider
    server ID and final-fence flag; runtime owns the deployed executable
    search and `fleet ingest` command. Neither accepts caller argv, code or
    environment. Both retain bounded, noninteractive SSH and exact response
    identity checks before worker deletion. The journal reader merges legacy
    and canonical rotation namespaces and reads each physical file once.

The boundary covers the `cassini/` package's Python modules. Provisioning
resources call `docker` directly, wherever they live: a fleet server's idle
guard in `cassini/fleet/cloud-init.yaml`, which is inside the package as a
resource the bake ships but runs on the box as root, and scripts and
provisioning files outside the package, such as a permanent box's cloud-init.
They are not modules of the boundary's language, and no capability of the
package reaches them.

## Done when

The boundary is done when every line names a passing test and the gaps table
is empty:

| Done when | Test | Bead |
|---|---|---|
| No module outside `daemon.py` names the raw entry point, and `ruff check` refuses one in the package and in a test. | `tests/test_guards_raw_daemon_entry_point.py::test_the_package_names_the_entry_point_nowhere_but_daemon_py`, `tests/test_guards_raw_daemon_entry_point.py::TestTheRatchetSeesWhatItClaims::test_ruff_refuses_the_entry_point_in_the_package`, `tests/test_guards_raw_daemon_entry_point.py::TestTheRatchetSeesWhatItClaims::test_ruff_refuses_the_entry_point_in_a_test_that_is_not_exempt` | none |
| The test files exempt from that rule only shrink, and none references the entry point more than recorded. | `tests/test_guards_raw_daemon_entry_point.py::test_the_tid251_exemption_lists_only_the_recorded_files`, `tests/test_guards_raw_daemon_entry_point.py::test_each_exempt_file_references_the_entry_point_no_more_than_recorded` | none |
| No test replaces `daemon._cli`: `SLF001` has no exemption for `tests/`. | no test yet | cassini-3f38 |
| Every `Observer` method returns a typed answer that tells a failure from an empty result. | no test yet | cassini-ry7g |
| A write takes a resolved reference, never a plain string. | `tests/test_daemon_references_are_resolved.py::test_a_caller_cannot_build_a_reference_from_a_string`, `tests/test_daemon_references_are_resolved.py::test_a_mutator_write_refuses_a_plain_string` | none |
| `lifecycle.py` holds no observer. | `tests/test_guards_lifecycle_holds_no_observer.py::test_no_lifecycle_function_takes_an_observer`, `tests/test_guards_lifecycle_holds_no_observer.py::test_no_lifecycle_class_holds_an_observer` | none |
| Only the entry points build a capability, and `ruff check` refuses one built anywhere else. | `tests/test_guards_capabilities_built_only_at_entry_points.py::test_only_the_entry_points_build_a_capability`, `tests/test_guards_capabilities_built_only_at_entry_points.py::test_nothing_outside_daemon_py_calls_the_capability_classes`, `tests/test_guards_capabilities_built_only_at_entry_points.py::TestTheGuardSeesWhatItClaims::test_ruff_refuses_building_a_capability_below_an_entry_point` | none |
| A command builds each capability once and hands it down. | `tests/test_capabilities_are_built_once_and_handed_down.py::test_cassini_kill_builds_each_capability_once_and_hands_it_down`, `tests/test_capabilities_are_built_once_and_handed_down.py::test_cassini_reap_builds_each_capability_once_and_hands_it_to_every_step` | none |
| Importing docker-py fails lint. | `tests/test_guards_raw_daemon_entry_point.py::TestTheRatchetSeesWhatItClaims::test_ruff_refuses_a_second_client_library` | none |
| The poll script has no home but `daemon.py`. | `tests/test_guards_raw_daemon_entry_point.py::TestThePollScriptHasNoHomeButDaemonPy::test_ruff_refuses_the_script_outside_daemon_py` | none |
| Raw shell transport is private to runtime/daemon, public aliases are absent, and a poll accepts no shell prefix. | `tests/test_host_operations_boundary.py`, `tests/test_guards_raw_daemon_entry_point.py::test_only_daemon_internals_can_name_the_private_shell_transport`, `tests/test_guards_raw_daemon_entry_point.py::test_raw_shell_transport_has_no_second_home_or_string_escape` | cassini-ry7g.7 (implemented; review/integration pending) |
| The write-side queries cassini issues are the ones recorded against a real daemon. | `tests/test_write_side_queries.py::test_the_query_cassini_issues_is_the_query_it_was_recorded_issuing` | none |
| A refusal from the daemon reads the same through the boundary. | `tests/test_daemon_refused_reporting.py::TestContainersDegradesCleanlyOnARefusal::test_a_genuine_handshake_refusal_is_reported_not_raised`, `tests/test_daemon_refused_reporting.py::TestFollowDegradesCleanlyOnARefusal::test_a_genuine_handshake_refusal_is_reported_not_raised` | none |

## Gaps on `main`

The following gaps separate `main` from the design:

| Gap | Where | Bead |
|---|---|---|
| Tests are exempt from `SLF001`, so they can fake `daemon._cli`. `TID251` refuses an attribute reference to it in every test file except `tests/capture.py` and `tests/test_write_side_queries.py`, but `monkeypatch.setattr(daemon, "_cli", ...)` names it as a string that no lint rule reads. The exemptions end when those tests move onto recordings. | `pyproject.toml`, `tests/` | cassini-3f38 |
| The fleet's placement writes `REMOTE_TEST_HOST` through `main._pin_host`, the one write of the environment outside an entry point's preamble. `main.resolve_run_host()` composes the value a host comes from, and once each capability is built from a host instead of the environment, `_pin_host` goes; until then the fleet's `fleet/placement.py` and the per-run preamble are the two callers of one write. | `main.py`, `fleet/placement.py` | cassini-ry7g.3 |

## Order

The boundary comes first in the runtime-state work: before the expiry and
sidecar rewrite, and before events (cassini-7d5r). It does not depend on
`feature/fleet`.
