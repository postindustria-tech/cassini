# Fleet state: how cassini observes and changes the fleet

How cassini learns what exists in the fleet, names the phase each resource is
in, and records every change of phase. Epic cassini-2i57; the run-side
counterpart is [Runtime state](runtime-state.md), and the fleet's rules and
commands are in [Fleet](fleet.md).

A code citation names `path:line` under `cassini/` at commit `749ee04` of
`feature/fleet`, unless the path starts with `tests/`, `docs/`, or `scripts/`.
A provider fact names its source and the version it was read at; see
"Provider mapping". A fact marked "unverified" was not checked at its source.

## Design

### The provider is the source; the fleet derives

A provider records which servers and images exist. A machine's Docker daemon
and its `.slots` directory record what runs there. cassini reads both, derives
each resource's phase, and decides from that reading alone.

- **The look is the resync primitive.** One look lists every pool, reads every
  machine, and holds the answers as one snapshot. Every decision is a function
  of one look and a clock value (`fleet/domain.py:3-6`,
  `fleet/inventory.py:122-156`).
- **Reconciliation is level-triggered.** A look that follows a missed look, a
  stopped controller, or a lost journal decides as well as any other. Nothing
  depends on having seen a change happen.
- **Transitions are derived, then recorded.** A look compares what it observes
  with the phase and the intent recorded on the resource. A difference is a
  transition, and a transition has a class, a journal line, and a rule.
- **Provider events do not replace the look.** EC2 sends state-change events
  and Spot interruption notices, and Azure publishes Scheduled Events on the
  machine. An event can only cause an earlier look. The fleet has no
  subscriber. On the machine itself, the reclaim watcher reads the notice,
  fences the box, and ends the runs there ("Reclaim watcher"). It changes no
  fleet resource: it writes no label and no journal line, and makes no
  provider call.

The fleet applies three run-side rules without change. See
[Runtime state](runtime-state.md) and [Principles](principles.md) for their
text:

- **Tri-state readings.** A failed listing, a failed probe, and an empty answer
  are three values. `unknown` satisfies no rule that needs `yes`.
- **One reader.** One adapter speaks to each provider, and one probe reads a
  machine through cassini's own poll (`fleet/probe.py:1-10`).
- **Nothing persisted that can be re-read.** No file records which servers
  exist. A claim's length and a reservation's length are computed when read
  (`fleet/domain.py:553-574`, `slots.py:237-238`).

### Departures from the principles

The fleet bends a principle in the following places. Each row names the
safeguard that bounds it:

| Departure | Principle it bends | Why | Safeguard |
|---|---|---|---|
| Each server carries its last observed phase and its open intent, in the labels `cassini.phase`, `cassini.phase-since`, and `cassini.intent`. | "Ask the daemon; do not remember"; "Labels record identity, not policy" | Nothing can re-read the previous phase. Without it, a server deleted outside the fleet leaves no trace. | The labels are advisory. No deletion rule reads them. A missed write leaves an older record, which yields a report. |
| The controller keeps an append-only journal, and a look reads its open resources. | "One owner per fact, and no second inventory" | A resource the provider no longer lists carries no label, so only the journal still names it. | An open resource causes a read of that resource by id, and a report. It never causes a mutating call. The journal also times an `unknown` episode, from its entry line to its exit line. A lost journal loses history and restarts that clock, which only delays a report. |
| Two clocks are mutable labels, `cassini.busy-at` and `cassini.seen-at`. | "Ask the daemon; do not remember" | A server's idle time spans looks, and no provider keeps such a clock. | Each write keeps the later value, and an unreadable clock restarts (`fleet/policy.py:178-200`). |
| A server has two sources, the provider and the machine. | "One owner per fact" | The provider knows that a server exists. Only the machine knows what runs on it. | Capacity comes only from a complete reading of the machine. The provider's status never yields it. |
| The sweep deletes a builder past its `cassini.deadline` label. | "Labels record identity, not policy" | The bake that owns a builder can stop without deleting it, and no other record names that bake. | The create request writes the label once, and no look rewrites it. An unreadable one falls back to the largest budget a bake can have, never the default, and a readable one holds no longer than that budget either (cassini-2i57.27). |
| A deletion without a copy rests on absences: no complete reading, no reservation, and no launch record. The absences are the bend. | "A mutable stamp must fail safe"; "Identity, not proxy" | A server that never booted has nothing to copy, and its copy can only fail. | The window from creation is the safeguard. A record can block the shortcut and can never enable it, and an unread `.slots` blocks it. |
| A machine's idle guard deletes its own server with no copy. | "No verdict without a witness": a pull marker says that a client once held the results, not that it still does | A stopped controller must not leave servers billing. | The guard refuses while any run directory on the machine lacks a pull marker that names its current run. The refusal lasts at most 24 hours after the newest run ended. An end it cannot read counts as the present. This bounds cleanup only once the worker is idle and its local guard can run; it is not failover for a busy or unresponsive worker. |
| Each Hetzner server holds the API token of the whole fleet project. | "Remove the capability, not the call sites" | The guard needs a credential to delete its server, and Hetzner offers no token scoped to one server (lead, 2026-11-23). The capability is accepted. | The project holds only the fleet (`docs/architecture/fleet.md:166`). The metadata block keeps a run's user from the token, and a baked image carries none. |
| The gate cannot fence a server it cannot reach. | "Refuse to act, but keep answering honestly" | An unreachable server still bills, so the fleet must be able to delete it. | The gate decides again on a fresh `cassini.seen-at` before the delete (`fleet/reconcile.py:678-682`). A snapshot older than `cassini.seen-at` covers nothing (`fleet/policy.py:541-548`). |

### One look

Every command that changes the fleet runs the same steps, in this order:

1. **Look.** Take one snapshot through the inventory.
2. **Derive.** Compute each resource's observed phase and capacity.
3. **Compare.** Classify the step from the recorded phase and intent to the
   observed phase.
4. **Journal.** Append one line per change of phase, with the reading that
   caused it. A look that changes nothing appends nothing.
5. **Decide.** The policy returns a verdict for each resource, and a recovery
   rule for each anomaly.
6. **Write the intent.** Record the intent on the resource, and journal the
   operation's id.
7. **Act.** Make the mutating call through the delete gate (cassini-2i57.9) or
   the create path.
8. **Confirm.** A later look observes the result. A call's own return value
   never confirms it.

Step 8 follows the providers' own advice. The EC2 API is eventually
consistent, so a created instance can be absent from the next
`DescribeInstances`. The same page says that `InvalidInstanceID.NotFound`
after `TerminateInstances` "does not mean that the instance is or will be
terminated". Hetzner's API reference says that an Action "should be waited
upon, until it reaches either the `success` or `error` state".

### The fields of a server

A server carries three separate fields:

Phase
: The last phase a look observed, from the provider's status and the probe's
  reading in that look. Recorded in `cassini.phase` and `cassini.phase-since`.

Intent
: A mutating operation that is open on the server: `requested` or `draining`,
  with the operation's id. Recorded in `cassini.intent` as `<intent>.<op id>`.
  No observation yields an intent, and no observation alone clears `draining`.

Capacity
: What an `active` server can take, from one complete reading of the machine:
  `idle`, `ready`, or `full`, with its free run slots. Every other reading
  gives `unknown`, and `unknown` is never idle and never free.

A look classifies the pair of the recorded phase and intent against the
observed phase. The observed phase never reads the labels, so the comparison
is not circular.

A look that lists a server for the first time clears `requested` and records
the observed phase. Only the gate clears `draining`, and the idle guard
clears only its own. A label value that a writer cannot read gives capacity
`unknown`: the writer places nothing there and overwrites nothing.

A permanent machine has capacity and no phase, because the fleet never
creates or deletes one (`fleet/domain.py:37-38`).

A phase that waits on a call, a boot, or a copy has a deadline and a named
exit. A ready image has no phase deadline. Every managed ephemeral worker also
has the controller observation lease below, including a busy `active` server.

Placement admits one full run per machine: every machine's `max_runs` is 1,
worker-a-vm included (owner, 2026-11-23). A run pinned with
`REMOTE_TEST_HOST` to a machine the configuration names is admitted against
the same limit, and refused once that machine's full runs reach it (owner,
2026-11-25, cassini-2i57.59; see "Run slot" below). The box cap of
worker-a-vm is 2, set with `cassini cap 2` on 2026-11-23 (`main.py:5273`),
and bounds every run there, slices included. [Topology](topology.md)'s
two-run limit holds.
A worktree's rerun goes first to the machine its last full run used, while
that machine is in the fleet and the run fits it (the owner's rerun
affinity, cassini-2i57.11). Otherwise placement tries worker-a-vm, then AWS
spot, then AWS on-demand, then the burst pools. Hetzner is the burst pool, and Azure joins it. The order is the
configuration's, permanent machines first (`fleet/domain.py:661-671`).

### Observed phase

The observed phase is a function of the provider's answer and the probe's
reading in the same look. The first rule that matches decides:

1. The provider gives a positive witness that the server is gone: `gone`.
2. The provider names a reclaim: `reclaimed`. A reclaim outranks a deletion
   and a power-off, as the EC2 adapter already ranks it (`fleet/aws.py:242`).
3. The status is in the mapping's `deleting` row: `deleting`.
4. The status is in the mapping's `failed` row: `failed`.
5. The status is in the `booting` row: `booting`. On Azure, a provisioning
   state of `Creating` outranks the power state, which can read `Stopped`
   briefly during creation.
6. The status is in the `off` row: `off`.
7. The status is in the `active` row, and this look's reading is complete:
   `active`.
8. The status is in the `active` row, and the reading is not complete:
   `unread`.
9. Any other answer: `unknown`.

`unread` and `unknown` are never recorded. Under either, the recorded phase
stands and capacity is `unknown`. Under `unread`, the recorded phase's
deadline keeps running. Under `unknown`, that deadline stops, and the one
deadline of `unknown` runs in its place.

A server the listing does not return is `unknown`, not `gone`. The look then
asks the provider about that server by id, and only a positive witness makes
it `gone`. A server that stays `unknown` is closed by an operator. A pool
that cannot be listed yields no observation: nothing is
compared or decided, and the command reports the pool
(`fleet/reconcile.py:809-812`).

### Server

The following table lists a server's phases:

| Phase | Observed as | Deadline | Exit at the deadline |
|---|---|---|---|
| `booting` | Rule 5. A server recorded as `booting` stays there while it reads `unread` | Creation plus the pool's provision timeout (`fleet/policy.py:266`) | The anomaly `boot-timeout`; the gate decides |
| `active` | Rule 7 | Idle: the idle timeout after `cassini.busy-at`, the one the run that ended last there carried from its project's profile, else the pool's. On a provider that bills every started hour, no earlier than the last 8 minutes of the paid hour (`policy.idle_goes_at`, cassini-2i57.62). `unread`: the unreachable timeout after the last complete reading (`fleet/policy.py:337`, `:390`) | The gate |
| `off` | Rule 6 | The unreachable timeout after `cassini.phase-since` | The gate, which preserves the disk |
| `reclaimed` | Rule 2 | The next look | The gate |
| `failed` | Rule 4 | The next look | The gate; with no copy only under its rule for one |
| `deleting` | Rule 3 | The provision timeout after `cassini.phase-since` | The anomaly `stuck` |
| `gone` | Rule 1 | None; terminal | None |
| `unknown` | Rule 9; never recorded | One deadline: the unreachable timeout after the look that first observed it. The journal holds one line for the entry and one for the exit, and the deadline counts from the latest entry with no exit after it | The anomaly `stuck`; report only, until an operator closes it |

The following table lists the two intents:

| Intent | Written by | Deadline | Exit at the deadline |
|---|---|---|---|
| `requested` | The create request, in its labels (`fleet/reconcile.py:919`), with an `intent` line in its machine's journal before the call and a `result` line after it | Creation plus the pool's provision timeout | Cleared by the look's phase write, the first that records the server, and its step names the op. Unlisted past the deadline: the anomaly `never-arrived` |
| `draining` | The gate or the idle guard, before any copy. The fence has the same deadline | Its own operation, one whose `intent` line this machine's journal holds, written by `cassini fleet reconcile`: the next look. Another writer's: the unreachable timeout after its `intent` line. When this journal holds none, such as a kill from another machine, the first look to see the intent journals a `seen` line with its op, and the deadline counts from that line (lead, 2026-11-24). A snapshot in `writing`: 3 hours, with the result `snapshotting` | The gate decides again from a fresh reading. For the snapshot: the anomaly `stuck`, and the server is kept |

An unlisted server with a `requested` intent stays `requested` until its
deadline. Until a look lists it, only its creator's journal names it.

The following table lists the allowed transitions between phases:

| From | To | Cause | Intent it needs |
|---|---|---|---|
| None | `booting` | The provider lists the server | `requested`; without it, the look adopts the server |
| `booting` | `active` | The first complete reading in a look | None |
| None, `booting` | `failed` | The provider reports that the create failed | None |
| `booting`, `active`, `off` | `reclaimed` | The provider took the server back | None |
| `active` | `off` | The machine powered itself off | None |
| `booting`, `active`, `off`, `reclaimed`, `failed` | `deleting` | The provider reports the deletion | `draining` |
| `booting`, `active`, `off`, `reclaimed`, `failed` | `gone` | A positive witness, on a provider that deletes at once | `draining` |
| `reclaimed` | `deleting`, `gone` | The provider ends a reclaimed server that keeps no disk | None; the witness names the reclaim |
| `deleting` | `gone` | A positive witness | None |

A look classifies each step into one of three classes:

- **Expected:** the step is a row of the table, and the recorded intent is
  the one the row needs.
- **Skipped:** the table has a path from the recorded phase to the observed
  one. Every row on the path needs no intent, or the recorded one. A path
  passes through `reclaimed` only when the witness names a reclaim, such as
  `terminated` with `Server.SpotInstanceTermination`. A look can miss a
  phase, so the journal names the path and no rule runs.
- **Anomaly:** no such path exists, or a deadline passed without its exit.

A step belongs to one class. A server the gate keeps changes no phase, so a
keep is not a transition.

The following table lists a server's anomalies and the recovery rule for
each:

| Anomaly | Detected when | Recovery rule |
|---|---|---|
| `never-arrived` | A `requested` intent passed its deadline, and no look listed the server | Journal it. The waiting run asks again (`fleet/policy.py:795-803`). No provider call. |
| `boot-timeout` | `booting` passed its deadline with no complete reading | The gate deletes it, with no copy only under the gate's rule for one. |
| `unrequested-delete` | Observed `deleting` or `gone` from `booting`, `active`, or `off`, with no `draining` intent and no witness of a reclaim | No provider call. Report the runs the last reading saw there, and mark each run link `lost`. |
| `open-intent` | A `draining` intent passed its deadline, no operation is running, and the server is still up | The gate decides again from a fresh reading. It covers a delete call that returned and did not apply. A forced delete is never resumed. |
| `operation-failed` | Observed `failed` on a server recorded past `booting`, or Azure's `Failed` with the power state `Running` | Report it. A running server keeps the phase its reading gives. Any other goes to the gate, never to a deletion without a copy. |
| `regressed` | Recorded `active` or `off`; observed `booting` | Capacity is `unknown`, so nothing is placed there. The unreachable rule times it. Report it. |
| `unreadable-record` | A phase or intent label holds a value this version cannot read | Capacity is `unknown`. Write nothing over it, and report it. The deletion rules do not read it, so they still apply. |
| `orphaned` | A provider-wide ephemeral listing returns a server with a removed or missing pool, or the journal still has an open record from a removed pool whose current provider state is unverified | Report it on status and reconcile without probing it or applying a pool policy. An operator checks it with the provider or restores the pool. |
| `stuck` | A deadline passed and its exit did not happen | Report it, exit 1, and try the exit again. |

A listed server with no phase label is not an anomaly. The look records its
observed phase and journals `adopted`. An unrecorded server that reads
`unread` stays unrecorded, and the clocks time it from its creation.

The journal holds one line when an anomaly starts and one when it ends. A
report repeated on a later look is command output, not a journal line.

The fleet never launches a run again: it has no job queue
(`docs/architecture/fleet.md:43-45`), so the run's caller reruns it.

### Delete gate

Every deletion of a server passes the gate (cassini-2i57.9). The gate runs
the following steps:

1. **Fence.** On the machine, under the admission lock, create
   `.slots/draining` exclusively. The file holds the operation's id, its
   creation time, and its expiry, both by the machine's clock. Admission
   refuses every reservation and every acquire while a live fence is
   present. The lock and the admission are `_admission()` and `_admit()`
   (`slots.py:432`, `:481`). A gate that finds another operation's live
   fence refuses here, before it writes any label.
2. **Intent.** Write `cassini.intent=draining.<op id>` and journal it. The
   label is advisory, and no placement reads it: the fence stops a
   placement. An intent the gate cannot write keeps the server and says
   why. Over a value this version cannot read it writes nothing, and the
   journal line alone records the intent.
3. **Last reading.** After the fence, read the machine's reservations, held
   slots, and live runs, and list the pool again at a fresh clock. The gate
   holds the lock for the fence and the reading only, never across a copy.
4. **Keep or go on.** A live reservation, a held slot, or a live run keeps
   the server. So does a fresh verdict that no longer deletes by the same
   rule (`fleet/reconcile.py:678-682`).
5. **Preserve.** Copy the results. When the copy fails on a server the gate
   cannot read, take a disk snapshot, retry once, and then give up and say so
   (`fleet/policy.py:426-443`, `fleet/reconcile.py:736-754`). A readable
   server whose copy fails is kept.
6. **Read again and delete.** A copy takes minutes, so the gate lists and
   probes the server again (`fleet/reconcile.py:641-658`). Under the
   admission lock, it checks that the fence still holds its own id, and
   reads the held slots and the reservations again. Any holder of a slot's
   lock, or any live reservation, keeps the server. Otherwise it makes the
   delete call.
7. **Confirm.** A later look observes `deleting` or `gone`.

The fence has one owner:

- Only the operation whose id the file holds removes it.
- A gate that finds the live fence of another operation refuses, and writes
  nothing. A fence is live until its expiry, which is its `draining`
  intent's deadline. Past it, the gate replaces the fence under the lock.
- Admission ignores an expired fence. Step 6 then finds the gate's own fence
  expired and keeps the server, removing the fence, unless `--force`: a run
  admitted in that gap may have come and gone, its results in no copy
  (cassini-2i57.9).
- A take whose answer was lost may have made the fence: the gate removes it
  by its operation's id all the same, and says so when it cannot.
- The idle guard's operation id is always `guard` (`domain.GUARD_OP`). The
  reclaim watcher's fence holds `reclaim` (`reclaim.FENCE_OP`), which never
  reaches a label or a journal line.
- Every keep removes the gate's own fence, clears its intent, and records
  the observed phase. That includes the keep of step 5 and the keep of
  step 6. A deletion that waits for a disk snapshot keeps its intent, and
  journals the result `snapshotting`.
- The gate writes over another operation's `draining` intent only past
  that intent's deadline: once it has taken the fence itself, or when its
  look reported the intent `open-intent`. A later gate may also write over
  the controller's own deletion that waits for a snapshot. On a machine it
  cannot fence, it keeps the server and says why (lead, 2026-11-24). A kill
  reads no journal, so it cannot tell whether the other operation still
  runs: without `--force` it keeps the server and names that operation's
  intent, and `cassini fleet kill --force` writes over the intent unfenced
  and warns with the intent it wrote over.
- A look that finds an intent past its deadline on a server whose fresh
  verdict keeps it reverts the intent, and journals the result `reverted`.

Step 5 is skipped, and the server deleted with no copy, only in three cases:

- The provider says that the create itself failed. No provider qualifies
  yet, Hetzner included; see the two paragraphs after this list.
- No look ever read the server completely, and no launch record names it.
  The gate also read the machine: its `.slots` holds no reservation, and its
  run roots are empty. Its age is under the larger of the provision and
  unreachable timeouts. Past that age, the server may hold a run whose stamp
  was lost, so the gate preserves it (`fleet/policy.py:356-365`).
- A reclaim left no disk: EC2 terminated the instance.

A record can block the second case and can never enable it. Any sign of a
past complete reading blocks it: a `cassini.phase` of `active` or of any
phase after it, a journal line, or a `cassini.seen-at`. A `cassini.phase`
this version cannot read blocks it too. Only `booting`, and `failed`, which
a create reaches from `booting`, leave it open (cassini-2i57.37). The empty
run roots are a fact on the machine, not a stamp. A `.slots` or a run root
the gate could not read leaves the answer unknown, and that blocks the case
too. So a server that never joined the tailnet takes the snapshot path.

Azure's `Failed` does not say which operation failed. An Azure server in
`failed` is deleted with no copy only when the second case's conditions
also hold.

A Hetzner server in `failed` takes the same route. The adapter reads the
create Action from the provider, through the server's own actions
(cassini-2i57.37, "Provider mapping"). Which status a failed create leaves
the server in is unverified, so the first case stays closed for Hetzner
(lead, 2026-11-24). A journal line never supplies the Action's id.

A reclaim that keeps the disk goes through the disk snapshot. That covers a
Spot machine in Azure's `Deallocated`, and an EC2 instance stopped with the
reason `Server.SpotInstanceShutdown`. An `off` server takes the same path,
because no copy can reach it. The path ends: a ready snapshot deletes the
server, and two failed snapshots delete it and record the loss.

The design has two stated limits:

- **An unreachable machine cannot be fenced.** The gate then decides from the
  provider's side alone, and the snapshot preserves what the server holds. A
  client that reached the server when the controller could not is covered
  only by its placement stamp.
- **Mixed versions.** A launch builds the machine's supervisor image from
  the client's checkout of `main` (`srccache.py:43`) and rebuilds it when its
  fingerprint differs (`images.assert_image_matches_source`), so the
  supervisor's acquire honours the fence. If refreshing that checkout fails,
  the client warns and refuses to rebuild a differing, missing or unstamped
  image. It can reuse an image offline only when its fingerprint equals the
  cached source and the daemon confirms its digest. Fingerprints cannot order
  versions, so a mismatch never authorizes a rebuild from unrefreshed source
  (`srccache.resolved_source_root`, `images.assert_image_matches_source`;
  cassini-2i57.68). Older installed clients can still silently rebuild from a
  cache whose supervisor predates the fence and ignores it. The
  reservation runs the client's own `slots.py`, piped to the machine
  (`lifecycle.py:2013-2015`), and honours the fence. Three kinds of run
  reach such an acquire with no reservation. They are a run pinned to a host
  outside the fleet, a run whose reservation went unanswered, and one whose
  reservation lapsed. Step 6 keeps a server such a run acquired on. A run
  that acquires between step 6's reading and the delete call is not
  stopped.

`cassini fleet kill --force` passes the same steps. Force overrides the keep
for a live run, a held slot, and a live reservation, because it is the
operator's explicit call. It also overrides the keep for the gate's own
fence expired by its last reading, and then the kill warns: that reading
never looked at the box, and admission reopened during the copy, so the
results of a run admitted in the gap may be missing from the copy
(cassini-2i57.9). The gate still copies first unless the operator also
passes `--no-archive`. Neither option skips the fence or the readings.
Force also overrides another operation's `draining` intent on a machine
the kill cannot fence, as it overrides an incomplete reading: the kill
writes its own intent over it and warns with the one it wrote over. The
deletion then goes on under the rules above, so the gate still copies
when the box can be read (lead, 2026-11-24).

### Idle guard

Each server runs a guard that deletes it when the controller has stopped
(`fleet/cloud-init.yaml`, `idle-guard.py`, cassini-2i57.60). The guard is a
writer inside this design, under the gate's rules for the machine side, as
far as it can run them on its own box with its own credentials. It runs
every five minutes, as root:

1. It waits the pool's idle timeout plus 30 minutes with no live run.
2. It reads the server's labels, and keeps the server while the controller's
   `cassini.seen-at` or `cassini.busy-at` is inside that limit. It also
   keeps it while the pool's warm rule holds, and while the labels list
   another operation's `draining` intent. That intent covers a controller
   that waits for a snapshot of a machine it cannot reach, and a kill's
   copy.
3. It takes the fence, with the operation id `guard`, for the pool's
   unreachable timeout, and then reads `.slots` under it. Both run through
   cassini's own slot script on the box, the `fence` and `last` verbs that
   the gate pipes there, from the copy of cassini that every run keeps on
   the box (`sync.push_box_copy`). So the guard's fence is the gate's, and
   admission refuses every reservation and acquire while it is live. The
   guard refuses on the live fence of another operation, and leaves that
   fence as it is. A live reservation, a held slot, a fence that is no
   longer its own or that expired, or a run gone live keeps the server.
   Every keep from this step on removes the guard's own fence and clears its
   own intent. A take whose answer is neither the fence nor a refusal (a
   crash, a timeout, a lost reply) may have made the fence, so the guard
   keeps the server and removes its fence by its id all the same, as the
   gate does.
4. It refuses while any run directory in either run root holds a current
   run that no client pulled. The refusal lasts at most 24 hours after the
   newest run on the machine ended. Past that bound it goes on to step 5.
   A directory's current run is the one its first record names:
   `manifest.RUN_STARTED_NAME`, then `manifest.MANIFEST_NAME`. A first
   record there that cannot be read names no run, and keeps the server. A
   marker counts only when it names that run and that directory. A run's end is
   the newest change among its directory's entries, and an end it cannot
   read counts as the present.
5. It writes the `draining` intent with its id, `draining.guard`, over the
   labels as it reads them then, so a look that sees the server before it
   goes reads the deletion as the guard's. It writes nothing over another
   value but a create's `requested` one. On AWS it writes no intent: see
   "Gaps".
6. It reads its labels again, and then the box again, the last thing
   before the call. Any keep of steps 2 and 3 keeps the server, and so does
   its intent written over.
7. It deletes the server on Hetzner, or powers it off on AWS, where a
   power-off terminates the instance (`fleet/aws.py:112`). A call that fails
   is a keep.

A box with no slot script, which no run has reached yet, cannot be fenced.
The guard says so, and reads the box's `.slots` in place of the fence, at
both of its readings: anything there but the cap file that changed in the
last 24 hours keeps the server, another operation's fence included.

The guard copies nothing. Step 4 means that a run nobody pulled keeps its
server until the controller returns. The server goes anyway 24 hours after
the newest run ended. What no client ever pulls is lost with
the server: a run's logs, and the guard's own log. On Azure a power-off ends
no billing, so the guard there needs a delete call.

The guard's script and the reclaim watcher's are most of a server's user
data. Hetzner counts the user data as text, so there each script is sent
gzip-compressed and base64-encoded, which cloud-init's `write_files`
decodes before it writes the file (`cloudinit._packed` quotes the source:
cloud-init 24.1, commit `49df547305f3`, `cc_write_files.py:144-145`). EC2
compresses the whole user data, so there each is sent as text.

### Reclaim watcher

Each server runs a watcher, as root from boot, that ends the runs on it once
its provider posts a reclaim notice (`fleet/cloud-init.yaml`,
`reclaim-watch.py`, cassini-2i57.30). A run there is lost with the machine
either way; the watcher ends it while the machine still answers, so its
follower reads the end, pulls what the run left, and reruns. It is a writer
on the machine only, like the idle guard, and decides nothing about the
server: the look still derives `reclaimed` from the provider's listing.

1. It reads its provider from the idle guard's config, and polls at the
   provider's advised interval. On AWS: an IMDSv2 token, then
   `spot/instance-action`, every 5 seconds; a 404 is no notice. A provider
   with no reader (Hetzner, which has no market) is said once, and the
   watcher stops. An answer it cannot read ends nothing.
2. On a notice it fences the box first, with the guard's slot script and
   the operation id `reclaim.FENCE_OP`, for the pool's unreachable timeout,
   and renews the fence on every poll. Admission then refuses every run
   placed there inside the notice, and the gate and the guard leave the box
   to it. Nothing removes that fence; the machine goes. A fence it cannot
   take is logged, and the watcher goes on. Then it lists the live
   supervisors of cassini's own on both Docker
   daemons, and writes the record, `reclaim.RECORD_NAME`, into each run root
   first: the provider, its action and its time, when the machine first saw
   it, this boot's id (`reclaim.BOOT_ID_PATH`), and each run it ends (run
   id, worktree id, kind; a supervisor with no run id is named by its
   worktree and kind). Then it kills each supervisor at once, which keeps
   no cleanup to wait for. A run whose kill fails ended on its own, and
   leaves the record. A root the record cannot be written to is logged and
   passed over, and the kills run whatever the writes did.
3. It keeps polling, so a run started inside the notice is ended and added.
   A record of an earlier boot is discarded, never merged.
4. The run roots are world-writable, so the record goes through a fresh
   temporary file and a rename, which never follows a link at its name. It
   is read only as a regular file of at most 64 KiB, opened without
   following a link or blocking on a FIFO.

The record is read on the run side (`main._reclaimed_by_its_machine`), and
only for a run with no record of its own, the shape a kill leaves. It counts
only while the machine answers with the boot id it names, read once the
record names the run, so a record left on a disk that came back ends no
later run, and an unreadable boot id vouches for none. It names a run by id,
or by worktree for a caller with no run id or an entry with none, and then
only a run of the same kind (the review of e5d68ae). Any identity on the
machine could forge one; a forged record can only make a run read
`reclaimed` and exit 75, never a pass.

The watcher pushes nothing. The machine holds no credential for any store of
results: the AWS instance role reads ECR (`fleet/aws.py`, `_INSTANCE_PROFILE`),
its one key file authorizes inbound logins, and a Hetzner token speaks to
the provider. The results move by the pull that already exists, the
follower's own. One full run's results, 247 MB on disk, compress to 14.2 MB
with rsync's zlib level (measured 2026-11-24 on an archive entry of
2026-11-23), well inside two minutes. Azure's notice is up to 30 seconds,
but its eviction keeps the disks under the policy `Deallocate`, so there the
gate's snapshot path preserves the results and the record matters more than
the pull. Azure adds one reader: Scheduled Events at
`/metadata/scheduledevents` with the `Metadata:true` header, once a second,
where a `Preempt` event naming the machine is the notice and its `NotBefore`
its time. The watcher starts at boot because Azure's first answer can take up to
two minutes.

### Builder

A builder is a server labelled `cassini.fleet=builder`. No probe ever reads
one (`fleet/domain.py:76-78`), so a builder has no capacity, is never
`active`, and never takes the `boot-timeout` path. Its deadlines are its
bake's.

The following table lists a builder's phases:

| Phase | Observed as | Deadline | Exit at the deadline |
|---|---|---|---|
| `booting` | A status in the `booting` or `active` row | The bake's first wait (`fleet/bake.py:615-650`) | The bake deletes the builder and makes no image (`fleet/bake.py:775`) |
| `off` | A status in the `off` row, after the builder ran | The bake's image wait (`fleet/bake.py:652-673`) | The bake deletes the builder, and deletes an image still in `writing` |
| `deleting`, `gone` | As for a server | As for a server | As for a server |

The following table lists a builder's transitions:

| From | To | Cause | Intent it needs |
|---|---|---|---|
| None | `booting` | The provider lists the builder | `requested` |
| `booting` | `off` | The builder sealed its disk and powered itself off | None |
| `booting`, `off` | `deleting`, `gone` | The bake, or the sweep, deleted it | `draining` |

The following table lists a builder's anomalies:

| Anomaly | Detected when | Recovery rule |
|---|---|---|
| `ended-early` | The builder went down any way but its own power-off (`fleet/bake.py:638-643`) | The bake images nothing and deletes the builder. |
| `stale` | The builder is past `cassini.deadline`, so no live bake can own it | The sweep deletes it through the gate (`fleet/sweep.py:83-93`). |
| `unrequested-delete` | Observed `deleting` or `gone` with no intent | The bake fails and says so (`fleet/bake.py:630-631`). |

`cassini.deadline` is a write-once record of the bake's budget. The create request
writes it once, as it writes a claim (`fleet/bake.py:540`). A builder whose
deadline cannot be read is deleted only after its creation plus the largest
budget a bake can have. A bake owns its builder for twice its timeout plus
ten minutes (`fleet/policy.py:503-508`). At the 300-minute ceiling of
`--timeout-minutes`, that is 610 minutes. A deadline that can be read is
capped there too: a label further ahead holds the builder no longer. A builder's deletion passes the gate with
a fresh listing and no fence, because no run is ever placed on a builder.

### Image and disk snapshot

An image is a bake's output, and a disk snapshot stands in for a copy that
failed (`fleet/domain.py:79-84`). Neither carries a recorded phase. Each
moves one way, so the listing and the journal's last line are enough.

The following table lists their phases:

| Phase | Observed as | Deadline | Exit at the deadline |
|---|---|---|---|
| `writing` | Listed, in the provider's own state for one being written: EC2's `pending`, Hetzner's `creating` (`CloudImage.writing`) | An image: its bake's budget after its creation, at its largest, 610 minutes, since an image records no timeout. A snapshot: 3 hours after its creation | An image: its bake deletes it (`fleet/bake.py:769-771`); past the deadline, the anomaly `stuck`, and the next bake or reconcile deletes it. A snapshot: the anomaly `stuck`; the server that waits for it is kept |
| `ready` | The provider's ready state | An image: `--keep` newer ready images. A snapshot: the pool's retention (`fleet/policy.py:480-489`, `:563-576`) | Deleted by the bake's prune, or by reconcile |
| `failed` | The provider gave up writing it | An image: the next bake. A snapshot: the pool's retention | Deleted. A failed snapshot counts as one of two attempts (`fleet/policy.py:559`) |
| `gone` | A positive witness | None; terminal | None |

An image or snapshot the provider calls neither ready, being written, nor
failed has no phase here: an AMI an operator disabled, one EC2 holds
`transient`, a Hetzner snapshot `unavailable`, or a state the adapter does
not know. The look reports it as `unknown`, and no deadline deletes it.
Neither ready nor failed never means `writing` (cassini-2i57.27).

The following table lists their transitions:

| From | To | Cause | Who records it |
|---|---|---|---|
| None | `writing` | The bake images its builder, or the gate snapshots a server (`fleet/bake.py:763`, `fleet/reconcile.py:786`) | An `intent` line, then the next listing |
| `writing` | `ready` | The provider finished writing | The next listing |
| `writing` | `failed` | The provider gave up | The next listing |
| `writing`, `ready`, `failed` | `gone` | The bake's clean-up or prune, or reconcile's retention (`fleet/bake.py:796`, `fleet/reconcile.py:862`) | An `intent` line, then the next listing |

The following table lists their anomalies:

| Anomaly | Detected when | Recovery rule |
|---|---|---|
| `stuck` | `writing` passed its deadline | An image: reconcile reports it, and reconcile, after reading it again just before the delete, or the next bake deletes it. A snapshot: report it and keep the server. Reconcile exits 1 for either; `cassini fleet status` reports a stuck snapshot and exits 0. |
| `unrequested-delete` | A `ready` image or snapshot is `gone` with no intent | Report it. A pool with no ready image refuses its creates, and the request moves to the next pool. |
| `no-cover` | A server's two snapshots both failed, and its copy fails | The gate deletes the server and records that its results are not preserved (`fleet/reconcile.py:745-746`). |

### Run slot

A run slot lives on the machine, in `/srv/sa-runs/.slots`. The reservation
file is the intent, written on the resource before the run syncs
(`slots.py:222-238`). It follows the run-side rule unchanged: the file holds
identity and time, and the code holds the length.

The following table lists a slot's phases:

| Phase | Observed as | Deadline | Exit at the deadline |
|---|---|---|---|
| `free` | No `flock` on the slot file, and no live reservation of another run (`slots.py:458-478`) | None | None |
| `reserved` | `sa-reservation-<i>`, naming the run id and the machine's time (`slots.py:287-295`) | 15 minutes by the machine's clock (`slots.py:275`) | Every taker reads it as `free`, and `cassini reap` removes the file (`slots.py:585-589`) |
| `held` | A supervisor's `flock` on the slot file (`slots.py:407-417`). Its holder record, `sa-holder-<i>`, which the holder keeps locked, names the run and its kind; without a locked record the holder is unknown (`slots._holder`, cassini-2i57.25) | The run's own expiry | The kernel releases the lock when the process ends (`slots.py:700-703`) |
| `unusable` | The slot file is missing, or this identity cannot open it (`slots.py:503-511`). A look reads only a missing file as `unusable`; a slot file it cannot open makes its reading incomplete (`slots.listing`) | None | Counted neither free nor taken by admission, until an operator provisions it |

The machine also has one state of its own: fenced, while `.slots/draining`
is present and not expired. A fenced machine admits nothing. The file holds
the id of the one operation that may remove it.

The following table lists a slot's transitions:

| From | To | Cause | Who records it |
|---|---|---|---|
| `free` | `reserved` | `cassini run` reserves before it syncs (`slots.py:537-564`) | The reservation file, and the client's journal |
| `reserved` | `held` | The run's supervisor adopts its reservation (`slots.py:592-608`) | The lock and the holder record; adoption removes the reservation file |
| `free` | `held` | A run that reserved nothing acquires a slot | The lock and the holder record |
| `reserved` | `free` | The run hands it back, or 15 minutes pass (`slots.py:579-582`, `:297-301`) | The file's removal, or its age |
| `held` | `free` | The supervisor's process ends | The kernel. The supervisor removes its record first; a killed one's record is left unlocked, and no reader trusts it |

A reservation and a placed run's supervisor are both admitted against the
placed machine's limit. So are the reservation and the supervisor of a run
pinned with `REMOTE_TEST_HOST` to a machine the configuration names (a
`[[machine]]`'s `ssh_alias`, or a pool server's `fleet-<name>`), against
that machine's `max_runs` or its pool's `runs_per_server` (cassini-2i57.59).
A run pinned to any other host, or run with no fleet configured, reserves
nothing, and its supervisor is admitted against the box cap
(`slots.py:525-526`, `:601`, `supervisor.py:995-1003`). The limit
counts full runs, as placement does: the reservations of other runs, and
the held slots whose holder is not recorded as a slice. The box cap bounds
every supervisor, a slice's included (cassini-2i57.25). A reservation names
the run of a reserved slot until adoption removes it (`slots.py:602-604`),
and the holder record names the run of a held slot while its holder lives.

Every look reads each machine's slots through the same script's read-only
`list` verb, piped to the machine (`boxslots.listing`,
`probe.with_slots`): the live reservations, the held slots with their
holders, and the slots whose file is missing. A listing that fails makes the
machine's reading incomplete, never one with nothing taken. A machine with a
slot reserved or held is never idle.

A slot file the reader cannot open makes the reading incomplete, never idle.
Admission counts that slot neither free nor taken, because it cannot take
it, but a look cannot vouch that it is free: another identity's supervisor
may hold it. A missing slot file stays `unusable`, because nothing can hold
a file that does not exist. A reservation file the reader cannot read, and a
run root it cannot search, make the reading incomplete too. Only a `.slots`
that is not there reads as nothing taken.

A launch builds the supervisor from the client's checkout of `main`
(`srccache.py:43`), which writes the holder record since `feature/fleet`
merged (`e79f4e2`). A failed checkout refresh now warns and permits only reuse
of an image with the same fingerprint and a confirmed digest; it cannot
rebuild a different image from that cache. Fleet baking requires a successful
refresh too. Older clients can still build from a checkout older than that
merge, and existing supervisors from that checkout write no holder record.
Their held slot reads its run and kind as unknown, an unknown holder counts
against the limit as a full run does, and a slice it holds makes a placed
full run's reservation bounce on a machine that takes one full run.

The following table lists a slot's anomalies:

| Anomaly | Detected when | Recovery rule |
|---|---|---|
| `refused` | The machine refuses a reservation the look read as free, or a pinned run's, or the machine is fenced | The look counts the machine full and places the run again (`fleet/service.py:275-288`). A pinned run is not placed: it exits 2 with nothing synced or launched, never queued, and says to unset `REMOTE_TEST_HOST` (cassini-2i57.59). |
| `unanswered` | The reservation script did not answer (`main.py:4018-4024`) | Automatic placement passes the machine over; a pinned run exits 2 before sync. No unreserved fleet launch is allowed. |
| `lapsed` | A reservation passed 15 minutes before its supervisor started | The supervisor atomically checks the machine's limit and refuses without queueing when busy. A live preparing client renews its own unexpired reservation every five minutes for at most thirty minutes. |
| `not-handed-back` | A run that did not start could not remove its reservation (`main.py:3877`) | The reservation lapses by itself. |
| `unusable` | A slot file is missing or cannot be opened | Report it. When every slot is unusable, the run fails at once and names the cause (`slots.py:517-522`). |

### Claim

A claim is the label `cassini.claimed-by`, written once in the create
request (`fleet/reconcile.py:919-923`). Its phase is derived and never
recorded (`fleet/domain.py:553-574`, `fleet/policy.py:263`). A claim has no
journal line of its own. Its value is a correlation id on every line about
its server.

The following table lists a claim's phases:

| Phase | Observed as | Deadline | Exit at the deadline |
|---|---|---|---|
| `held` | The label, inside its window, with no reading of the claiming worktree's full run | The provision timeout plus ten minutes after creation | `lapsed` |
| `released` | A complete reading shows the claiming worktree's full run | None; terminal | None |
| `lapsed` | The window passed | None; terminal | None |

A claim moves from `held` to `released` or to `lapsed`, and never back. An
incomplete reading releases nothing, so a claim on an unread server stays
`held` until it lapses.

The following table lists a claim's anomalies:

| Anomaly | Detected when | Recovery rule |
|---|---|---|
| `unclaimed-wait` | A waiting run's worktree id cannot be a label value | The wait claims with a random value that only it holds (`fleet/domain.py:540-550`). |
| `abandoned` | The claiming run never arrives | The claim lapses, any run may take the server, and the idle rule deletes it like any other. |

Claims never enter a deletion decision.

### Archive entry

An archive entry is one server's copy, in a directory on the machine that
ran the copy. The following table lists its phases:

| Phase | Observed as | Deadline | Exit at the deadline |
|---|---|---|---|
| `copying` | `.archive-pool.json` written, and no completion or failure recorded (`fleet/archive.py:185-193`) | The copy's own process | `failed` or `complete`; a copy that stopped midway reads `interrupted` |
| `failed` | `.archive-failed.json` present (`fleet/archive.py:213-217`) | While its server is listed, none. Then the pool's retention (`fleet/reconcile.py:524-530`) | `removed` |
| `complete` | `.archive-complete.json` names the copy `.archive-pool.json` names (`archive.COMPLETE_FILE`, cassini-2i57.26) | While its server is listed, none. Then the pool's retention after the last copy (`fleet/reconcile.py:463-478`) | `removed` |
| `removed` | The directory is absent | None; terminal | None |

The following table lists its transitions:

| From | To | Cause | Who records it |
|---|---|---|---|
| None, `failed`, `complete` | `copying` | The gate copies a server's results | The entry's record, written first |
| `copying` | `complete` | Every part of the copy landed | The entry's completion record |
| `copying` | `failed` | A part of the copy failed | `.archive-failed.json` |
| `failed`, `complete` | `removed` | Reconcile's retention, once the server is no longer listed | An `intent` line, then the directory's absence |

The following table lists its anomalies:

| Anomaly | Detected when | Recovery rule |
|---|---|---|
| `interrupted` | An entry is in `copying` and no copy is running | It counts as no copy: retention keeps it whatever its age, and reconcile prints it as an `incomplete` copy. The server's next copy copies again in full, and only its own completion record completes the entry. |
| `stranded` | An entry is `interrupted` and its server is not listed | No copy can complete it. Retention keeps it, reconcile reports it and exits 1, and an operator decides. |
| `failed` | The last copy failed | A readable server is kept and copied again. An unreadable one goes to the disk snapshot (`fleet/reconcile.py:744-751`). |
| `copied-again` | An entry changed after retention listed it | Retention keeps it (`fleet/archive.py:244-246`). |
| `unnamed-pool` | An entry names no configured pool | It is kept for the longest retention on its root (`fleet/reconcile.py:520-523`). |
| `unlisted-root` | An archive root cannot be read | Nothing is removed there, and the command reports it (`fleet/reconcile.py:515-519`). |

One copy at a time writes an entry: a copy holds a lock on the entry's
`.archive-lock` for its whole length, and a second copy of the same server,
a manual kill beside the cron reconcile above all, refuses at once and
keeps its server. A copy records its completion only while the start record
still names it, and any exception after the start record records the
failure, naming the copy, before it is raised; only the copy's process
stopping leaves an entry `interrupted` (the review of efee8c1).

Every record of an entry is written whole, by one atomic replace, and each
names its copy by the start record's copy time. An entry whose start record
carries no `format`, or that has no start record, was written before
completion records; retention keeps its old rule for it, and reconcile
reports it as `legacy` (the lead, 2026-11-24).

A run's pull marker tells the copy which results to leave out
(`fleet/archive.py:98`, `results.py:1436`), once the record the run itself
wrote on the server, its manifest or displaced manifest with the marker's
run id, names every result directory the marker names
(`results.read_pull_marker`, cassini-2i57.12). Any other marker leaves out
nothing.

### Run link

A run link ties one run to the server it runs on. The fleet reads it and
never stores it, from four identities:

- The launch record on the launching machine, by run id
  (`launchstamp.py:79-86`)
- The reservation's run id on the machine (`slots.py:287-295`)
- The run id, the worktree id, and the ending that `cassini top --once`
  prints from the run's own record (`top.py:1153-1160`, `:1273`)
- The claim on the server, which holds the worktree id

The inventory takes all four in a look: its own machine's launch records,
and each machine's reservations and run records.

The following table lists a run link's phases:

| Phase | Observed as | Deadline | Exit at the deadline |
|---|---|---|---|
| `placed` | A reservation or a launch record, and no live run yet | The reservation's 15 minutes | The reservation lapses, and the link ends |
| `live` | A complete reading shows the run in a live phase (`fleet/domain.py:59`) | The run's own expiry | The run side's, in [Runtime state](runtime-state.md) |
| `ended` | The run's own record, as the run side reads it | None; terminal | None |
| `reclaimed` | The server's phase is `reclaimed`, or the machine's reclaim record names the run, and the link is not `ended` | None; terminal | None |
| `lost` | The server's phase is `failed` or `gone`, and the link is not `ended` | None; terminal | None |

The following table lists its transitions:

| From | To | Cause | Who records it |
|---|---|---|---|
| None | `placed` | `cassini run` reserves a slot and launches | The reservation and the launch record |
| `placed` | `live` | The supervisor adopts the slot and starts the run | The machine's daemon |
| `live` | `ended` | The run finishes | The run's own record |
| `placed`, `live` | `reclaimed` | The provider took the server back, or posted its notice and the machine's watcher ended the run | The server's phase, or the machine's reclaim record |
| `placed`, `live` | `lost` | The server is `failed` or `gone` | The server's phase |

The following table lists its anomalies:

| Anomaly | Detected when | Recovery rule |
|---|---|---|
| `unreadable-host` | The server of a worktree's last full run reads `unread` or `unknown` | `cassini run` refuses to launch elsewhere (`fleet/service.py:517-549`). |
| `reclaimed` | A link is `reclaimed` | `cassini status` says so, and a follow exits 75 (`main.py:4555-4591`). A follow of a run the watcher ended pulls what it left first. The caller reruns. |
| `lost` | A link is `lost` | `cassini status` names the server's last transition. The caller reruns. |
| `never-started` | A link stayed `placed` past its deadline | The reservation lapses. Nothing ran, so nothing is lost. |

The phase module owns the step from a server's phase to a run link's. The
command-line module renders it and decides nothing.

### What each command expects

The following table lists the path each command expects. Every other outcome
is an anomaly of the preceding sections, or an outcome named here:

| Command | Resource | Expected path | Other outcomes |
|---|---|---|---|
| Create: `cassini fleet up`, a waiting `cassini run` | Server | `requested`, then `booting`, then `active`, inside the provision timeout | A refused create moves to the next pool (`fleet/reconcile.py:1091-1094`). `never-arrived`, `boot-timeout`, `failed`, `reclaimed`. |
| Delete: a reconcile rule | Server | `draining` written, then `deleting`, then `gone` | A keep, which changes no phase. `open-intent`, `stuck`. |
| `cassini fleet kill` | Server | The delete path, through the same gate | A refusal changes nothing (`fleet/policy.py:619-634`). |
| Reserve: `cassini run` | Run slot | `free`, `reserved`, `held` | `refused`, `unanswered`, `lapsed`, `not-handed-back`. |
| `cassini fleet bake` | Builder, image | Builder: `booting`, `off`, `deleting`, `gone`. Image: `writing`, `ready` | `ended-early`, a wait that passes, a `failed` image. |
| Prune: the bake, reconcile | Image, snapshot, archive entry | `ready` or `failed` to `gone`; `complete` or `failed` to `removed` | `copied-again`, `unlisted-root`. A refused delete is tried on the next look. |

### What a command reports, and its exit status

Each mutation a command makes or refuses comes to an outcome
(`fleet/outcome.py`, cassini-2i57.13): a code, a reason code where the
cause has a name, and the sentence that says why. The codes are `done`,
`kept` (the fleet changed its own mind on a fresh reading), `refused` (the
fleet declined what it was asked), `blocked` (a copy did not complete),
`snapshotting` and `snapshot-retried` (a deletion waits on its snapshot),
`deleted-unpreserved`, and `failed`. Every row of a `--json` document that a
command could act on carries `outcome`, null when nothing was done, and
each key has one type and one meaning in every command (`fleet/wire.py`).

A keep of the delete gate is `kept` under reconcile and `refused` under
`cassini fleet kill`, and its reason names which keep it was
(cassini-2i57.50):

| Reason | The keep |
|---|---|
| `read-again` | A fresh reading's verdict: the rule no longer deletes the server, a box read under the fence holds a run slot, or a bake may own a builder again |
| The kill policy's code | A fresh reading under `cassini fleet kill` that the kill policy refuses, such as `occupied` or `placed` |
| `not-listed` | The server, builder, or image is no longer listed as the pool's |
| `not-fenced` | The gate could not fence the machine: another operation's live fence, or a box that could not be asked. Nothing was copied |
| `intent-open` | Another operation's draining intent is open on a machine the gate did not fence |
| `fence-lost` | At the last step, the fence holds another operation's id |
| `fence-expired` | The gate's own fence expired before its last reading. `--force` overrides this keep |

A draining intent that the gate cannot write for any other cause keeps the
server with that write's own reason, such as `provider-error`. Only a fresh
reading's keep makes kill say that it read the server again. A kill that the
gate keeps after the copy completed also says where the copy went.

Every fleet command, and `cassini run`'s fleet path, exits by one table
(`fleet/exits.py`). The following table lists it:

| Exit | Meaning |
|---|---|
| 0 | Done, or a dry run planned it. `cassini fleet status` reports and exits 0 |
| 1 | A mutation the command applied failed (a provider's refusal or error, a copy that did not complete, a deletion without its results), a listing it needed failed, a write is stuck past its deadline (`stuck`, `stranded`), or `cassini fleet reconcile` could not read or write the journal |
| 2 | The command refused what it was asked: `cassini fleet kill` of a server its policy or the delete gate keeps, a placement it cannot make (an unreadable launch host, a `--fleet-wait` that ran out), a pinned full run whose machine refuses it a slot (cassini-2i57.59), a bake whose profile declares no `[tool.cassini.bake]`, and a reconcile in a look where every machine read incomplete, whose controller is suspect and which deletes nothing on an incomplete reading. Also no fleet configured, or a configuration that is invalid |
| 75 | Nothing was done, and the same command may succeed later: the cron lock was held, or a run's server was reclaimed |

A command that both failed and refused exits 1: a failed mutation is what an
operator must look at first. Cron only logs the code. `cassini is-live` keeps
its own answers (0 live, 1 not live, 2 the daemon could not be asked), and
refuses anything but a bare worktree id with 64.

A journal error exits 1 under reconcile only (cassini-2i57.50). The
controller's journal is the record that its next look compares against, and
that look times the controller's own draining intents from it. A look that
cannot read or write the journal fails at its own work, and cron logs the
exit. `cassini fleet kill` and `cassini fleet up` journal an operation whose
intent is already on the server's label. The controller's next look reads
that label: it clears a create's `requested` intent once it lists the
server, and journals a `seen` line for a draining intent that its journal
lacks, as it does for a kill from another machine. So the operation is done:
the command warns on stderr, lists the error under `journal_errors`, and
exits by its outcome.

### Provider mapping

Optional per-server provider reads cannot erase a successfully listed pool.
If Hetzner's create-action history fails, its adapter retains the affected
server's exact identity, labels and creation time, maps that server to
`unknown`, clears any unproven self-off witness, and carries
`provider_read_error` into JSON and human diagnostics. Other listed servers
remain available. An action endpoint's 404 is not a witness that the server
is gone; only the primary resource read can provide that witness. A successful
label PUT remains successful when its follow-up action-history read fails.
Known stopping, migrating and rebuilding states stay unknown despite a
historical create error. These are adapter mapping rules, not a second
lifetime policy or a new provider deletion path.


Each adapter owns one table from its provider's words to the fleet's phases.
The following table is the mapping for all three providers:

| Phase | AWS EC2 | Hetzner Cloud | Azure |
|---|---|---|---|
| `booting` | `pending` | `initializing`, `starting` | Provisioning state `Creating`; power state `Creating` or `Starting` |
| `active` | `running` | `running` | Power state `Running` with provisioning state `Succeeded`, or with `Failed` and a report |
| `off` | `stopped`; a bake also needs the state reason `Client.InstanceInitiatedShutdown` (`fleet/aws.py:101-108`) | `off` | Power state `Stopped`, which is billed; `Deallocated` on a machine that is not Spot |
| `deleting` | `shutting-down` | `deleting` | Provisioning state `Deleting` |
| `reclaimed` | State reason `Server.SpotInstanceTermination` or `Server.SpotInstanceShutdown` (`fleet/aws.py:94`) | None: a Hetzner pool has no market (`fleet/domain.py:256-261`) | A Spot machine in `Deallocated` |
| `failed` | None from the status | The create Action in `error`, read through `GET /servers/{id}/actions`, on a server in the `booting`, `off`, or `unknown` row; see the note. A `failed` server passes the gate's second case | Provisioning state `Failed` with a power state other than `Running` |
| `gone` | The state `terminated`, which EC2 keeps listed for a while (`fleet/aws.py:83-87`). Also `InvalidInstanceID.NotFound` by id, for an instance created over an hour ago | `GET /servers/{id}` answers 404 `not_found` | Unverified |
| `unknown` | `stopping`; not listed, with no witness | `stopping`, `migrating`, `rebuilding`, `unknown` | `Stopping`, `Deallocating`, `Updating`, `Migrating`, or no power state |

A status with no row maps to `unknown`. Four rows need a note:

- **Hetzner's `failed`.** No status says it. `POST /servers` "Returns
  preliminary information about the Server as well as an Action that covers
  progress of creation", and the operation's 201 example names that
  Action's command, `"command": "create_server"`. The schema leaves
  `command` a free string ("Command executed in the Action."). Each look
  reads the Action back through `GET /servers/{id}/actions`, which "Returns
  all Action objects for a Server", asking for `status=error`: "The response
  will only contain actions matching the specified statuses." A
  `create_server` Action in `error` makes a server `failed` when its status
  is in the `booting`, `off`, or `unknown` row. A server Hetzner lists
  `running` reads `active` or `unread`, as Azure's `Failed` with `Running`
  does. `deleting` and `gone` outrank `failed`. The create's own answer is
  not read for it, and an actions read that fails fails the listing.
  Unverified: which status a failed create leaves the server in, and the
  command's name beyond the example.
- **Azure's `failed`.** Azure defines `Failed` as "Last operation on the
  virtual machine resource was unsuccessful", which covers any operation. So
  `Failed` with the power state `Running` is never `failed`: the server reads
  `active` or `unread`, with a report. `Failed` with any other power state is
  `failed`, and the gate's rule decides whether a copy comes first.
- **The AWS witness by id.** EC2's eventual consistency affects an id just
  created, per the page cited in the sources. So `NotFound` is a witness
  only for an instance older than an hour.
- **Azure's `OSProvisioningInProgress`.** It is a substate in the instance
  view, shown only for generalized images, so the mapping does not rest on
  it.

The mapping was read at the following sources:

| Source | Version |
|---|---|
| EC2 states, state reasons, `CreateTags`, and `TerminateInstances` | The `ec2` service model of botocore 1.44.9 |
| [State change events for Amazon EC2 instances](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/monitoring-instance-state-changes.html), [Tag your Amazon EC2 resources](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/Using_Tags.html), and [Eventual consistency in the Amazon EC2 API](https://docs.aws.amazon.com/ec2/latest/devguide/eventual-consistency.html) | Read 2026-11-23; the pages carry no version |
| [Spot Instance interruption notices](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-instance-termination-notices.md) | Fetched 2026-11-24, SHA-256 `21fdb08493b0f397e094fd8bf3ee9d0c3f3c7025ddfa6785838fb64748f49e31`. No git pin exists: `awsdocs/amazon-ec2-user-guide` is archived at `8a9cb02eb5a0` (2023-06-15) and holds no pages |
| Hetzner statuses, Action statuses, and a server's actions | hcloud 2.27.0, `servers/domain.py:84-100`, `actions/domain.py:41-45`, `servers/client.py:714-757` |
| Hetzner labels, Actions, errors, `POST /servers`, `PUT`, `GET`, and `DELETE /servers/{id}`, and `GET /servers/{id}/actions` | `cloud.spec.json`, `info.version` 1.0.0, retrieved 2026-11-23 |
| Azure [States and billing status](https://learn.microsoft.com/en-us/azure/virtual-machines/states-billing) | `MicrosoftDocs/azure-compute-docs` commit `40aaa64a2771acda033ca09289e1e777241f201e` |
| Azure [About Azure Spot Virtual Machines](https://learn.microsoft.com/en-us/azure/virtual-machines/spot-vms) | `MicrosoftDocs/azure-compute-docs` commit `59b79ab9d306aaa18546120b32ad2c82b05ed15f` |
| Azure [Scheduled Events for Linux VMs](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/scheduled-events) | `MicrosoftDocs/azure-compute-docs` commit `bef1b51405ad941cf7a2c0612734a4375ab22894` |
| Azure [Use tags to organize your Azure resources](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/tag-resources) | `MicrosoftDocs/azure-docs-pr` commit `fa91c9dd975e99eba2d8e105d639bc2b20edc200` |

Azure serves burst capacity only, and every provider's secrets stay in AWS
SSM (owner, 2026-11-23). Three decisions set its mapping (cassini-2i57.23):

- **Spot machines use the eviction policy `Deallocate`.** An evicted machine
  then stays listed as `Deallocated`, a state the fleet never causes. Under
  `Delete`, an eviction looks the same as a console delete. `Deallocate`
  keeps the disks, so the gate snapshots such a machine before it deletes it.
- **The controller deletes a powered-off machine.** Azure bills a machine in
  `Stopped`, and a shutdown from the guest leaves it there.
- **The phase reads two fields.** The provisioning state is "the status of a
  user-initiated, control-plane operation", and it is "separate from the
  power state".

The following table lists the provider behaviors the design rests on:

| Behavior | AWS EC2 | Hetzner Cloud | Azure |
|---|---|---|---|
| A label write | `CreateTags` adds or overwrites only the named tags (`fleet/aws.py:426-428`). It takes no condition | The request's labels "will overwrite the existing one". It takes no condition | Unverified |
| Label limits | 50 tags; a value of 256 characters | A value of 63 characters, letters, digits, `-`, `_`, and `.` | 50 tags; a value of 256 characters |
| A delete | Idempotent (`fleet/aws.py:440-442`). The instance stays listed as `shutting-down`, then `terminated` (`fleet/aws.py:83-88`) | The call "immediately removes the Server from your account" | Unverified |
| A read after a write | Eventually consistent | An Action reports when the change is complete | Unverified |
| A notice before a reclaim | Two minutes, "on a best effort basis", at `spot/instance-action`; AWS recommends checking "every 5 seconds" | None | `Preempt`, "on a best effort basis": at least 30 seconds by Scheduled Events, "up to 30 seconds" by the Spot page; Microsoft recommends polling "once per second" |

No provider offers a conditional label write, so a label cannot fence a
server. That is why the fence is a file on the machine.

A label's value is a phase name, a Unix second, or `<intent>.<op id>`, so it
fits every provider's limit.

### Layers

The following table lists the layers and what each may import:

| Layer | Modules | Responsibility | May import |
|---|---|---|---|
| Rendering | `cli.py`, `render.py` (the words), `wire.py` (the JSON), `exits.py` (the exit table), cassini-2i57.13 | Parses arguments, and prints phases, capacity, transitions, anomalies, and outcomes. Decides nothing. | The application loop, and `outcome.py` |
| Application loop | `reconcile.py`, `placement.py` (the placement use case, cassini-2i57.11), `bake.py`, `sweep.py`, and the gate (cassini-2i57.9) | Runs the eight steps of one look. Writes intents, journals, and acts. | Inventory, vocabulary, policy, phases, and ports |
| Inventory | `inventory.py` | Takes one snapshot per look. | Vocabulary and ports |
| Composition | `context.py` | Chooses every adapter once per command (`fleet/context.py:54-64`). | Every adapter |
| Vocabulary | `domain.py` | Holds the types and the label names, and builds the facts that policy and phases read. | Policy and phases |
| Policy | `policy.py` | Returns a verdict per resource and a recovery rule per anomaly, from facts. Pure. | The standard library |
| Phases | `phases.py` | Holds the phase names, derives phase and capacity, holds the transition tables and the deadlines, and classifies a step. Pure. | The standard library |
| Ports | `ports.py` | Declares the provider reader and mutator, the probe, the machine's slots, the archiver, the labels, and the journal. | Vocabulary |
| Adapters | `aws.py`, `hetzner.py`, the Azure adapter, `probe.py`, `archive.py`, the journal file, `source.py` (the bake's git mirror through `cassini/repo.py`, and its failed attempts, cassini-2i57.17), `fake.py` | Translate a provider's or a machine's answer into neutral observations. Each adapter alone speaks to its system. | Ports, vocabulary, and its own SDK |

Controller observation leases add an independent application use case,
`reaping.py`. It uses provider listings, pure `policy.control_expiry`, and the
same `gate.py` deletion authority, without a workload probe or preservation
wait. `ports.ControllerObservations` supplies short per-resource coordination;
`control_store.FileControllerObservations` owns the filesystem/flock adapter. Only
`context.py` constructs that adapter. Neither the application nor the gate
imports the adapter or opens its files directly.

One snapshot holds the following readings:

- Each pool's servers, builders, images, and snapshots, or the listing's
  error
- A read by id of each open resource the listings did not return
- Each machine's probe reading, with its run ids and endings, and each ended
  run's end and the idle timeout its profile set (cassini-2i57.62)
- Each machine's reservations, held slots, and fence
- Each archive root's entries
- This machine's launch records
- The journal's open resources

The module is `phases.py` because `cassini/lifecycle.py` is the run side's
launch module.

`tests/test_import_boundaries.py` holds the dependency rules. The design
keeps them and adds the following rules. The gate's rule replaces one list:

- `phases.py` imports only the standard library, as `policy.py` does
  (`tests/test_import_boundaries.py:296`). `domain.py` may import it.
- The Azure SDK is importable from the Azure adapter alone, as `hcloud` and
  `boto3` are from theirs (`tests/test_import_boundaries.py:64-69`).
- Only the gate calls a provider's delete, and only the gate mints the
  `Condemned` it takes (`tests/test_guards_fleet_one_delete_gate.py`). The
  gate's type replaced `PROVIDER_MUTATORS` (cassini-2i57.9).
- One function writes a server's labels, phase, intent, and clocks together,
  as `_write_stamps()` writes the clocks (`fleet/reconcile.py:168-199`).
- One module appends to the journal.
- No module outside an adapter names a provider's status word.
- Only `cli.py` imports `typer`, and it imports no policy, vocabulary, or
  port (`tests/test_import_boundaries.py`, cassini-2i57.13).
- A command's `--json` document is serialized in `wire.py` alone; an
  adapter serializes only its own system's format
  (`tests/test_guards_fleet_one_wire.py`).
- Code outside `cassini/fleet/` imports the facades only, `exits.py` and
  `render.py` among them, which `cassini run`'s fleet path exits by and
  says (`tests/test_import_boundaries.py`).

The phase write rides the label write a look already makes for the clocks,
so recording a phase adds no call per server.

### Tracing

Every journal line carries the ids that tie it to the resources on both
sides of it. The following table lists them:

| Id | Read from | Ties |
|---|---|---|
| `run_id` | The launch record, the reservation file, and `cassini top --once` | A run to its slot and its server |
| `wid`, the worktree id | The claim label and `cassini top --once` | A run to the server created for it |
| `slot` | The reservation file | A run to its place on the machine |
| `server_id`, `server` | The provider's listing | A server to its journal lines across a reused name |
| `pool`, `provider` | The label `cassini.pool` and the configuration | A server to its policy and its adapter |
| `image_id` | The provider's listing | A server to the image it boots, and a snapshot to its server |
| `op` | Made for each operation, and written to `cassini.intent` and the fence | An intent to its result and to the look that confirms it |

The journal is one JSON object per line, in
`~/.local/state/cassini/fleet-journal.jsonl` on the machine that wrote it.
The controller's journal holds every transition its looks observed. A
client's journal holds the lines of its own placements. The following table
lists a line's fields:

| Field | Value | Meaning |
|---|---|---|
| `at` | A UTC time, to the second | The writer's clock when it wrote the line |
| `writer` | A host name and a command | Which machine and command wrote the line |
| `op` | 12 hexadecimal characters, or `guard` | The operation the line belongs to |
| `event` | `intent`, `result`, `seen`, `transition`, `anomaly`, `adopted`, or `carried` | What the line records. `seen` starts the deadline of another writer's intent that this journal holds no line for, and records the intent on the server, so a server that then goes reads as that deletion. A `seen` line with the outcome `ended` says a look no longer finds that intent there, so the next one of the same op on that server, the idle guard's every time, is seen afresh (cassini-2i57.60) |
| `entity` | `server`, `builder`, `image`, `snapshot`, `slot`, `archive`, or `run` | The kind of resource |
| The ids | Strings, or null when not known | The correlation ids of the preceding table |
| `from`, `to` | Phase names | The recorded phase and the observed one |
| `intent` | `requested`, `draining`, or null | The intent recorded when the line was written |
| `class` | `expected`, `skipped`, or `anomaly` | The step's class, with `anomaly` naming which |
| `verb`, `outcome` | A command's verb, `create` or `delete`, and what the call came to: `done`, `kept`, `failed`, `snapshotting`, or `reverted` | Set on `intent` and `result` lines; `ended` on a `seen` line, and `started` or `ended` on a deadline anomaly's |
| `rule` | A policy rule or a recovery rule | Why the fleet acted |
| `reading` | The provider's own status words, the probe's tri-state answer and error, the live run ids, and the clocks | The observation that caused the line |

A line never holds user data or a credential. A rotation starts the next
file with one `carried` line per resource whose last phase is not terminal,
so a reader needs one file. An `orphaned` server is carried until an operator
closes it.

`cassini fleet trace <id>` takes a run id, a worktree id, a server's name or
id, or a pool. It reads its own machine's journal and takes one live look.
It prints the chain upward, from run to slot, server, pool, and provider,
and downward, from pool to runs. Each line says whether a journal or the
look supplied it, and where the two disagree. The command changes nothing.

`--journal <file>` adds another machine's journal, and the option repeats.
The command joins lines by `op` and by the ids, never by time alone. It
orders them by `at` and names each line's writer, because two machines'
clocks can differ. On the controller, the default journal already holds every
observed transition. A client's journal adds the placements that client
made.

### Prior art

Cluster API's
[`machine_phase_types.go`](https://github.com/kubernetes-sigs/cluster-api/blob/5d67371e62c15ccb4ec03b1174b711738c0cd30f/api/core/v1beta2/machine_phase_types.go)
names phases from `Pending` to `Deleted`. Its comment warns that "controllers
should not use the Machine Phase field value when making decisions about what
action to take". The fleet follows it: the recorded phase classifies and
reports, and a fresh reading decides.

Karpenter's
[Disruption](https://karpenter.sh/docs/concepts/disruption/) page, read
2026-11-23, marks a node before it acts on it. A taint stops new pods, and a
finalizer holds the node object until the controller has drained the node
and ended its instance. The fence and the `draining` intent are the same
mark. The fence sits where admission happens, because a label cannot be
written conditionally.

## Invariants

1. Every decision is a function of one look. No label and no journal line
   justifies a mutating call. The one label that times a deletion is a
   builder's `cassini.deadline`, under its row in "Departures".
2. A failed listing, an incomplete reading, and an empty answer are three
   values. `unknown` never reads as idle, free, or `gone`.
3. `gone` needs a positive witness from the provider. Absence from a listing
   is `unknown`.
4. Phase, intent, and capacity are separate fields. The observed phase reads
   no label and no journal line, and capacity comes only from a complete
   reading.
5. Every phase that waits on a call, a boot, or a copy has a deadline and a
   named exit. A look reports a phase past its deadline.
6. A recorded intent precedes every mutating call. A later look confirms the
   call, never its return value.
7. Every deletion of a reachable server takes the fence first, and reads the
   machine's reservations, held slots, and runs after it and again before
   the call. A fence has one owner, and only its owner removes it.
8. A server is deleted without a copy only in the gate's three cases. A
   record can block such a deletion and can never enable one. Every other
   deletion preserves the results first, by a path that ends.
9. Every change of phase writes one journal line, and so do the start and
   the end of an `unknown` episode. A look that changes nothing writes none,
   and a repeated report writes none. The journal times only a report.
10. Every journal line carries the ids that tie it upward to its pool and
    downward to its run.
11. No module outside an adapter names a provider's status word. An adapter's
    mapping covers every status its SDK lists, and maps any other to
    `unknown`.
12. One function writes a server's labels. It never moves a clock back, and
    it never replaces a value it cannot read, or another operation's
    `draining` intent before that intent's deadline. The deadline has passed
    once a look reports `open-intent`, or once the gate has taken the fence
    itself, since a fence's expiry is its intent's deadline.
13. The controller, the journal, and any label can be lost at any moment
    without a wrong deletion by the controller. The idle guard deletes
    without a copy once every run root has a pull marker, or 24 hours after
    the newest run ended. A server the
    controller cannot reach has no fence. Both are rows in "Departures".

## Done when

Fleet state is done when every line names a passing test and the gaps table
is empty:

| Done when | Test | Bead |
|---|---|---|
| Every decision is a function of one look, and no label or journal line justifies a mutating call. | `tests/test_fleet_deletion_safety.py::test_one_look_lists_each_pool_once_for_all_its_stamps`, `tests/test_fleet_intents.py::test_an_intent_label_this_version_cannot_read_is_never_written_over_and_the_deletion_rules_still_apply` | none |
| A failed listing, an incomplete reading, and an empty answer stay three values; `unknown` never reads as idle or free. | `tests/test_fleet_reconcile.py::test_an_unreachable_reading_never_counts_as_idle`, `tests/test_fleet_read_side.py::test_a_reading_the_parser_cannot_use_is_incomplete_never_a_raise`, `tests/test_fleet_look_reads_slots.py::TestASlotListingThatFailsIsNeverNoReservations::test_a_box_that_cannot_run_the_listing_reads_the_machine_incomplete` | none |
| `gone` needs a positive witness from the provider. | `tests/test_fleet_transitions.py::test_a_server_neither_listed_nor_witnessed_gone_is_unknown_then_stuck`, `tests/test_fleet_phases.py::test_an_instance_ec2_lists_terminated_is_gone_takes_no_room_and_is_never_read` | none |
| Phase, intent, and capacity are separate fields, and capacity comes only from a complete reading. | `tests/test_fleet_phases.py::test_the_observed_phase_is_the_providers_word_mapped_and_the_probe_in_the_pages_precedence`, `tests/test_fleet_phases.py::test_a_server_its_provider_reports_down_offers_no_slot_even_when_its_probe_answers` | none |
| Every phase that waits has a deadline and a named exit. | `tests/test_fleet_transitions.py::test_booting_past_its_window_is_a_boot_timeout_journalled_once`, `tests/test_fleet_transitions.py::test_deleting_past_its_provision_timeout_is_stuck` | none |
| A recorded intent precedes every mutating call, and a later look confirms the call. | `tests/test_fleet_intents.py::test_a_create_records_requested_and_the_first_look_that_lists_it_confirms_and_clears_it`, `tests/test_fleet_intents.py::test_a_delete_records_draining_first_and_the_next_look_reads_it_as_asked` | none |
| Only the gate deletes, it takes the fence first and reads the machine again before the call, and only a fence's owner removes it. | `tests/test_guards_fleet_one_delete_gate.py::test_only_the_gate_deletes_a_server_or_mints_what_a_delete_takes`, `tests/test_fleet_fence.py::test_a_reservation_tried_while_the_server_is_copied_is_refused_by_the_fence_and_the_server_goes`, `tests/test_fleet_fence.py::test_a_slot_a_supervisor_that_ignores_the_fence_takes_keeps_the_server_at_the_last_step`, `tests/test_fleet_fence.py::test_only_the_fences_owner_removes_it` | none |
| A server goes without a copy only in the gate's three cases, and a record can block that route but never enable it. | `tests/test_guards_fleet_no_copy_reads_every_record.py::test_every_no_copy_route_in_policy_reads_every_record_of_a_past_reading`, `tests/test_fleet_failure_rules.py::test_anything_found_or_recorded_on_a_never_read_server_has_it_copied_first`, `tests/test_fleet_transitions.py::test_a_failed_create_no_look_ever_read_goes_with_no_copy_only_under_case_2` | none |
| Every change of phase writes one journal line, a look that changes nothing writes none, and one adapter writes the journal. | `tests/test_fleet_transitions.py::test_one_line_per_change_and_none_for_a_look_that_changes_nothing`, `tests/test_guards_fleet_one_journal_writer.py::test_only_the_journal_adapter_appends_to_the_journal` | none |
| Every journal line ties up to its pool and down to its runs. | `tests/test_fleet_transitions.py::test_a_server_deleted_behind_the_fleets_back_while_full_is_unrequested_and_its_runs_are_lost` | none |
| No module outside an adapter names a provider's status word, and each adapter maps every status its SDK lists. | `tests/test_guards_fleet_provider_status_words.py::test_no_fleet_module_outside_an_adapter_names_a_provider_status_word`, `tests/test_guards_fleet_provider_status_words.py::test_each_adapter_still_holds_a_table_covering_its_sdks_words` | none |
| One function writes a server's labels; it never moves a clock back or writes over another operation's live intent. | `tests/test_guards_fleet_label_writes.py::test_every_label_write_goes_through_the_one_writer`, `tests/test_fleet_deletion_safety.py::test_no_controller_label_write_moves_a_clock_back_or_drops_a_label`, `tests/test_fleet_intents.py::test_another_writers_live_intent_keeps_a_server_the_gate_cannot_fence` | none |
| A controller stopped between an intent and its call finishes or reverts the operation at its next look. | `tests/test_fleet_intents.py::test_a_controller_stopped_between_the_intent_and_the_call_finishes_or_reverts_on_its_next_look` | none |
| The idle guard reads the run roots' pull markers and the fence before it deletes a server. | `tests/test_fleet_idle_guard.py::test_an_idle_server_is_fenced_and_its_intent_recorded_before_it_deletes_itself`, `tests/test_fleet_idle_guard.py::test_a_slot_held_or_reserved_keeps_the_server_and_its_own_fence_is_removed`, `tests/test_fleet_idle_guard.py::test_another_operations_live_fence_keeps_the_server_and_stays_its_own`, `tests/test_fleet_idle_guard.py::test_a_run_directory_no_client_pulled_keeps_the_server_for_a_day_after_the_newest_run_ended`, `tests/test_fleet_idle_guard.py::test_a_pull_marker_counts_only_for_the_run_the_directory_records_as_its_current_one`, `tests/test_fleet_intents.py::test_the_idle_guards_deletion_a_look_saw_coming_reads_as_expected` | none |

## Gaps on `feature/fleet`

The following gaps separate `feature/fleet` at `749ee04` from the design:

| Gap | Where | Bead |
|---|---|---|
| A create the provider answered and no look ever lists is not reported `never-arrived`: its answer closes its intent. A look that journals nothing (`cassini fleet status`, a client's look) cannot record an arrival, so a server that came and went unseen by this journal would read as never arrived on every look. | `fleet/transitions.py`, `_never_arrived` | cassini-2i57.23 |
| A server's reclaim becomes a run's state in the command-line module. A run whose server is gone reads `unknown`. | `main.py:2176-2181`, `:4555-4583`, `:2752-2759`, `fleet/service.py:481-488` | cassini-2i57.23 |
| The port replaces a server's whole label map, though EC2 can write one tag. | `fleet/ports.py:82-84`, `fleet/aws.py:424-436` | cassini-2i57.23 |
| The probe's reading is a boolean `complete`, with where an incomplete one failed beside it (the controller, the way, or the machine; cassini-2i57.9), but no tri-state reading of its own. | `fleet/domain.py:436`, `:497-509` | cassini-2i57.23 |
| A look is one snapshot of servers only. Snapshots, builders, archive entries, and each label write list separately. The look reads the journal (cassini-2i57.23), and of this machine's launch records only the hosts they name (cassini-2i57.9). The journal rotates past 4 MiB or 30 days and carries each open server, intent, live run and waiting create into the next file (cassini-2i57.36); the rotated files are never deleted. | `fleet/inventory.py:122-156`, `fleet/reconcile.py:191`, `:827-834`, `fleet/sweep.py:78` | cassini-2i57.23 |
| `reconcile.py` imports the archive adapter for an entry's name. | `fleet/reconcile.py:500-508` | cassini-2i57.16 |
| A look reads the idle guard's deletion as expected only when it saw the guard's intent first. The guard acts only while no controller sees its server: Hetzner removes a deleted server and its labels at once, seconds after the guard writes `draining.guard`, and on AWS the guard writes no tag. So the next look of a controller that was stopped reads `unrequested-delete`. The lead's decision: close it by inference in the controller, from the journal's last reading of the server idle past the guard's limit, rather than by a record that outlives the server. | `fleet/transitions.py`, `_unlisted` | cassini-2i57.64 |
| On AWS the guard reads its tags from the instance metadata and writes none: it signs no request, and whether the instance role may call `CreateTags` is unverified. Its fence on the box is its only record, so its power-off reads as `unrequested-delete` (invariant 6). | `fleet/cloud-init.yaml`, `idle-guard.py`, `Aws.mark` | cassini-2i57.60 |
| A box that no run has reached holds no slot script, so the guard cannot fence it: it reads the box's `.slots` at both of its readings, and deletes the server unfenced while that holds nothing but the cap file. Admission is open throughout, so a reservation taken after the guard's second reading, in the time its delete call takes, is lost, and its run fails at its sync. | `fleet/cloud-init.yaml`, `idle-guard.py`, `unfenced` | cassini-2i57.60 |
| The guard writes a Hetzner server's labels whole, as it read them a moment before, since Hetzner takes no partial or conditional label write. A stamp the controller writes in that moment is lost (invariant 12); one it writes after the intent keeps the server at step 6. | `fleet/cloud-init.yaml`, `idle-guard.py`, `Hetzner.mark` | cassini-2i57.60 |
| The packed scripts on a live server: `write_files` decoding `gz+b64` is read in cloud-init's source and tested against the tests' own decoder, not yet on a server. | `fleet/cloudinit.py`, `_packed` | cassini-2i57.60 |
| A server whose pool left the configuration is never listed, because each listing selects one configured pool. | `fleet/inventory.py:113-119` | cassini-2i57.32 |
| No `cassini fleet trace` command exists. | `fleet/cli.py` | cassini-2i57.28 |
| A detached run whose machine is reclaimed is pulled by no one inside the notice: the watcher pushes nothing, and the controller's look neither reads the record nor copies at once. | `fleet/cloud-init.yaml`, `fleet/reconcile.py` | cassini-2i57.30 |
| `cassini follow` returns a supervisor's raw exit code, so a run the watcher ended exits 137 there, not `reclaimed`. | `main.py`, `follow` | cassini-2i57.30 |
| Every server carries the watcher, a Hetzner server and a builder included, which have nothing to watch: 3.9 KB of the Hetzner user-data limit, packed. | `fleet/cloud-init.yaml` | cassini-2i57.30 |
| A client of an older `feature/fleet` that follows a run the watcher ended reads it unrecorded and exits with the kill's code, never 0. No live notice has been seen yet: the watcher is proven against a fake IMDSv2 only. | `main.py`, `fleet/cloud-init.yaml` | cassini-2i57.30 |
| No Azure adapter exists, and `Provider` names two providers. | `fleet/domain.py:249-253` | cassini-2i57.29 |

## Decisions

The following decisions settle points the design left open (lead,
2026-11-23, cassini-2i57.24):

- **A snapshot being written reports, never deletes.** Its deadline is 3 hours
  after its creation, and its exit is the anomaly `stuck`. The server that
  waits for it is kept. A large first EBS snapshot can take over an hour
  (`fleet/policy.py:434-436`), and a deletion while it is written loses the
  results it stands in for.
- **The other writer's `draining` and `deleting` reuse pool timeouts.** They
  are the unreachable timeout and the provision timeout.
- **The fence is a file on the machine, and the labels are advisory.** No
  provider offers a conditional label write.
- **The fleet project's Hetzner token on each server is accepted.** Hetzner
  offers no token scoped to one server.
- **The reclaim watcher runs on the machine, as root, from its cloud-init**
  (cassini-2i57.30). The metadata block refuses the runs' uid the metadata
  address, a supervisor ran `main`'s code while `feature/fleet` was
  unmerged, one notice is one machine's, and the controller looks every two
  minutes. The page's "Reclaim watcher" has its rules.
- **It records first, then ends the runs, and pushes nothing.** No credential
  on the machine reaches a store of results, and adding one is the owner's
  call. The follower's own pull moves the results inside the notice; on
  Azure the disks outlive the eviction.
- **A run the watcher ended reads `reclaimed` and exits 75.** The run side
  reads the record only for a run with no record of its own, and maps
  `reclaimed` to fleet/exits.py's RETRY.
- **A bake's timeout has a ceiling of 300 minutes.** `--timeout-minutes`
  takes at most 300, four times the 75-minute default. A bake owns its
  builder for twice its timeout plus ten minutes
  (`fleet/policy.py:503-508`). So a builder whose `cassini.deadline` cannot
  be read is deleted at its creation plus 610 minutes, never earlier
  (cassini-2i57.27).

## Order

The work lands in the following order:

1. cassini-2i57.25, the slot reservations in every look, which the gate's
   last reading needs.
2. cassini-2i57.9, the gate and the fence, where the `draining` intent and
   the last reading meet.
3. cassini-2i57.23, the phases, the recorded labels, the transition tables,
   the tri-state reading, and the journal.
4. cassini-2i57.13, the JSON keys for phase, intent, capacity, transition,
   and anomaly.
5. cassini-2i57.26 to cassini-2i57.28, then the Azure adapter
   (cassini-2i57.29) after the fleet release.

## Controller observation lease (cassini-zly5)

`policy.control_expiry` owns the independent resource lifetime rule. A managed
ephemeral worker expires at the later of provider creation and its last
complete controller observation, plus its pool's `unreachable_timeout_s`
(default 3600 seconds). The controller persists that observation in private
atomic records under
`~/.local/state/cassini/controller-observations` (or `XDG_STATE_HOME`). Each
record and lock is bound to provider, pool, instance ID and UTC creation time.
Provider metadata writers cannot overwrite this clock. A missing, malformed,
or implausibly future stamp falls
back to provider creation; a controller restart does not grant another hour.

Only applying reconciliation publishes this stamp, immediately after its
complete observation and before ingestion, copies, or snapshot work. Placement,
`fleet status`, failed probes, and partial observations never renew it. The
shared `cassini.seen-at` retains its existing workload-policy meaning.

`fleet reap --apply` enforces expiry using provider capabilities only. The
composition root supplies no probe, fence, archive, or SSH configuration writer.
The deletion gate acquires short per-instance coordination, lists the resource
again, verifies its ID, creation time and pool ownership, reads the canonical
controller observation under that lock, and calls the existing sole provider deletion boundary. A completed renewal cancels
a stale deletion plan. Permanent configured names and foreign resources are
excluded. Local locks coordinate the single controller's processes; they are
not distributed compare-and-swap for multiple controller hosts.

Normal reconciliation still uses its conservative all-probes-failed and
preservation rules. They cannot extend the separate controller lease. At
expiry, a live run or final results may be lost: the reaper does not wait for
an unreachable copy or a stuck snapshot. It records that final results are
unverified and retains existing central archives without inventing receipts.
An audit-write failure is reported but cannot veto expiry; a busy main audit
log is not waited on. A provider failure is reported and retried, never called
a successful deletion. An accepted API call is not termination confirmation.

The installed sweep runs every two minutes under its own lock, offset from
reconciliation. It does not take the main reconciliation lock. Thus expiry
is attempted on the first successful sweep after the deadline, allowing the
scheduler interval, listing/API duration, and retries. This requires a running
controller VM and provider access. The existing worker idle guard supplies
separate best-effort idle cleanup; neither guard guarantees reclamation if
both execution sites or the provider API are unavailable.

Rollout must publish leases for readable existing workers before installing
the new cron entry. Inspect `fleet reap --json` first: an old unreadable worker
without a controller stamp is already expired, rather than receiving a new
rollout grace period.

A configuration pointing at `controller_host` or the explicit
`CASSINI_FLEET_CONTROLLER` override is a client context: `fleet reap` refuses
there, and applying reconciliation does not publish controller clocks. Run
the reaper on the authoritative controller with its persistent state directory.
Deleting or moving that state loses observation history: absent records expire
from provider creation, so reseed healthy instances before enabling a new
controller. The observation records are control state and must persist with
the controller, alongside its configuration and journal.
