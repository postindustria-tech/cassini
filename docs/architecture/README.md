# Architecture

This directory describes cassini as it should be: the design to build towards,
what proves each area done, and the gaps on `main`, each with the bead that
closes it. When the design changes, change the page. The repository keeps no
dated reviews, reports, or handoffs: what matters lives in these pages, in the
manuals (`README.md` and `docs/box-provisioning-checklist.md`), and in the
beads.

## Pages

The following pages each own one area of the design:

| Page | Area | Epics |
|---|---|---|
| [Principles](principles.md) | The rules every page applies | all |
| [Runtime state](runtime-state.md) | How cassini observes runs: the poll, events, one reader, the model | cassini-5kal, cassini-7d5r |
| [Fleet state](fleet-state.md) | How cassini observes fleet resources: phases, transitions, the provider mapping, the journal | cassini-2i57 |
| [Fleet](fleet.md) | Burst capacity for full runs: pools, placement, deletion, the bake, the controller | cassini-9rx5, cassini-2i57 |
| [Daemon boundary](daemon-boundary.md) | One module speaks Docker; everything else receives an `Observer` or a `Mutator` | cassini-ry7g |
| [Derived expiry and run-scoped sidecars](derived-expiry-and-run-scoped-sidecars.md) | Expiry from Docker's clock, labels as identity, sidecars owned by one run | cassini-rmo4, cassini-02cw |
| [Results and identity](results-and-identity.md) | Run ids, manifests, markers, placement, and who owns the reports | cassini-96ux |
| [Topology](topology.md) | Boxes, rootless daemons, capacity, and a daemon's death | cassini-xyy7, cassini-9rx5 |
| [Test strategy](test-strategy.md) | Logic, replay, and real-daemon tests; isolated worlds; gates | cassini-ncu0 |

## Definition of done

Each area page has a **Done when** table. Each line is one claim the area must
make true, and it names the test that proves it as a pytest node id, or says
`no test yet` and names the bead that writes the test. An area is done when
every line names a test, those tests pass, and its gaps table is empty. A status
word on a page or a bead does not make an area done.

`make quality` runs every named test, and
`tests/test_guards_architecture_done.py` refuses a line that names a test that
does not exist. To print each area's verdict, run `make done`. To run the named
tests too, run `make done RUN=1`.

## The design in brief

- Docker is the source of truth. cassini asks it at read time and stores nothing
  it can re-read; labels carry identity and never policy.
- One module issues Docker commands. Every other module receives a typed
  capability, and the linter refuses a raw call.
- Every artifact carries the run id of the invocation that produced it, and every
  verdict has a witness.
- Each box admits the runs it has memory for, at most two stack runs on
  worker-a-vm, and the fleet supplies more machines instead of oversubscribing.
- No test invents Docker's replies: tests replay recordings of a real daemon or
  run against one, and each test owns its world, so the gate runs in parallel.

## The fleet

The fleet's design is the [Fleet](fleet.md) page (cassini-9rx5,
cassini-2i57): burst capacity for full runs across permanent machines and
temporary cloud servers, placed, scaled, and deleted by rules this repository
tests against fakes and stubs. It holds the following requirements from these
pages:

| Requirement | Bead |
|---|---|
| worker-a-vm runs at most two stack runs: its box cap is 2, and fleet placement puts one run there (`max_runs = 1`, owner, 2026-11-23). A run is budgeted at 80 GB. | cassini-9rx5.32 |
| A waiting run claims its own server; no run queues behind another. | cassini-9rx5.34 |
| A run's placement is recorded at launch, keyed by run id. | cassini-9rx5.35 |
| A server's idle guard counts only live cassini runs and slices, and every fleet server runs the reap job. | cassini-9rx5.29 |

## Order of work

The epics depend on each other in this order:

1. **The daemon boundary:** private shell transport and constrained host
   operations (cassini-ry7g.7; review/integration pending), then moving tests that still fake the
   transport onto Engine API recordings, which ends the tests' `SLF001`
   exemption (cassini-3f38).
2. **Derived expiry and run-scoped sidecars:** cassini-rmo4.2, .3, and .4,
   written fresh against `main`, then cassini-02cw.
3. **Events:** cassini-7d5r, starting with a spike that can be scored.

The following work is independent of that chain:

- Test strategy: per-worker real daemons (cassini-ja8l, cassini-i3lx), lazy
  daemon checks, and bounded helper waits (cassini-3071).
- Results: displaced-record pruning by the one run-id rule and the one
  retention rule (cassini-eqqd), salesagent's direct report writes
  (cassini-aixo), and one run key everywhere (cassini-qgcg).
- Runtime state: tell a failed suite from a broken run through the manifest
  (cassini-i8uj, cassini-1hgf).
- Topology: a daemon's death (cassini-tjzo) and the provisioning gaps
  (cassini-pseh).
