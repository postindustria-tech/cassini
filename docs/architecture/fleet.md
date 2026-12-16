# Fleet: burst capacity for full runs

The fleet places each full salesagent run on a machine with room for it,
across permanent machines and temporary cloud servers. It creates servers on
Hetzner Cloud and AWS EC2 when every machine is full, and it deletes them once
they have been idle for a set time. The code lives in `cassini/fleet/`, and the
epics are cassini-9rx5 and cassini-2i57; the phases, transitions, and the
journal it observes through are [Fleet state](fleet-state.md)'s, and the
operator's procedures are in the [fleet runbook](../fleet-runbook.md).

Each rule on this page names the module or function that implements it.

## Why

Full salesagent runs are CPU-bound. On worker-a-vm (EPYC 7401P, 40 vCPU,
196 GB), three concurrent stacks drive the load average to 82–100, so each run
slows down long before memory runs out. Demand comes in bursts: between
2026-11-17 and 2026-11-22 the box ran one run for 1,418 minutes, two for 209,
three for 155, and four or more for 23. A second permanent box at about €240 a
month sits idle most of that time.

Two full runs on one machine are slower than one run each on two machines, and
they fail tests that pass alone. On an m7a.12xlarge, two runs at once took
60.6 minutes each against 33.1 minutes for one, and hit the OOM killer. On a
c7a.24xlarge, two runs at once took 36.5 and 36.8 minutes against 22.0, and
failed 22 and 26 tests against 1 (cassini-9rx5.8). So the fleet never
oversubscribes a machine, and it starts a server rather than queue a run
(bd memory `cassini-fleet-optimizes-for-fastest-execution`).

The goals:

- Place each full run on a machine with room for it, across permanent machines
  and temporary servers.
- Create a temporary server when no machine has room, up to each pool's cap,
  and never queue one run behind another.
- Delete a temporary server once it has been idle for its idle timeout, 30
  minutes by default: the timeout of the project whose run ended last on it,
  else its pool's. Keep a Hetzner server past it to the last minutes of the
  hour it is billed for anyway (cassini-2i57.62).
- Give agents one command for fleet status and one to delete a server.
- Keep no record of what exists other than the providers and the machines
  themselves.

Non-goals: slice placement (`cassini test` keeps its single host), and a
durable job queue.

## Design

### Sources of truth

The fleet keeps no state file. Each fact has one owner, and every command reads
it fresh (`service.status`):

Configuration (`~/.config/cassini/fleet.toml`)
: The permanent machines, their run capacity, and the pools with their policy.
  Only a person edits it (`config.load`).

Provider labels
: Which temporary servers, builders, images, and disk snapshots exist, which
  pool each belongs to, and the clocks the controller times them by. Hetzner
  keeps them as server and image labels; AWS keeps them as EC2 tags
  (`aws._labels`). Each configured pool supplies its managed servers
  (`inventory.pool_machines`). Status and reconcile also list ephemeral
  servers across the provider scopes the configuration can still reach
  (`inventory.scan_orphans`). Only the per-pool listings feed placement and
  deletion decisions.

Each machine's Docker daemon
: Which runs are live on it and of what kind. The fleet reads it through
  cassini's own per-host observation, `cassini top --once`, run once per
  machine in a child process (`probe.CassiniProbe`). The same reading names,
  for each run whose supervisor exited, when it ended and the idle timeout
  its project's profile set (`labels.IDLE_TIMEOUT`, cassini-2i57.62).

#### Why not Terraform, OpenTofu, or Pulumi

Infrastructure-as-code tools keep their own state file, which is a second
record of what exists. That record drifts whenever a server is created or
deleted outside a plan, and reconciling it is a slow `refresh`. These tools fit
long-lived infrastructure that changes on review. The fleet changes every few
minutes and needs its answer from the provider itself. The AWS account's IAM
user, instance role, and ECR repositories are long-lived, so pi-terraform owns
them (cassini-9rx5.31).

### Layers

Dependencies point one way, from the top of this list to the bottom:

1. `cli.py`: the `cassini fleet` Typer commands. It parses arguments, calls the
   services, and renders text or JSON.
2. `service.py` and `reconcile.py`: the application services. `service.py`
   lists, observes, places, and renders cloud-init; `reconcile.py` stamps,
   creates, and deletes. `bake.py` makes images, and `sweep.py` finds the
   builders a stopped bake left. `gate.py` is the delete gate: every server
   deletion passes it (cassini-2i57.9).
   `reaping.py` enforces controller observation leases using provider and canonical controller
   observation facts; it receives no probe, archive, or SSH capability.
3. `domain.py` and `policy.py`: pure decisions over one snapshot and a clock
   value, with no I/O.
4. `ports.py`: the `CloudReader` and `CloudMutator`, `MachineProbe`,
   `Archiver`, and `NameLedger` protocols, and `Condemned`, the one thing a
   server delete takes.
   `ControllerObservations` coordinates short lease publications and expiry calls;
   application services and the gate receive this port from the context.
5. Adapters, each the only module that talks to its system: `hetzner.py`
   (`hcloud`), `aws.py` (`boto3` and `botocore`), `probe.py`, `archive.py`,
   `sshconfig.py`, `config.py`, `ledger.py` (the server-number record,
   cassini-2i57.16), and `fake.py`, which `CASSINI_FLEET_FAKE=<path to a JSON
   world>` selects for tests.
   `control_store.py` owns the local files and flocks implementing `ControllerObservations`.
6. `cassini/fsutil.py`, shared by the adapters: the one atomic write and the
   one cache-directory convention (cassini-2i57.18). `cassini/slots.py` keeps
   its own atomic write, because it is piped to a box and runs there alone.

The local source checkout is a separate store owned by `cassini/repo.py`.
It holds an adjacent canonical-path kernel lock for clone/fetch/reset/clean,
with bounded acquisition and Git commands. Only writers of that cache wait;
this is independent of fleet capacity and never holds a run slot. The policy
in `srccache.py` reports fixed operation/category/exit-code diagnostics without
URLs or raw Git output and preserves strict freshness for image builds.
A launch copies its build context aside and rehashes it before daemon writes;
concurrent refreshes cannot change the staged bytes. Symlinks are refused in
that context rather than reading external targets. `repo.py` therefore owns
its store's `fcntl` import, just as each archive/ledger adapter owns its lock.

`tests/test_import_boundaries.py` enforces the layers:

- `hcloud` is importable only from `hetzner.py`, and `boto3` and `botocore`
  only from `aws.py`.
- `policy.py` and `phases.py` import only the standard library, and
  `domain.py` nothing but them.
- Code outside `cassini/fleet/` imports only `cli.py`, `service.py`, and
  `reconcile.py` (`FLEET_FACADES`).
- `reconcile.py`, `sweep.py`, and `gate.py` reach the outside only through the
  ports. `reconcile.py` imports neither `fcntl` nor `tempfile`: the lock and
  the atomic write belong to the ledger and to `fsutil`
  (`tests/test_import_boundaries.py`, `tests/test_guards_one_atomic_write.py`,
  cassini-2i57.16, cassini-2i57.18).
- `launching.py` owns the local preparation record and its kernel lock
  (cassini-36tr). Like the ledger and archive stores, it alone locks its own
  files. `service.py` exposes preparation identity and archive retrieval to
  the CLI; the CLI does not import these adapters or their configuration.
- `archive_reader.py` is a standalone reader sent to a controller. It holds
  that archive entry's locks while snapshotting verified artifacts.
  `archive_snapshot.py` owns the temporary local materialization and cleanup;
  the controller transport delegates process execution to `runtime.py`.
- Only `gate.py` calls a provider's `delete_server`, and only `gate.py` mints
  the `Condemned` it takes (`tests/test_guards_fleet_one_delete_gate.py`). A
  module handed a `CloudReader` has no delete to call, which mypy checks.
- One contract suite holds every adapter of a port to the port's promises,
  over the fake, Hetzner against a local HTTP server, and AWS against the
  botocore stub (`tests/test_fleet_ports_contract.py`, cassini-2i57.16).

### Providers and pools

#### Ordered pools

Each `[[pool]]` entry is one provider, one market, one set of timeouts, and one
archive (`domain.Pool`). Pools are tried in the order the file lists them, for
placement and for scale-up alike (`config._pools`). The intended order is
placement's: permanent machines first -- worker-a-vm, `max_runs = 2` -- then
AWS spot, then AWS on-demand, then Hetzner Cloud ccx63 last, the most
expensive per hour and billed every started hour in full (owner, 2026-11-23;
`config.py`'s own docstring says the same). When a pool refuses a create,
for lack of stock or any other provider error, the rest of the request moves to
the next pool (`reconcile.up`). A pool that cannot be listed is never created
in, because its server count is unknown (`policy.scale_up`).

`context.build()` builds each pool's adapter, once per command, with the
probe, the archives, and the server-number ledger (fleet/context.py,
cassini-2i57.5, cassini-2i57.16). A Hetzner pool's
API token comes from what its `token_file` names, a file or an SSM parameter,
or from `HCLOUD_TOKEN` when it names none. An AWS pool names an AWS profile,
never keys (`context._aws_provider`).

#### Hetzner Cloud

- The adapter tries each (server type, location) pair in the pool's order.
  `resource_unavailable` and `placement_error` move to the next pair, and a
  request every pair refuses raises `OutOfCapacity` (`hetzner._create`).
- Every server is created with IPv4 only, so it takes one primary IP. The
  salesagent build pulls from ghcr.io and github.com, which have no AAAA
  records (`domain.ServerRequest.ipv6`).
- The pool's `firewalls` are attached at creation by name or id
  (`hetzner._firewall`). The firewall allows no inbound TCP, and inbound UDP
  on port 41641 only, for Tailscale's direct connections. The fleet does not
  create it.
- The pool's `image` is a snapshot id, the description of the newest available
  snapshot, or a system image name, tried in that order (`hetzner._image`).
- Deletion removes the server. Stopping it is not enough, because Hetzner
  bills stopped servers.
- The pool's token belongs to a Hetzner project that holds only the fleet,
  because every server carries it for its idle guard.

#### AWS EC2

- Every create is one `CreateFleet` request of type `instant`, with one
  override per (instance type, zone) and the pool's type order as priority
  (`aws.AwsProvider._fleet_request`). Spot uses `capacity-optimized-prioritized`
  and terminates on interruption; on-demand uses `prioritized`.
  `InsufficientInstanceCapacity` and `UnfulfillableCapacity` raise
  `OutOfCapacity`.
- The region is `eu-central-1` unless the pool names another, the one region
  the IAM policy allows (`aws.connect`). Servers launch into the default VPC's
  default subnet of each listed zone (`aws._default_subnets`).
- Every resource carries `Project=cassini-fleet` and the pi-terraform `Owner`
  tag, and the IAM policy refuses a create without `Project`
  (`aws._REQUIRED_TAGS`). Fleet labels are EC2 tags beside them.
- The adapter makes the `cassini-fleet` security group on first use. Its only
  inbound rule is UDP 41641 (`aws._security_group`).
- A launch template carries what an override cannot: the security group, the
  `cassini-fleet-server` instance profile, IMDSv2 required with a hop limit of
  1, instance metadata tags enabled, and the shutdown behavior. Servers
  terminate on shutdown; the bake's builder stops (`aws._launch_template`).
- The root volume is gp3, by default 600 GB, 500 MiB/s, and 6,000 IOPS, deleted
  on termination.
- The pool's `image` is an AMI id, an SSM parameter path, or the description of
  the newest available AMI of the account's own that carries `Project`
  (`aws._image`).
- An instance whose state reason is `Server.SpotInstanceTermination` or
  `Server.SpotInstanceShutdown` lists as `reclaimed` (`aws._cloud_server`).
  `cassini status` then reports the run as reclaimed, never as a test failure,
  and a follow exits 75 (`main._exit_if_reclaimed`). Inside EC2's two-minute
  notice, before the listing says so, the server's reclaim watcher has
  already ended the run and recorded why (see "Reclaim watcher").
- AWS user data goes gzip-compressed, because EC2's 16 KiB limit counts the
  bytes it receives. The adapter refuses user data over the limit
  (`aws._refuse_what_ec2_cannot_honor`). Hetzner takes uncompressed user data
  up to 32 KiB.

#### Server names

Every server is `<pool>-<n>` (`policy.next_names`). The number is past the
highest the pool lists, past the highest this machine handed out for the pool,
and no lower than the Unix second it is handed out in: which numbers this
machine handed out is the `NameLedger` port's to say (`ports.NameLedger`),
whose file adapter, `fleet/ledger.py`, the context builds once per command,
real with a fake world too, as the journal is (cassini-2i57.16). The
record lives in `~/.cache/cassini/fleet-server-numbers/<pool>`. No name is
handed out twice, because a deleted server's ephemeral Tailscale node lingers,
and a node under a reused hostname gets a suffixed MagicDNS name. A pool name is
a lowercase DNS label of at most 52 characters, so `<pool>-<n>` stays one DNS
label (`config._POOL_NAME`).

### Networking

A fleet server is reachable only over the tailnet (cassini-9rx5.11):

- Its cloud-init joins Tailscale under the server's name with the pool's auth
  key, then deletes the key file (`cloud-init.yaml`, runcmd). The key is
  reusable, ephemeral, pre-approved, and tagged `tag:cassini-fleet`, so a
  deleted server leaves the tailnet on its own.
- The Hetzner firewall and the AWS security group let no TCP in, so the public
  address refuses SSH.
- `sshconfig.write` writes `~/.ssh/cassini-fleet.conf` from the providers'
  listing, one `Host fleet-<name>` per server. `HostName` is
  `<name>.<tailnet_domain>`, or the bare name when the pool sets no
  `tailnet_domain`. Each host accepts an unknown host key, keys it by
  `fleet-<name>-<id>`, keeps it in `~/.ssh/cassini-fleet.known_hosts`, and
  multiplexes calls over one connection. The file serves every fleet
  configuration on the machine: a write replaces the sections of the pools
  its configuration lists and keeps every other pool's, under a lock beside
  the file (cassini-mkhr).
- `service.write_ssh` is the file's one writer. Every `cassini fleet` command
  that lists servers rewrites it before it reads any machine, and `cassini run`
  rewrites it on every placement look and after every create
  (`service.status`'s `on_listed`, cassini-9rx5.36). The owner adds the
  `Include` line it prints to `~/.ssh/config` once.

### Machines

Permanent machine
: Declared in configuration, never created or deleted by the fleet, and
  reached by its SSH alias. Its capacity is its `max_runs`.

Temporary server
: A cloud server labelled `cassini.fleet=ephemeral`, reached by the alias
  `fleet-<name>`. Its capacity is its pool's `runs_per_server`
  (`domain.ephemeral_machine`).

`domain.assess` derives each machine's state from one observation; nothing
stores it:

| State | Meaning | Takes a run |
|---|---|---|
| `provisioning` | Temporary, unreadable, never seen, and younger than its provisioning timeout | No, but counts as capacity on its way |
| `ready` | Reachable, a live run or a run slot taken, at least one free run slot | Yes |
| `idle` | Reachable, nothing live of any kind, no run slot reserved or held | Yes |
| `full` | Reachable, every run slot taken | No |
| `unreachable` | No complete reading | No |

A reading is complete only when the box answered, its daemon was reachable,
its container poll was complete (`probe.parse_top_once`), and its run slots
were listed (`probe.with_slots`, cassini-2i57.25). An incomplete
reading never shows free capacity and never shows a machine idle. A server that
carries `cassini.seen-at` is past provisioning, so an unreadable one is
`unreachable` whatever its age. The live phases are `building`,
`provisioning`, and `testing` (`domain.LIVE_PHASES`).

### Placement

A full run needs one free run slot and the profile's `mem_gb` of available
memory: 80 GB in `cassini/profiles/salesagent.toml`, from the measured peak of
77 GB on worker-a-vm (`domain.fits`). A reading without a memory figure fits;
the `MemAvailable` check in `lifecycle.start_run` stays the last word on the
chosen host. worker-vm has 74 GB, so placement never chooses it for a full
run.

`service.place` chooses in the following order:

1. The machine already running this worktree's live full run. `cassini run`
   attaches there rather than launch a second run.
2. The machine this worktree's last full run went to, as this machine's
   launch record names it, while it is still in the fleet and the run fits
   it: a free run slot, enough memory, and no other waiting run's claim
   (`domain.place`, cassini-2i57.11). This is the owner's rerun affinity
   (2026-11-23): a warm machine keeps one worktree's reruns, ahead of the
   pool order, rather than a run beside another one elsewhere.
3. A permanent machine, most free slots first (`domain.place`).
4. A temporary server, in pool order, then fewest free slots first within a
   pool, so the others empty out and are deleted. A server of an unlisted pool
   comes last.
5. No machine. `cassini run` asks for a server and waits.

Ties break by name, so one snapshot always yields the same choice. Setting
`REMOTE_TEST_HOST` pins a host and skips placement (`main._place_on_fleet`).
`cassini run`'s placement is one use case, `fleet/placement.py`
(cassini-2i57.11): it lists, refuses, reserves, stamps, grows and waits,
yields what it does as typed events, and returns `Placed`, `Refused`,
`TimedOut` or `NotPlaced`; `main.py` says the events and maps the outcome
to an exit.
Without a fleet configuration, `cassini run` keeps single-host behavior.

`cassini run` refuses to launch elsewhere while the machine its worktree's last
full run went to is unreadable, because a run may still be live there
(`service.launch_host_unreadable`). The launch record, keyed by run id, also
routes `cassini status`, `follow`, `logs`, `kill`, and `fetch` to the machine
a run went to, through one resolver, `main.resolve_run_host`, the one answer
to which machine a run is on (cassini-9rx5.12, cassini-9rx5.35).

#### Claims

No run queues behind another (cassini-9rx5.34). A server that `cassini run`
creates carries `cassini.claimed-by`, written once in the create request
(`reconcile._request`). Its value is the waiting run's worktree id, or a random
value when the id is not a valid label value (`domain.new_claim`). A waiting run
of another worktree neither counts that server as capacity on its way nor
places on it, so it creates its own; a rerun of the same worktree takes it
(`domain.taken_by_another`).

The label records identity only. `domain.claim_on` derives how long the claim
holds: from the server's creation until its provisioning timeout and ten more
minutes have passed (`CLAIM_GRACE_S`), and no longer once a reading shows the
claiming worktree's full run there, live or finished. A claimed server whose
run never arrives is then any run's, and the idle rule deletes it like any
other. A server that `cassini fleet up` creates carries no claim. Claims never
enter a deletion decision.

#### Reservations

A placement reads a free slot from the runs it sees live, and a run it placed
is not live until its sync and launch are done. So before it syncs, `cassini
run` reserves the chosen slot on the machine itself (cassini-9rx5.43). It pipes
`cassini/slots.py` to `python3 -` on the box (`boxslots.reserve`), and the
script writes `/srv/sa-runs/.slots/sa-reservation-<i>`, which holds the run id
and the box's time. One admission, under the box's admission lock, decides
every slot (cassini-2i57.3): a slot is free only when no supervisor holds its
`flock` and no other run's live reservation names it, and a reservation is
refused once the placed machine's own `max_runs` is taken, never the box's
`.cap`.

The run's sync and launch reach the machine placement chose. Placement pins
`REMOTE_TEST_HOST` to it, and every transport runs there over ssh unless this
process runs on it (`runtime.on_host`). A run started on the workload host and
placed on another machine syncs into that machine's run root and starts its
supervisor on that machine's daemon (cassini-2i57.43).

The run's supervisor takes its slot through the same admission. It adopts its
own reservation instead of acquiring a slot anew, and it admits against the
placed machine's `max_runs`, which `cassini run` hands it in the container's
environment (`CASSINI_MACHINE_MAX_RUNS`, cassini-2i57.22). So a placed run
whose reservation lapsed, or whose reservation call failed, still never starts
beside another run on a machine with `max_runs = 1`; it waits for the slot.
The limit travels in the environment, not as a flag, because the supervisor
image is built from `main`: a supervisor that predates the variable ignores it
and still starts.

When the box refuses, because every slot is reserved or taken, the run says so
and the look counts that machine full. It places again from the same snapshot,
on another machine or on a server of its own, so no run queues on a box behind
a run placed first. A reservation the run does not use, because it attached or
its launch failed, is handed back to the machine that took it. The hand-back
names that machine, and the transport runs it there over ssh unless this
process runs on it (`runtime.on_host`), including when `cassini run` runs on
the workload host and placement chose another machine (cassini-2i57.35). An abandoned reservation that is no longer renewed holds
its slot for 15 minutes at most (`slots.RESERVATION_TTL_S`), by the box's
clock. A live preparing client renews only its own still-live reservation
at five-minute intervals, for at most thirty minutes of preparation. If the
client dies or stops renewing, the unchanged fifteen-minute TTL frees the
slot; even a stuck living preparation cannot keep renewing forever. The
taker, every supervisor's acquire, and `cassini reap` treat an older one as
gone. Unknown reservation admission is never permission to launch: an
automatic placement passes that machine over and a pinned run refuses.
A supervisor that reaches a busy fleet machine after losing its reservation
refuses without queueing and records its own provisioning failure. A run pinned with
`REMOTE_TEST_HOST` to a machine the configuration names (a `[[machine]]`'s
`ssh_alias`, or a pool server's `fleet-<name>`) reserves its slot there the
same way, against that machine's `max_runs` or its pool's `runs_per_server`,
and carries that limit to its supervisor. When the box refuses, the run is
not placed elsewhere and never queued: it exits 2 with nothing synced or
launched, and says to unset `REMOTE_TEST_HOST` so the fleet places it
(owner, 2026-11-25, cassini-2i57.59). A run pinned to any other host, or
with no fleet configured, reserves nothing and carries no limit, so its
supervisor admits up to the box's `.cap`, finding a slot another run
reserved taken.

Every look reads each machine's run slots as well as its runs
(cassini-2i57.25). The probe pipes the same script to `python3 -` with its
read-only `list` verb (`boxslots.listing`), so any box answers, whatever
cassini it has installed. The listing names every live reservation and every
slot a supervisor's `flock` holds. A reservation counts as a full run on the
machine until its run is live, so `cassini fleet status` and `cassini fleet
up` count a reserved slot as taken, and a machine with a slot reserved or
held is never idle. The reading a deletion takes again before it acts
(`gate.read_again`) lists the slots again, so the idle rule and `cassini
fleet kill` keep a server whose box holds a reservation for a run still
syncing. A listing that fails makes the reading incomplete, never one with
nothing taken. A slot whose file is missing is reported as unusable and
counted neither free nor taken. A slot file the reader cannot open, a
reservation it cannot read, or a run root it cannot search makes the reading
incomplete: another identity's supervisor may hold that slot, so the machine
is never idle on such a reading ([Fleet state](fleet-state.md),
"Run slot").

A supervisor records the run id and kind of the slot it holds, in
`.slots/sa-holder-<i>`, which it keeps `flock`ed while it holds the slot, so a
record left by a killed supervisor is never trusted. A held slot then names
its run, and a full run's admission against its machine's limit counts full
runs only: a slice on worker-a-vm no longer sends a placed full run to a new
server. The box's `.cap` still bounds every supervisor. A launch builds the
supervisor image from the client's checkout of `main` (`srccache.py`), which
carries the record since `feature/fleet` merged (`e79f4e2`). A failed checkout
refresh now warns and refuses a rebuild; an existing image can be reused
offline only when its fingerprint matches the cached source and the daemon
confirms its digest (cassini-2i57.68). Older installed clients can still build
a supervisor that writes no record, and already-old supervisors remain:
their held slot reads its run and kind as
unknown, an unknown holder counts against the limit as a full run does, and
a slice it holds sends a placed full run elsewhere.

### Scale-up

`cassini run` grows the fleet inline, so a burst does not wait for the next
cron tick (`fleet/placement.py`, cassini-9rx5.22). A look that finds no
machine with room calls `reconcile.grow_for_run`, which asks `reconcile.up` for
one server on the look's own snapshot, claimed for this wait:

- Pools are tried in order, and a refused create moves to the next pool.
- A server still provisioning in any pool counts toward the request, unless
  another waiting run's claim holds it (`policy.scale_up`).
- While a server this wait created is still on its way, the wait creates no
  other (`policy.on_its_way`). It is on its way until its provisioning timeout
  has passed since its creation, while it is not listed yet or gives no
  complete reading, whatever state that reading gives it (cassini-9rx5.46).
  Once anything reads it completely it carries `cassini.seen-at`, and an
  incomplete reading then makes it `unreachable` rather than `provisioning`.
  That state stays the deletion rules' input. One such reading while the
  server finishes its boot does not buy a second server. A complete reading
  is left to placement and to the too-small check below. A server its
  provider lists as reclaimed is not on its way.
- A server this wait created that arrives too small for the run passes its
  pool over, and the wait tries the next pool once. It judges the server by its
  total memory, or by its available memory when nothing runs on it
  (`service.undersized`).
- With every pool at `max_servers` or passed over, the wait is for a run slot.

The wait looks again every minute at the latest (`POLL_INTERVAL_S`) for
`--fleet-wait` seconds, 1,800 by default. Between the looks it probes the
servers it created in parallel every 5 s, then 10 s and 15 s as the wait
goes on (`placement.CREATED_PROBE_PAUSE_S`): the probe's first answer
brings the next look at once, a later answer leaves it on the look's own
cadence, and no probe's `top --once` reading runs past the time the
waiting line promises the next look by — the slot listing a complete
reading then takes keeps its own, minute-long bound. `--fleet-wait 0`
looks once and creates nothing. A detached fleet invocation returns its request
id before this preparation; the worker inherits its existing kernel lock.
When the wait runs out, status reports a terminal preparation failure, exit 2,
with nothing synced or launched. Synchronous `--nodetach` and expectation-flag
invocations return that refusal directly. Cancel a pending request with
`cassini kill ID` before deleting the server it was preparing.

`cassini fleet up` uses the same path without a claim. Without `--count` it
creates one server only when no machine has a free run slot; with `--count N`
it creates up to N, less the servers already provisioning.

Each created server boots with the cloud-init that `cloudinit.user_data`
renders from `cassini/fleet/cloud-init.yaml`: its hostname, the Tailscale key,
the slot cap
(`runs_per_server`), the keys in `<identity_file>.pub`, and the idle guard's
settings. A pool whose cloud-init cannot be rendered gets no server, because a
server without the key never joins the tailnet.

### Run variables

A full run starts with run variables chosen key by key, highest row first.
`runenv.choose()` decides it, and `cassini run` prints one `env :` line for
each row that gave the run something, in the table's order. The following
table lists the rows:

| Row | Source | Applies when | The banner says |
|---|---|---|---|
| 1 | A variable the caller exports, of the names the run forwards; for a name the shell leaves unset or empty, the profile's secrets file `~/.config/cassini/<profile>.env` (cassini-ud13) | Always | `K=V, exported by the caller` for cassini's own names (`FORWARD_ENV`); the name alone for one the profile's `forward_env` adds (cassini-2i57.35); `K, from <file>, the P profile's secrets file; shown without its value` for one the file gave |
| 2 | The chosen machine's `env` table in the fleet configuration: a permanent machine's own, or the pool's for a temporary server (`Placement.env`) | The run was placed on a machine or pool with one | `K=V, from pool P's env in the fleet configuration` |
| 3 | The profile's measured entry for the machine's type (cassini-9rx5.32) | The run was placed on a listed type | `K=V, from the P profile's T entry (measured: ...)`, or that the entry keeps the defaults |
| 4 | cassini's box defaults (`runenv.box_defaults`) | The machine has no `env` table and its MemTotal is at least 86 GB, the floor of salesagent's high memory tier (`runenv.BOX_DEFAULTS_FLOOR_GB`) | `K=V, cassini's box defaults (M has N GB, at or above the 86 GB they are sized for)` |

A row's line names each of its values that a higher row overrides, and the
row that does (`; E2E_WORKERS overridden by the caller's export`). Row 1
prints a value only for cassini's own tuning names. A name that a profile's
`forward_env` adds may hold a secret, so the banner names it and says its
value is not shown. The run still starts with that value. If docker refuses
to create the run's supervisor, the error names every variable the launch
forwards without its value (`daemon.SupervisorRefused`, cassini-2i57.44).
When the machine has no `env` table and row 4 does not apply, the banner says
why (`no box defaults (M has N GB, under the 86 GB they are sized for)`), and
salesagent's `run_all_tests.sh` sizes what is left from the machine's own
`docker info`.

A run that does not exercise BDD gets neither `E2E_WORKERS` nor `BDD_XDIST_N`
from rows 2 to 4, and its banner does not show them.

The profile's per-type entries live under
`[tool.cassini.machine_types."<type>"]` in `cassini/profiles/salesagent.toml`.
The key is the provider's server type of a temporary server, such as
`m8a.12xlarge` or `ccx63`, or a permanent machine's name
(`Placement.machine_type`). Each entry has a `measured` string that cites its
measurement, and an optional `env` table. An entry without `env` records that
the defaults are the measured values there. The run banner prints the entry
and its `measured` string. A pinned `REMOTE_TEST_HOST` is not placed, so no
entry applies to it. Only measured values go in an entry.

### Labels and clocks

The fleet writes the following labels:

| Label | On | Written by | Meaning |
|---|---|---|---|
| `cassini.fleet` | Every fleet resource | Its creator | `ephemeral`, `builder`, `image`, or `snapshot` |
| `cassini.pool` | Every fleet resource | Its creator | The pool it belongs to |
| `cassini.busy-at` | Server | The create, reconcile, and placement | The idle clock, in Unix seconds |
| `cassini.seen-at` | Server | Reconcile and placement | The unreachable clock, in Unix seconds |
| `cassini.claimed-by` | Server | The create, once | The waiting run it was created for |
| `cassini.created-at`, `cassini.deadline` | Builder | The bake | When the bake started, and when no live bake can still own it |
| `cassini.salesagent-commit`, `cassini.salesagent-inputs` | Image | The bake | What the image's pre-build holds |
| `cassini.server`, `cassini.server-id` | Snapshot | Reconcile | Whose disk it is |

The two clocks fail safe:

- `cassini.busy-at` is the last reading that saw a live run on the server, or
  its creation. Reconcile stamps it on each complete reading with a live run,
  and `cassini run` stamps it on the server it chooses
  (`reconcile.stamp_placement`). A missed update can only make it older, and an
  old clock alone never deletes a server.
- `cassini.seen-at` is the last complete reading. It is absent until the
  first one, so its absence means "never seen". Reconcile stamps it on every
  complete reading, a deletion's included when the deletion does not go ahead,
  and placement stamps it on every server its look read completely.
- Every write keeps the later of the listed value and the written one, so a
  writer acting on an older reading never moves a clock back
  (`policy.later_stamp`, cassini-9rx5.37).
- A clock more than ten minutes ahead of the reader's own is unreadable
  (`policy.readable_stamp`, `STAMP_SKEW_S`, cassini-9rx5.40). It names a time
  that has not come, from a fast clock or a hand-written value. Read as a time,
  it is the latest clock forever, because every write keeps the later value,
  so it keeps its server. The controller restarts such a clock at its own time,
  as it does a label it cannot parse, and never deletes on it. The next write
  replaces it, and the server's idle guard treats it as absent. Within ten
  minutes, a clock ahead is honored.

A provider replaces a server's whole label map, so every write goes through
`reconcile._write_stamps`. It lists the server's pool again and starts from the
labels listed then. A server no longer listed as the pool's is left alone. One
placement look lists each pool once for all its writes, and reuses a listing for
at most five seconds (`LISTING_REUSE_S`). Stamping holds `cassini run` up for
five seconds at most (`placement.FLEET_STAMP_DEADLINE_S`); past that, the run
prints one warning and goes ahead. One look of a run stamps at a time: the
run's placement session holds its last stamping thread, so a later look of
the same run stamps nothing while it is out, and the next run starts afresh
(cassini-2i57.11).

### Deletion

#### Rules

`policy.decide` judges each machine at the snapshot's time:

- A permanent machine is never deleted. Neither is a server without
  `cassini.fleet=ephemeral`.
- A complete reading with a live run of any kind, full run or slice, restarts
  the idle clock.
- A complete reading with nothing live deletes the server once its idle
  timeout has passed since `cassini.busy-at`, never counted from before its
  creation. The deletion copies its results first. The timeout is the one the
  run that ended last on the server carried ("A project's idle timeout"),
  else the pool's `idle_timeout_minutes`.
- A server whose provider bills every started hour in full, counted from its
  creation, is kept past its idle timeout to the last 8 minutes of the hour it
  is in, and deleted inside them unless a run starts first
  (`policy.idle_goes_at`, `Rule.PAID_HOUR`, cassini-2i57.62). Hetzner bills
  so (`domain.BILLED_BY_THE_HOUR`); EC2 bills a Linux instance by the second,
  so an AWS server goes at its timeout. A look that comes after an hour turned
  keeps the server for the next hour, which is paid already.
- An incomplete reading never counts as idle:
  - Never seen, the server is deleted the provisioning timeout after its
    creation, while it is younger than its unreachable timeout. A server that
    never gave a complete reading most likely never booted, so a copy could
    only fail: it goes without one when no launch record names it and the
    gate reads its box empty, and is copied, or snapshotted, first otherwise
    ("An incomplete reading", cassini-2i57.9).
  - Never seen and older than both timeouts, it goes by the unreachable rule
    timed from its creation, because a placement may have read it and lost its
    stamp (cassini-9rx5.28).
  - Seen before, it is deleted the unreachable timeout after its
    `cassini.seen-at`, with a copy first.
- An unreadable clock restarts, and no rule deletes on it.

The defaults are a 30-minute idle timeout (the owner, 2026-11-25), a 1-hour
unreachable timeout, and a 15-minute provisioning timeout (`domain.Pool`).

A pool's `min_idle_servers` keeps that many idle servers past their own idle
timeout while the pool has been busy within its idle timeout, most recently
busy first (`policy.keep_warm`). Once the whole pool has been idle for its idle
timeout, none is kept, and a Hetzner one then goes in the last minutes of its
paid hour, as the next section says. Reconcile stamps `cassini.seen-at` on each
warm server, so its idle guard respects it.

#### The paid hour and its margin

The billing facts are the owner's of 2026-11-25. AWS EC2 bills Ubuntu spot and
on-demand instances per second with a 60-second minimum (the AWS per-second
billing announcement, 2017; the EC2 pricing page), so every idle minute there
costs: a c8a.24xlarge spot server is about $2.37 an hour. Hetzner Cloud bills
every started hour, rounded up and capped at the monthly price
(docs.hetzner.com, Cloud billing FAQ), so the rest of an idle server's hour is
already paid, and a run may as well use it.

The deletion must land before the hour turns, or a whole new hour is billed.
The margin is four of the controller's 2-minute ticks, 8 minutes
(`policy.PAID_HOUR_MARGIN_S`, `RECONCILE_TICK_S`):

- The first tick inside the margin starts within one tick of its opening.
- Its look reads every machine (`top --once`, 14 seconds measured under load,
  120 seconds at the probe's bound), and the gate fences, copies what no
  client pulled, reads again, and deletes: one more tick.
- Two ticks are spare: one cron's lock skipped because the previous look
  still ran (`flock -n`, exit 75), and one whose reading of the server was
  incomplete and so judged nothing idle.

A larger margin saves nothing, since the hour is paid either way; it costs
only the minutes in which a run would have found the server warm. When the
gate's fresh reading after its copy falls in the next hour, the fresh verdict
keeps the server for that hour, which is then paid.

#### A project's idle timeout

A project sets its own idle timeout in its profile, `idle_timeout_minutes` in
`[tool.cassini]` (`profile.py`, cassini-2i57.62), a whole number of minutes
from 1 to 60; salesagent's shipped profile sets 30. The controller has no profiles, so the value travels with
the run, and the controller reads it in its own look:

1. `cassini run` stamps it on the run's supervisor container, the label
   `cassini.idle-timeout-minutes` (`lifecycle.supervisor_spec`), as it stamps
   the profile's service rosters.
2. `cassini top --once` prints, for each run on the machine, its
   `idle_timeout_minutes` and its supervisor's `finished_at`.
3. The idle rule takes the timeout of the run that ended last there
   (`domain.last_idle_timeout`). A run that set none, a reading with no ended
   run, and a run whose end Docker did not give leave the pool's timeout.

The carrier is the run's own supervisor, read by the probe, so every decision
stays a function of one look: no new label on the server, and no new row in
[Fleet state](fleet-state.md)'s "Departures". A server label
would have been a third mutable label that times a deletion, which Invariant 1
allows only for the two clocks. The supervisor's labels are immutable and true
for its whole life, which `labels.py`'s rule asks of a label.

The design has three stated limits:

- The reaper removes a supervisor's corpse an hour after it finished
  (`reaper.CORPSE_TTL`, the server's `cassini reap` every 15 minutes). After
  that the machine reads no ended run, and the pool's timeout applies. So the
  profile refuses a timeout longer than `CORPSE_TTL`, naming why; a label
  stamped past it, or of more digits than the cap, reads as none, and so does
  a reading's value past `policy.CARRIED_IDLE_TIMEOUT_MAX_S`, so no value can
  time a server past what a datetime holds and stop a look
  (`labels.IDLE_TIMEOUT_MAX_MINUTES`, `domain._whole_minutes_s`).
  cassini-2i57.66 owns carrying the value past the reap.
- A slice (`cassini test`) carries no value, so a machine whose last run was a
  slice takes its pool's timeout.
- The idle guard on each server times itself by the pool's timeout alone
  ("Idle guard").

#### Archive, then snapshot

Before a deletion, `archive.RsyncArchiver` copies the results of every run
directory under the server's `/srv/sa-runs` and `/srv/sa-tests`, as root on
the server, into `<archive_root>/<name>-<id>/` on the machine running the
command. A copy that does not complete blocks the deletion and records why in
that directory, so `cassini fleet status` can say so. A pool needs
`archive_root`, or no such deletion could go ahead (`config._pool`).

The copy takes these names from each run directory, and nothing else
(`archive.results_filter`, cassini-9rx5.44):

- `test-results/`, `coverage.json`, and `htmlcov/`
- `manifest.json` and every `manifest-displaced-*.json`
- `.cassini-supervisor-*.log`, and the `.cassini-supervisor.log` link to the
  latest one
- `.cassini-image-events-*.log`
- `.cassini-slice-*.xml`, a slice's junit report

It leaves out the run roots' own entries, such as uv's cache
(`.uv-cache`), and each run's synced source, tests, virtualenvs, and tool
caches. One copy before this rule moved 2.8 GB for 247 MB of results.

A run whose client already pulled its results leaves those files out
(cassini-9rx5.45):

1. When `cassini run`, `cassini test`, `status`, or `fetch` pulls a finished
   run's results and the pull lands completely, the client writes
   `<run root>/.cassini-pulled-<run_id>.json` on the server
   (`results.mark_pulled`). The marker names the run id, its run directory,
   its result directories (the manifest's `results_dirs`), and a slice's
   report. It sits beside the run directory, not in it, because the next
   launch's `--clean` sweep would remove it there.
2. Landed completely means, in that one pull: the local manifest copy is
   proven to be the run's; for a full run, the `test-results/` transfer
   exited 0 and every result directory the manifest names is local; for a
   slice, its run-id-named report arrived. A failed or partial transfer, a
   run's results are gone from the server, and a pull by a process on the
   machine that holds the run write no marker (cassini-2i57.48). A marker
   that cannot be written is a warning,
   never a failed run.
3. Before the results copy, the archive copies each root's markers into the
   entry (so the entry records what it left out), with each run directory's
   `manifest.json` and `manifest-displaced-*.json`. It then leaves out, per
   proven marker, `test-results/<dir>/` for each named directory and the
   run's own slice report (`archive.pulled_skips`). These are rsync exclude
   rules ahead of the include list, so nothing else in the shared run
   directory is affected.
4. A marker is proven by identity, not by form (`results.read_pull_marker`,
   cassini-2i57.12). Its form must hold: a name and run id that agree, a
   slice report named by its run id, and names that are one plain path
   segment each. And the record the run itself wrote in that run directory,
   its manifest or the copy kept aside when a later run displaced it, with
   the marker's run id, must name every result directory the marker names.
   A marker that names a sibling run's stamp, a run with no record of its
   own there, a record with an empty run id, and a record written before
   manifests named their result directories prove nothing.
5. Everything else stays: other runs' result directories in the same run
   directory, every manifest (the client keeps one local slot that the next
   pull overwrites), the supervisor and image-events logs (never pulled), and
   `coverage.json` and `htmlcov/` (one per worktree, not per run). A run with
   no marker is copied whole, and so is a run whose marker is not proven.
   A marker records that a checkout once held the run's results, not that it
   still does: a worktree deleted after its pull takes its copy with it.

Two runs of one worktree that start in the same minute can share a stamp
directory name. If the earlier run was pulled and the later one was not, the
later run's files in that directory are left out with it. Nothing removes
markers from a permanent machine's run roots.

Each copy also writes `.archive-pool.json` into its entry first, naming the
server's pool and the time of the copy, which names the copy, and a format.
A copy that completes writes `.archive-complete.json` last, once every part
of it landed, naming that copy, the run roots it copied, and what it left
out of each; a copy that fails names itself in `.archive-failed.json`
(cassini-2i57.26). Each record is written whole, by one atomic replace.
`cassini fleet reconcile --apply` removes an entry when its pool's
`snapshot_retention_days` have passed since its last copy
(`reconcile.archive_retention`), and only when that copy completed or
failed: a copy whose process stopped midway leaves the start record and part
of the results, so the entry is kept and reported as `incomplete`, whatever
its age, until a later copy of the server copies again in full and
completes it. When its server is no longer listed, nothing can complete
it: reconcile reports it as an incomplete copy whose server is not listed
and exits 1, and an operator decides. One copy at a time writes an entry: a
copy holds a lock on the entry's `.archive-lock` throughout, and a second
copy of the same server, a `cassini fleet kill` beside the cron reconcile,
refuses at once with the reason and keeps the server. A copy records its
completion only while the start record still names it, and an exception
during a copy records its failure before it is raised, so only a copy whose
process stopped is left incomplete. An entry whose `.archive-pool.json` has
no format was written before completion records and keeps the rule above. Entries written before the
marker existed, and entries whose marker names a pool that is no longer
configured, are kept for the longest retention among the pools that share the
`archive_root`, timed from the directory's last change. A dry run lists what
it would remove. The removal re-reads the entry first, and keeps an entry that
was copied to again after it was listed. Reconcile removes only directories it
can recognise as entries: those with a marker, or those holding nothing but
the run roots and the failure record. Anything else in the root stays.

A server past its unreachable timeout is the one exception
(`policy.snapshot_cover`, `reconcile._act`, cassini-9rx5.16, cassini-9rx5.20):

1. When its copy fails, reconcile takes a provider snapshot of its disk, which
   needs no network path to the server.
2. While the snapshot is being written, the server stays. A snapshot still
   being written 3 hours after it was taken is stuck. Every reconcile
   reports it and exits 1; `cassini fleet status` reports it and exits 0.
   Nothing is deleted on that deadline, and the server still stays, because a large
   first EBS snapshot can take over an hour and a deletion while it is
   written loses the results it stands in for (`policy.snapshot_stuck_at`,
   cassini-2i57.27).
3. Once the snapshot is ready, reconcile deletes the server without a copy.
4. A failed snapshot is retried once with a fresh one.
5. When the retry fails too and the copy still fails, reconcile deletes the
   server, records that its results were not preserved, and exits 1.

Only a snapshot taken at or after the server's last complete reading counts.
The provider's listing is the only record of a snapshot, so its count of failed
snapshots decides the retry. Reconcile deletes each snapshot, failed ones
included, the pool's `snapshot_retention_days` after it was taken, 14 by
default (`policy.snapshot_verdict`).

#### Re-read before delete

A copy takes minutes, and `cassini run` can place a run on the server
meanwhile. So every deletion passes the delete gate (`fleet/gate.py`,
cassini-9rx5.28, cassini-2i57.9), which reads the server again first: its
pool's listing, for labels a placement wrote since, and one probe of that
machine, for a run placed since, at a fresh clock. The server goes only when
that reading deletes it by the same rule; otherwise it is kept, stamped with
the second reading's own time. The gate alone calls a provider's delete, and
it is the only module that can build the `Condemned` a delete takes. A kill
reads the server again through the gate the same way, `--force --no-archive`
included, and its reading honours a placement's `cassini.busy-at` stamp: a run
placed since the first reading keeps the server until the reservation's 15
minutes have passed, so a kill during a placement, before its run is live,
deletes nothing ("Delete one server"). The
sweep only lists stale builders, and reconcile deletes each through the
gate, which lists the builders again; the bake's own builder and the stale
ones it finds go through it too. Reconcile also writes every label before
any deletion copies, so no write lands minutes after its reading.

On EC2 a terminate that answers `InvalidInstanceID.NotFound` is not done:
the adapter asks `DescribeInstances`, and only an instance listed
`shutting-down` or `terminated`, or not found again when it was created over
an hour ago, counts as gone.

#### The fence

Before it copies a server it read completely, the gate fences its machine
(`fleet/fence.py`, cassini-2i57.9): it pipes `cassini/slots.py` to the box with
the `fence` verb, which creates `.slots/draining` exclusively under the box's
admission lock. The file holds the operation's id, its creation time, and its
expiry, the pool's unreachable timeout later, by the box's clock. While it is
live the box admits no reservation and no acquire, so `cassini run` places its
run elsewhere. An expired fence is ignored, and the next fence replaces it.

After the copy the gate reads the server again, and then, with the `last`
verb, reads the box's held slots and live reservations under the same lock,
after checking that the fence still holds its own id. A held slot or a live
reservation keeps the server (`--force` aside), and so does a fence that is no
longer its own. So does the gate's own fence once it has expired by the box's
clock (`--force` aside): admission reopened during the copy, and a run may
have come and gone in that gap, its results in no copy. Every keep removes the
gate's own fence with the `unfence` verb, which removes only a fence of the
operation that asks; so does a take whose answer was lost, since the box may
have made the fence anyway. A fence the gate could not remove is reported:
`fence_left` in `reconcile --json` and a line in its text, and a warning from
`kill`, but only when the box may hold it: the take held, or its answer was
lost after it reached the box. When the take most likely never reached the
box (ssh could not connect or log in) and the removal failed too, the gate
says instead that the fence's state could not be confirmed
(`fence_unconfirmed`). A gate that finds another operation's live fence keeps
the server and writes nothing. A machine read incomplete cannot be fenced, so
the gate decides from the provider's side alone.

The box's reading under the lock reads reservations before held slots: a
supervisor adopts its reservation by locking the slot and then removing the
file, so one of the two reads sees it whenever the adoption falls.

Mixed versions: a launch builds the supervisor from the client's checkout of
`main` (`srccache.py`) and rebuilds it when its fingerprint differs, so its
acquire takes the admission lock and reads the fence. A failed checkout
refresh now warns and refuses to replace a different, missing or unstamped
image. Exact fingerprint matches still require daemon digest confirmation
before offline reuse (cassini-2i57.68). Older installed clients can still
build from an unrefreshed cache whose supervisor takes no admission lock
and reads no fence; already-old supervisors also retain that behavior. Under
such a supervisor, a run pinned to a host outside the fleet, a run whose
reservation went unanswered, and one whose reservation lapsed can still
acquire a slot on a fenced box. The gate's last reading keeps a server such
a run acquired on; a run that acquires between that reading and the delete
call is not stopped.

#### An incomplete reading

A reading that is not complete says where it failed (cassini-2i57.9), and
`cassini fleet status --json` shows it as `failed_at`:

- `controller`: the probe could not run here. Its child did not start, exited
  non-zero, or printed no reading; the probe itself raised; or the slot
  script's transport could not start.
- `transport`: ssh could not reach the machine. The poll says it could not
  reach the box, the slot script's ssh exited 255, or the probe got no reading
  in time.
- `machine`: the machine answered, but incomplete. Its daemon was unreachable,
  its poll was partial, or its box did not answer as the slot script does.

A reading that failed in the controller says nothing about the server, so the
two rules that delete on an incomplete reading, the provisioning rule and the
unreachable rule, keep the server instead (rule `controller-failed`). A look in
which every machine reads incomplete makes the controller itself suspect,
whatever each reading blames: neither rule deletes then either (rule
`controller-suspect`), reconcile reports `controller_suspect`, and it exits 2:
it refused to delete on an incomplete reading.
One machine that cannot be read while the others read still follows the
unreachable rule.

The provisioning rule deletes a server no look ever read completely without a
copy only in the page's case 2: no launch record on this machine names it, and
the gate reads its box and finds its `.slots` holding nothing and its run root
empty. A launch record, a slot reserved or held, a run directory, or a box the
gate cannot read has it copied first, or snapshotted when the copy fails, as
the unreachable rule does. A record can block the shortcut and never enable
it.

#### Delete one server

`cassini fleet kill <name>` copies the server's results to its archive, and
deletes it through the delete gate (`reconcile.kill`, `gate.killing`), which
reads it again at its own fresh clock, with `--force --no-archive` too. It
refuses a permanent machine and a server without the fleet label, always.
Without `--force` it also refuses a server with a live run, a run slot
reserved or held, no complete reading, or a `cassini.busy-at` younger than
the 15 minutes a placed run may take to go live (the reservation's TTL), so
a kill during a placement, before its run is live, deletes nothing. A
server's creation stamps busy-at too. `--force` overrides those keeps, never
the reading. A copy that does not complete keeps the server even with
`--force`; only `--force --no-archive` deletes without a copy. In a look where
every machine read incomplete, `--force` still deletes, the operator's explicit
call, and then warns that it deleted although every machine read incomplete,
so the controller itself may be at fault. A forced kill past the gate's own
expired fence warns that a run admitted in the gap may have results missing
from the copy.

### Server-side guards

#### Idle guard

Each server carries a backup for a stopped controller:
`cassini-fleet-idle-guard.timer` runs `idle-guard.py` as root every five
minutes, starting five minutes after boot (`cloud-init.yaml`, cassini-9rx5.23,
cassini-9rx5.29). Its limit is the pool's idle timeout plus 30 minutes:

1. A running cassini run or slice on either Docker daemon restarts the guard's
   clock, a stamp under `/run` that each boot starts afresh. It counts only
   containers with cassini's owner label and a run-scoped role
   (`labels.OWNER`, `labels.RUN_SCOPED`), so a leftover sidecar keeps nothing.
   A daemon that answers with an error decides nothing.
2. Past the limit, the guard reads the server's labels: on Hetzner through the
   API with the fleet token, on AWS from the instance metadata tags (IMDSv2).
   It keeps the server when it is not labelled `cassini.fleet=ephemeral`,
   when another operation's `draining` intent is on it, when
   `cassini.seen-at` or `cassini.busy-at` is inside the limit, or, with
   `min_idle_servers` above 0, when a server of its pool has a
   `cassini.busy-at` inside the idle timeout. On AWS it reads only its own
   tags, so the last rule sees this server alone. A stamp that is not a number,
   or more than `policy.STAMP_SKEW_S` ahead of the server's clock, counts as
   absent: the guard's bound is the controller's own, rendered into its
   cloud-init in place of `__STAMP_SKEW_S__` (`cloudinit.user_data`), so the
   two read the same skew.
3. It fences the box as the delete gate does, with cassini's own
   `cassini/slots.py` from the copy every run keeps in the runner's
   `~/cassini`: the `fence` verb under the operation id `guard`, for the
   pool's unreachable timeout, then `last` (cassini-2i57.60). Another
   operation's live fence keeps the server. So does a slot held or
   reserved, or a run gone live. Every keep from here on removes its own
   fence.
4. A run directory in `/srv/sa-runs` or `/srv/sa-tests` whose current run no
   client pulled keeps the server until a day after the newest run there
   ended: the current run is the one `run-started.json`, or else
   `manifest.json`, names, and the client's pull marker must name that run
   and that directory.
5. It writes `cassini.intent=draining.guard` on Hetzner, over the labels as
   it reads them then. On AWS it writes no tag, and says that its fence is
   its only record.
6. It reads its labels again, and the box again, the last thing before the
   call.
7. Then, on Hetzner, it deletes the server with the token; on AWS, it powers
   off, which the launch template makes a termination.

A box no run has reached has no `slots.py` to fence with: the guard reads its
`.slots` at both readings instead, and goes on only while it holds nothing
but the cap file, or nothing there changed for a day. A fence take whose
answer is lost keeps the server, and the guard removes the fence by its id
all the same. If it cannot read the labels, it decides nothing
and asks again on its next run. Each run logs its decision to
`journalctl -u cassini-fleet-idle-guard`. The script, and the watcher's
below, reach a Hetzner server gzip-compressed and base64-encoded, which
cloud-init decodes (`cloudinit._packed`); the two are most of its 32 KiB of
user data.

#### Reclaim watcher

Each server also runs `cassini-fleet-reclaim-watch.service`, `reclaim-watch.py`
as root from boot (`cloud-init.yaml`, cassini-2i57.30). It watches for the
provider's notice that it is taking the machine back, and ends the runs there
while the machine still answers:

1. It reads the provider from the idle guard's config. On AWS it asks the
   instance metadata, through IMDSv2, for `spot/instance-action` every 5
   seconds, as AWS suggests. EC2 posts it two minutes before it stops or
   terminates a Spot Instance, on a best-effort basis, and answers 404 until
   then. Hetzner posts no notice, so there the watcher says so and stops.
2. On a notice, it fences the box first, as the idle guard does, under the
   operation id `reclaim`, so a run placed there inside the notice is
   refused and goes elsewhere (cassini-2i57.60). Then it lists the live
   supervisors of cassini's own on both Docker
   daemons and writes `.cassini-reclaimed.json` (`cassini/reclaim.py`) into
   `/srv/sa-runs` and `/srv/sa-tests` first: the provider, its action and
   time, when the machine first saw it, the boot's id, and each run it ends.
   Then it kills each supervisor, whether or not the record could be
   written. A run that ended on its own before its kill is dropped from the
   record, and a run started inside the notice is ended at the next poll. A
   record of an earlier boot is discarded, and the client ignores one that
   does not name the machine's current boot.
3. The follower of an ended run (`cassini run --nodetach`, `cassini test`)
   reads its end, finds the record naming the run, pulls what the run left,
   reports `reclaimed`, and exits 75. `cassini status` reads the same record
   while the provider still lists the server running.

The watcher pushes nothing: the server holds no credential for any store of
results (the instance role reads ECR only). A detached run with no follower
is pulled by no one inside the notice. Root, because the metadata block below
refuses sacirunner the metadata address. Each run logs to
`journalctl -u cassini-fleet-reclaim-watch`.

#### Reaper

`/etc/cron.d/cassini-reap` runs `cassini reap` as sacirunner every 15 minutes
against the rootless daemon, as on every cassini box (cassini-9rx5.29).
cassini arrives with the first run, so the job does nothing until then. The
runcmd touches the file after it creates sacirunner, because cron rejects a
line for an unknown user and reads the file again only when it changes
(cassini-9rx5.38).

#### Metadata block

A server cannot keep its credentials from what runs on it, so both are
fleet-only by design: the Hetzner token, and a Tailscale auth key that joins a
machine only as a `tag:cassini-fleet` node. Both travel in the server's
user_data, and the provider's metadata service (169.254.169.254) returns the
user_data to any process on the server that asks. On AWS it also returns the
instance role's credentials. The IMDS hop limit does not stop a test container,
because rootless Docker's network helper opens each container connection again
from the host as sacirunner, the account runs use.

So every server's firewall refuses sacirunner's uid, 1003, the metadata address
(169.254.169.254, and fd00:ec2::254 for AWS's IPv6 endpoint), with a `REJECT`
(`cloud-init.yaml`, `cassini-fleet-metadata-block.service`, cassini-9rx5.38). A
systemd unit applies the rule early in every boot, before the network and
Docker start. A server whose unit is not active never writes its cloud-init
done marker, and the bake checks that marker before it seals an image
(cassini-9rx5.42). Root is not matched, so the idle guard still reads the
server's labels or tags there. The instance role is out of sacirunner's reach
too, so any ECR login that needs the role must run as root and hand sacirunner
the token.

The rule covers the rootless daemon's containers, the ones runs use. It does
not cover a container on the rootful daemon's bridge (`docker0`), which reaches
the metadata address through the host's `FORWARD` chain, not through
sacirunner's `OUTPUT`. On AWS, the IMDSv2 token's hop limit of 1 stops such a
container. Hetzner has no hop limit and no token, so on Hetzner a rootful
bridge container can read the user_data. Nor does the rule keep out sacirunner
itself: sacirunner has passwordless sudo, so it can still read the metadata
service and the root-only token file. The bake removes cloud-init's stored copy
of the user_data and the token file before it takes the snapshot, so an image
carries neither (cassini-9rx5.27).

### Bake

`cassini fleet bake --apply` makes the image a pool's servers boot from, on
either provider (`bake.bake`, cassini-9rx5.6, cassini-9rx5.39):

1. Create a builder labelled `cassini.fleet=builder`, named
   `bake-<pool>-<stamp>`, from Ubuntu 24.04: `ubuntu-24.04` on Hetzner,
   Canonical's SSM parameter on AWS (`bake.base_image_for`).
2. Boot it with the fleet's cloud-init plus the bake's steps
   (`bake.builder_user_data`): check every one-time install, write the
   provider's kernel arguments into the image's boot configuration (on
   Hetzner only, below), pull the pool's `prepull_images` into the rootless
   daemon, pre-build salesagent, seal the disk, and check the seal. Only then
   does cloud-init's `power_state` power it off, conditioned on a marker the
   last step writes.
3. Wait for the provider to list the builder as off, snapshot it with the
   pool's `image` as the description and the fleet's image labels, and wait
   for the snapshot to be ready (`bake._Waiter`).
4. Delete the builder on every exit path: a refused snapshot, a builder that
   never powers off, an image never ready, an exception, Ctrl-C, `SIGTERM`, or
   `SIGHUP`.
5. Keep the pool's newest `--keep` ready images, 3 by default, and delete the
   older ones, every image the provider gave up writing, and every image
   stuck in writing (`bake._prunable`).

The seal logs out of Tailscale, removes its state, runs `cloud-init clean
--logs`, removes `/etc/cassini-fleet` and the done marker, and empties
`/etc/machine-id`. Each server booted from the image makes its own tailnet
identity and machine id, and is given its keys again.

Each wait is limited by `--timeout-minutes`, 75 by default and 300 at most,
four times the default. A provider-reported failure ends the bake on the
first failed reading, including during supervisor startup. A cloud-init step
that hangs with the builder running reaches the timeout. Both paths clean up
the builder without taking a snapshot. The ready wait stops as
soon as its own image fails. Each builder carries `cassini.deadline`: its
creation plus twice `--timeout-minutes` plus ten minutes (`bake.plan`). If a
bake dies, the next bake and reconcile's sweep delete its builder once that
deadline passes (`sweep.sweep`). A builder whose `cassini.deadline` is missing
or cannot be read is judged by the longest budget any bake can have, twice 300
minutes plus ten, so it is deleted 610 minutes after its creation and never
earlier, whatever the judging bake's own timeout (`policy.stale_builder`,
cassini-2i57.27). The same 610 minutes cap a deadline that can be read: no
bake owns its builder longer, so a label further ahead holds it no longer.

A bake deletes its image when the image is not ready by the end of its wait.
A bake that dies, or a delete the provider refuses, leaves the image being
written. Such an image records no timeout, so it is stuck once the longest
budget any bake can have, 610 minutes, has passed since its creation. No
bake can wait on it after that. The next bake prunes it, and reconcile
reports it stuck, exits 1, and with `--apply` deletes it
(`policy.image_verdict`, cassini-2i57.27). Reconcile reads the pool's images
again just before that delete, after every server's copy, and keeps an image
the provider has finished or changed since. A server never boots from it,
because both providers resolve a pool's `image` to ready images only.

Being written is the provider's own state, which each adapter reads into
`CloudImage.writing`: EC2's `pending` and Hetzner's `creating`, nothing
else. An image the provider calls neither ready, being written, nor failed
is kept, however old: an AMI an operator disabled, one EC2 holds
`transient`, a Hetzner snapshot `unavailable`, or a state the adapter does
not know. Reconcile reports it with the state `unknown` and deletes nothing,
and no bake prunes it.

On AWS the builder launches on-demand, whatever the pool's market, from its
own launch template, which stops the instance on shutdown
(`aws.AwsProvider.create_builder`). The adapter lists a stopped builder as
`off` only when EC2 gives the reason `Client.InstanceInitiatedShutdown`, so a
stop for any other reason fails the bake. Each AMI gets a unique name, made of
its description, a timestamp, and the builder's instance id, because EC2
refuses a duplicate name. The image keeps the builder's root volume size, the
pool's `root_volume_gb`, as its minimum, so a server cannot boot it with a
smaller disk.

The bake refuses a pool whose `image` names a fixed image: an AMI id, an SSM
path, a Hetzner image id, or the base image, because the snapshot shadows
it (`bake._refusal`). Neither provider can show that a builder powered itself
off only after its steps finished. A guest that shuts down early looks the
same as a sealed one, so the bake images its disk. That case is accepted and
not tested.

#### Pre-build

The pre-build saves a run's image build, 13–14 minutes cold on every machine
type measured (cassini-9rx5.41). A run builds through salesagent's
`run_all_tests.sh`: its creative-agent script, then `docker compose build` of
the `runner` profile, on the server's rootless daemon. Its images are named per
worktree (`sa-<wid>-*`), so no image tag carries over from the baked image. The
BuildKit cache in that daemon does carry over, because it is keyed by the
Dockerfile steps, the base images, and the content of the copied files, not by
the project or the tag.

So the builder fetches the salesagent commit the bake resolved and builds it the
same way once, as the runner, under the compose project `cassini-fleet-bake`
(`cassini/fleet/bake.sh`, the builder's step, a packaged resource beside
`cloud-init.yaml`). The reaper never matches that project's images. The
checkout uses a `umask` of 022, because a run's tree arrives with 0644 modes and
BuildKit keys `COPY` on file modes. A run whose `pyproject.toml` and `uv.lock`
match reuses every layer before the source is copied: the base images, the apt
steps, the `uv sync`, and the Playwright browser. A run whose lock files moved
still reuses uv's download cache.

What the bake pre-builds is salesagent's profile's to say: its
`[tool.cassini.bake]` table (`cassini/profiles/salesagent.toml`) names the
repository, the branch, the build inputs, and the build steps, which the builder
runs in order with `COMPOSE_PROJECT_NAME` set, as a run's supervisor sets it
(cassini-2i57.17). The creative-agent image comes from salesagent's own script
with `CREATIVE_AGENT_GHCR_IMAGE=ghcr.io/prebid/salesagent/adcp-creative-agent`,
as salesagent's CI runs it. A run with the same `ADCP_PIN` builds no agent. The
profile's repository is public and fetched without a login, and its checkout
is removed before the seal, so the pre-build leaves no credential in the
image.

A bake resolves the commit, the head of the profile's branch, and the digest of
its build inputs itself (`bake.resolve_source`), from a trees-only mirror under
`~/.cache/cassini/fleet-bake/`. It refuses to run when no profile declares
`[tool.cassini.bake]` (`profile.for_bake`). The inputs are `uv.lock`,
`pyproject.toml`, `tests/storyboard/runner/package-lock.json`,
`scripts/creative-agent-stack.sh` (which holds `ADCP_PIN`), `Dockerfile`, and
`Dockerfile.test`. The digest is git's blob hash of one `<path> <blob id>` line
per file, in that order (`bake.inputs_digest`, the one implementation). The
builder checks the commit against its checkout before it builds, and the image
carries both as labels.

The supervisor image is pre-built too (cassini-2i57.19): a fresh server
otherwise built it at its first launch, 78–96 s on a Hetzner ccx63 and the
same on AWS cold runs, because the bake pre-built the repository it tests
but not the image that runs the run. The bake resolves the checkout of
cassini's main the launch's own fingerprint check reads (`bake.resolve_supervisor`,
over the source cache), requiring a successful refresh and refusing stale
fallback even when a cache exists. It copies that checkout aside — the cache resets itself on every
reader, and what ships must stay the tree the fingerprint was computed over
— and ships the copy to the builder over rsync, building `cassini-supervisor`
there with the Dockerfile, the stamping argument and the tag a launch's own
build passes, on the builder's rootless daemon, over ssh: the repository is
private, so the guest fetches nothing and holds no credential. The builder's
step only waits for the image and refuses one whose
`cassini.src-fingerprint` stamp is not the fingerprint the bake resolved, so
the reuse can never serve a supervisor from the wrong source; a first run
whose client's main is the baked one finds the image current and builds
nothing, and the tree is taken off the builder once the image is stamped.

#### Kernel command line

A Hetzner image boots with `spec_rstack_overflow=off`; an AWS image keeps the
kernel command line of its base (`bake.KERNEL_ARGS`, cassini-2i57.20). The
owner decided this on 2026-11-23:

- Hetzner's host gives its Zen 3 guests no microcode for the cheap SRSO
  mitigation, so the guest kernel uses Safe RET on every kernel return and
  reports `Vulnerable: Safe RET, no microcode`
  (`docs/fleet-measurements/2026-11-22/hz-inv-bench-hetzner-asis.txt:33`).
  Turning off this one mitigation, with retpolines and every other mitigation
  kept (`hz-inv-bench-hetzner-srso-off.txt:1`), comes within 1.5% of
  `mitigations=off`. The investigation expects it to cut a fresh ccx63 run
  by about 15%, from 1588 s to about 1370 s; the live check records the real
  figure ("Gaps").
- The accepted risk: code in the guest could in principle read the guest
  kernel's memory, which holds the Tailscale key and the ssh keys. The tests
  already run as `sacirunner`, which has passwordless sudo, so they reach
  nothing new.
- AWS's host mitigates SRSO itself (`Mitigation: IBPB on VMEXIT only`,
  `hz-inv-bench-aws-m8azn12.txt:35`), so AWS keeps its default. A provider
  with no entry, Azure included until its hosts are measured, gets no
  argument.

The parameter is the kernel's own: `spec_rstack_overflow=` with `off -
Disable mitigation` (torvalds/linux v6.8, `e8f897f4`,
`Documentation/admin-guide/kernel-parameters.txt:6094-6097`). On a CPU
without the SRSO bug the kernel never reads it
(`arch/x86/kernel/cpu/bugs.c:2413-2416`), so a non-Zen type boots as before.

Only a boot applies a kernel argument, so the argument goes into the baked
image, not the server's cloud-init. After the one-time install checks, the
builder's step writes `/etc/default/grub.d/99-cassini-fleet.cfg`, which appends
the argument to `GRUB_CMDLINE_LINUX_DEFAULT`, runs `update-grub`, and checks
that a `linux` line of `/boot/grub/grub.cfg` holds the argument. Ubuntu
noble's `grub-mkconfig` sources `/etc/default/grub` and then each
`/etc/default/grub.d/*.cfg` in order (grub2 `2.12-1ubuntu7.3`, `f34d2dd1`,
`util/grub-mkconfig.in:160-169`), so the file keeps the arguments the image
already has. A `grub.cfg` without the argument fails the step before the
pre-build, so no image is made. The builder never reboots, so the step cannot
read the result in sysfs; a server booted from the image can ("Gaps").

The change moves no image label. After a deploy, `--if-changed` keeps each
Hetzner pool on its current image, without the argument, until the weekly
rebake or a bake by hand without `--if-changed`.

#### Maintained image

`scripts/fleet-cron.sh install` adds two rebake lines beside reconcile's, under
their own lock and log (`fleet-bake.lock`, `fleet-bake.log`), so a bake never
holds up reconcile:

- The weekly line rebakes on Sunday at 03:37, which picks up updated base
  images and OS packages. Ordinary salesagent code changes need no rebake: they
  touch only the source copy and the layers after it, which every run rebuilds.
- The hourly line, at minute 7, passes `--if-changed`: it bakes only when the
  pool's newest ready image was built from other inputs, or carries no inputs
  label (`bake.Plan.up_to_date`).

Both run `scripts/fleet-cron.sh rebake --apply`, which runs `cassini fleet bake`
once per `--pool`, or for the bake's default pool: the first Hetzner pool, else
the first pool (`bake.chosen_pool`). The script decides nothing; the command
does, so the hourly tick and the same command by hand decide the same
(cassini-2i57.17). A failed bake whose create request could have incurred
charges leaves `rebake-failed-<pool>-<inputs>` in the state directory
(`fleet/source.py`). `--if-changed` skips those inputs for that pool until they
change, and only a bake without it, the weekly line's, tries them again. A
pool that gets an image, or whose newest ready image holds its inputs, loses
its files. A definite capacity refusal, a failure before the create, and a
bake stopped by a signal leave the attempt record alone.

A server's pool `image` resolves to the newest ready image with that
description, so a rebake takes effect at the next create.

### Controller

`cassini fleet reconcile --apply` runs every two minutes from cron on example,
which is always on, so a laptop that sleeps cannot leave servers running
(`scripts/fleet-cron.sh`, cassini-9rx5.23). Each tick runs under `flock -n`, so
a tick that comes while the previous one still runs is skipped with exit 75. It
appends a dated line, the controller's output, and its exit status to
`~/.local/state/cassini/fleet-reconcile.log`. The script resolves every path in
the lines when it runs, because cron's `PATH` finds neither cassini nor
anything in `~/.local/bin`. It finds its own lines by their marker comments,
`# cassini-fleet-reconcile` and `# cassini-fleet-rebake`, and leaves every
other line of the crontab alone.

Every `reconcile --apply`, whether invoked manually or from cron, also takes
an internal nonblocking lock before reading the fleet and journal. The lock
is a persistent sibling of the configured journal, `<journal>.reconcile.lock`,
so different configuration files addressing the same journal serialize. It is
distinct from cron's `fleet-reconcile.lock` and from the rotating journal file.
It stays held through all decisions, label writes, copies, deletions and archive
pruning, and is released on return, exception or process exit. A contender
does nothing and exits 75. If the lock cannot be opened, reconcile reports a
journal error, plans without applying anything, and exits 1. Dry runs take no
lock and create no journal or lock directory.

Each line bounds its own log (cassini-9rx5.24). Before a tick appends, a log
past 10 MiB moves to `<log>.1`, replacing the one there, so a log and the one
before it hold about 20 MiB at most. A move that fails leaves the log where it
is, and the tick still runs and appends, as a missing state directory once
stopped every tick (cassini-9rx5.29). The shell opens the log before `flock`
runs, so a tick that moves the log while an earlier tick still writes, such as
the hourly rebake during the weekly bake, leaves the earlier tick's last lines
in `<log>.1`. The bound is 10 MiB because a reconcile tick writes a few hundred
bytes to a few KiB, 720 times a day: each file holds days to weeks of ticks.

One reconcile run does the following, in order (`reconcile.reconcile`):

1. Lists every pool and observes every machine once.
2. Lists each pool's disk snapshots and images.
3. Decides every machine, every snapshot, and every image.
4. Sweeps stale builders (`sweep.sweep`).
5. With `--apply`, writes every label first, then carries out each deletion,
   then deletes the snapshots past retention and the images stuck in
   writing.

A pool that cannot be listed gets no decisions, and every other pool is acted
on. `cassini run`'s inline scale-up and the server's idle guard back the
controller up.

### Configuration

The file is `$CASSINI_FLEET_CONFIG`, else `$XDG_CONFIG_HOME/cassini/fleet.toml`,
else `~/.config/cassini/fleet.toml` (`config.config_path`). Without a file,
`cassini run` keeps single-host behavior, and `cassini fleet` commands exit 2.
An unknown
key is an error, and so is a key of the other provider, such as `ssh_keys` on an
AWS pool (`config._reject_other_providers_keys`). A single `[pool]` table reads
as a one-element list.

The top level takes two keys besides the tables, for credentials read from
AWS SSM Parameter Store (cassini-2i57.5):

| Key | Required | Default | Meaning |
|---|---|---|---|
| `secrets_region` | Once a credential reads `ssm:` | none | The region every `ssm:` parameter is read in |
| `secrets_profile` | No | boto3's default credentials | The AWS profile they are read with |

A `[[machine]]` entry takes the following keys:

| Key | Required | Default | Meaning |
|---|---|---|---|
| `name` | Yes | | The machine's name |
| `max_runs` | Yes | | How many full runs it holds at once |
| `ssh_alias` | No | `name` | What `REMOTE_TEST_HOST` is set to |
| `env` | No | none | Run variables for a full run placed there |

Every `[[pool]]` entry takes the following keys:

| Key | Required | Default | Meaning |
|---|---|---|---|
| `name` | Yes | | A lowercase DNS label of at most 52 characters |
| `provider` | No | `hetzner` | `hetzner` or `aws` |
| `max_servers` | Yes | | The most servers the pool holds |
| `runs_per_server` | Yes | | Full runs per server, and the server's slot cap |
| `server_types` | Yes | | Server or instance types, in order of preference |
| `locations` | Yes | | Hetzner locations or AWS zones, in order of preference |
| `image` | Yes | | What servers boot: the bake's description, or a fixed image |
| `archive_root` | Yes | | Where results are copied before a deletion |
| `idle_timeout_minutes` | No | 30 | The idle rule's timeout for a server whose last run set none; at most 1440, a day |
| `unreachable_timeout_minutes` | No | 60 | The unreachable rule's timeout; at most 1440 |
| `provision_timeout_minutes` | No | 15 | The provisioning rule's timeout; at most 1440 |
| `snapshot_retention_days` | No | 14 | How long reconcile keeps a disk snapshot, and an archive entry after its last copy |
| `min_idle_servers` | No | 0 | Idle servers kept warm while the pool is busy |
| `prepull_images` | No | salesagent's six base images | What the bake pulls |
| `tailscale_authkey_file` | To create a server | none | Where the Tailscale auth key is: a file, or `ssm:<parameter>` |
| `tailnet_domain` | No | none | The MagicDNS domain for each alias's `HostName` |
| `ssh_user` | No | `sacirunner` | The login user |
| `identity_file` | No | `~/.ssh/cassini-fleet` | The key cassini logs in with, a file or `ssm:<parameter>`; its `.pub` is authorized |
| `env` | No | none | Run variables for a full run on the pool's servers |

A Hetzner pool also takes the following keys:

| Key | Required | Default | Meaning |
|---|---|---|---|
| `token_file` | To create a server | `HCLOUD_TOKEN` for API calls | Where the fleet project's API token is: a file, or `ssm:<parameter>` |
| `firewalls` | No | none | Hetzner firewalls attached at creation, by name or id |
| `ssh_keys` | No | none | Hetzner SSH keys added at creation, by name or id |

An AWS pool also takes the following keys:

| Key | Required | Default | Meaning |
|---|---|---|---|
| `profile` | Yes | | The AWS profile its credentials come from |
| `market` | Yes | | `spot` or `on-demand` |
| `region` | No | `eu-central-1` | The region |
| `root_volume_gb` | No | 600 | The gp3 root volume's size |
| `root_throughput_mibps` | No | 500 | Its throughput |
| `root_iops` | No | 6000 | Its IOPS |

A credential is always named, never held: a file path, an `ssm:` parameter
name, or a profile name. An `env` value is a non-empty string or a whole
number. `cloudinit.user_data`
refuses to render a server's cloud-init without `tailscale_authkey_file`, and,
for a Hetzner pool, without `token_file`.

Each `ssm:` value is read once, when a command first uses it: the token
when it lists the pool, the ssh key before it reads a server or creates one,
the auth key when it creates one. It is held in memory and written nowhere,
except an `ssm:` identity: ssh reads its key from a file, so it goes to
`/dev/shm/cassini-fleet-<uid>/`, or to `$XDG_RUNTIME_DIR` when `/dev/shm` is
missing or that directory is not one of this user's, 0600 in a 0700
directory, rewritten only when the parameter changes, with its `.pub` beside
it (`credentials.Credentials`). A parameter that cannot be read stops the
command that uses it with exit 2, naming it, except the ssh key: when AWS
refuses or cannot answer the read and an earlier command left the key in
RAM, the command uses that key and says so in one line on stderr. Any other
prefix is refused by its key. The
controller's setup is in the runbook's
[Secrets in AWS SSM on the controller](../fleet-runbook.md#secrets-in-aws-ssm-on-the-controller).

The following example declares one permanent machine, one AWS spot pool, and
one Hetzner pool, in the intended order -- spot first, Hetzner last:

```toml
[[machine]]
name = "worker-a-vm"
max_runs = 2

[[pool]]
name = "spot"
provider = "aws"
profile = "cassini-fleet"
market = "spot"
max_servers = 3
runs_per_server = 1
server_types = ["m8a.12xlarge", "c8a.24xlarge", "m8azn.12xlarge"]
locations = ["eu-central-1a", "eu-central-1b", "eu-central-1c"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
tailscale_authkey_file = "~/.config/cassini/tailscale-fleet-authkey"
tailnet_domain = "tail1234.ts.net"

[[pool]]
name = "burst"
provider = "hetzner"
token_file = "~/.config/cassini/hcloud-fleet-token"
firewalls = ["cassini-fleet"]
max_servers = 3
runs_per_server = 1
server_types = ["ccx63"]
locations = ["hel1", "fsn1", "nbg1"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
tailscale_authkey_file = "~/.config/cassini/tailscale-fleet-authkey"
tailnet_domain = "tail1234.ts.net"
```

To add AWS on-demand between them, add a second AWS pool with the same keys,
another `name`, and `market = "on-demand"`: the order is spot, on-demand,
Hetzner last. The AWS types listed have measured
entries in the salesagent profile, and an m8a.12xlarge holds one full run.

### Agent interface

The following commands are the agent interface:

- `cassini fleet status [--json]` lists every machine with its kind, pool,
  state, live runs, free slots, load, and available memory, every run slot
  its box holds for a run, and every disk snapshot. The JSON adds each
  server's provider record, `busy_at`, `seen_at`, its taken run slots
  (`slots`), and reconcile's verdict with its due time.
- `cassini fleet up [--count N] [--apply] [--json]` creates servers ahead of
  a burst.
- `cassini fleet kill <name> [--force] [--no-archive] [--json]` archives one
  temporary server's results and deletes it.
- `cassini fleet reconcile [--apply] [--json]` prints or applies the
  controller's decisions.
- `cassini fleet bake [--apply] [--json]` plans or bakes a pool's image.
- `cassini run [--fleet-wait N]` places a full run on the fleet.

Status and reconcile report servers whose pool is missing or removed in
`anomalies` as `orphaned`. A provider sighting has `listed: true`. An open
journal entry alone has `listed: false` and needs verification. Check
`orphan_listing_errors` for incomplete coverage. Reconcile leaves these
servers for the operator even with `--apply`.

A command that acts on more than the one target it names (`reconcile`, `up`,
`bake`) is a dry run unless the caller passes `--apply`; `kill` names its
target and acts. The JSON output is a contract: each key has one type and one
meaning in every command (`fleet/wire.py`, cassini-2i57.13), every row a
command could act on carries `outcome` (`{code, reason, why}`, or null), and
keys are only ever added from here on. Every fleet command exits by one table
(`fleet/exits.py`, the runbook's "Commands"): 0 done, 1 a mutation it applied
failed, a listing it needed failed or a write is stuck, 2 it refused or no
fleet is configured or the configuration is invalid, 75 try again later.

### Libraries

`hcloud` 2.27.0
: The official Hetzner Cloud Python SDK, the only client for the Hetzner API.

`boto3` 1.44.9
: The official AWS SDK, pinned with `botocore` 1.44.9, whose service model
  every call in `aws.py` is checked against, and mypy checks the calls
  through the per-service stubs (`mypy-boto3-ec2`, `mypy-boto3-ssm`, under
  `TYPE_CHECKING`, cassini-2i57.18).

TestFlows GitHub Hetzner Runners
: Prior art, not a dependency; it is specific to GitHub Actions. The fleet
  borrows its server name as identity, its maximum idle time, and its standby
  pool.

### Open risks

- Probe cost. Measured on 2026-11-22 against a loaded worker-a-vm,
  `cassini stats --once` took 163 seconds and `cassini top --once` 13.9
  seconds, so the probe uses `top --once` with a 120-second timeout
  (`probe.CassiniProbe`).
- Spot capacity. Spot capacity under a burst is untested. One c7a.24xlarge
  spot instance was taken back 13 minutes into its image build
  (`Server.SpotInstanceTermination`).
- Run memory. Placement budgets 80 GB per run, while runs with a per-type
  entry peaked at 109–135 GB (cassini-9rx5.8). Each measured AWS type holds
  one run, so its pool's `runs_per_server` is 1.


## Invariants

1. The fleet keeps no state file. Each fact has one owner -- the
   configuration, the provider's labels, each machine's own daemon -- and
   every command reads it fresh. A cache, the server-number record included,
   is a cache: losing it costs re-computation, never correctness.
2. The fleet never oversubscribes a machine. Placement needs one free run
   slot and the profile's memory; two full runs on one machine are slower
   and fail tests that pass alone.
3. No run queues behind another. A waiting run claims a server of its own,
   and a placement reserves its slot on the machine itself before the run
   syncs, under the box's one admission lock; a reservation holds its slot
   for 15 minutes at most.
4. Every deletion passes the delete gate, which reads the server again
   first: the pool's listing for labels a placement wrote since, one probe
   for a run placed since, at a fresh clock. Only the gate mints the
   `Condemned` a provider's delete takes, and only the gate calls it.
5. No deletion loses the results. A copy first, a provider snapshot for a
   server it cannot copy, and the gate's three no-copy cases, which a
   record can block and never enable.
6. A kill honours a placement's `cassini.busy-at` stamp: a run placed since
   the first reading keeps the server until the reservation's 15 minutes
   have passed, before its run is live.
7. The two clocks fail safe. A missed update can only make a clock older, a
   writer acting on an older reading never moves one back, and a clock
   ahead past `policy.STAMP_SKEW_S` is unreadable and never deletes.
8. An incomplete reading never shows capacity, never shows a machine idle,
   and never deletes: on the controller's own failure the rules keep every
   server (`controller-failed`, `controller-suspect`).
9. The ports are the only door to a provider. The service never imports an
   adapter's module, and one contract suite holds every adapter of a port
   to the port's promises, over the fake, the Hetzner HTTP server, and the
   botocore stub.
10. One atomic write and one cache-directory convention serve every writer
    below the services (`cassini/fsutil.py`); `cassini/slots.py` keeps its
    own, because it is piped to the box and runs there alone.
11. A credential is always named, never held: a file, an `ssm:` parameter,
    or a profile, read at its first use, held in memory, and written nowhere
    but the RAM file ssh reads an `ssm:` identity from.
12. A fleet server is reachable only over the tailnet: the public address
    refuses SSH, the firewall and security group let no TCP in, and the
    metadata address is refused to the runner's uid.

## Done when

The fleet is done when every line names a passing test and the gaps table
is empty:

| Done when | Test | Bead |
|---|---|---|
| One contract suite holds every adapter of a port to the port's promises: the same refusals, the same entry names. | `tests/test_fleet_ports_contract.py::test_a_name_another_server_carries_is_refused_not_retried`, `tests/test_fleet_ports_contract.py::test_no_stock_for_any_pair_is_out_of_capacity`, `tests/test_fleet_ports_contract.py::test_a_server_the_provider_holds_none_of_is_refused`, `tests/test_fleet_ports_contract.py::test_every_archiver_names_one_servers_entry_alike` | none |
| mkstemp-then-os.replace appears only in `fsutil.py` and `slots.py`. | `tests/test_guards_one_atomic_write.py::test_mkstemp_then_os_replace_has_one_owner` | none |
| Placement tries the permanent machines first and never oversubscribes: a free slot and the profile's memory. | `tests/test_fleet_placement.py::TestARunLandsOnThePermanentMachineWithRoom::test_the_permanent_machine_with_the_most_free_slots_wins`, `tests/test_fleet_placement.py::TestARunLandsOnThePermanentMachineWithRoom::test_a_machine_short_of_the_profiles_memory_is_passed_over`, `tests/test_fleet_placement.py::TestARunLandsOnThePermanentMachineWithRoom::test_a_full_permanent_tier_sends_the_run_to_a_ready_temporary_server` | none |
| A waiting run creates a server of its own; no run queues behind another. | `tests/test_fleet_claims.py::TestTwoRunsWaitingAtOnceEachGetTheirOwnServer::test_two_waiting_runs_create_two_servers_and_each_lands_on_its_own`, `tests/test_fleet_slot_reservations.py::TestRunsPlacedAtOnceNeverQueueOnABox::test_three_runs_placed_at_once_on_one_free_slot_run_on_three_machines` | none |
| A pool that refuses a create gives way to the next pool in the file's order. | `tests/test_fleet_burst.py::TestNoRoomAndAPoolThatCanGrowStartsAServer::test_a_pool_out_of_stock_falls_through_to_the_next_pool`, `tests/test_fleet_pools.py::test_up_with_hetzner_out_of_stock_creates_on_aws_spot` | none |
| Only the gate deletes, and it reads the server again first. | `tests/test_guards_fleet_one_delete_gate.py::test_only_the_gate_deletes_a_server_or_mints_what_a_delete_takes`, `tests/test_fleet_deletion_safety.py::test_a_run_that_starts_during_the_copy_keeps_the_server` | none |
| A kill honours a placement's stamp: a run placed since the first reading keeps the server. | `tests/test_fleet_deletion_safety.py::test_a_kill_during_a_placement_mid_copy_is_refused_and_names_the_placement_stamp`, `tests/test_fleet_deletion_safety.py::test_a_kill_thirty_seconds_after_a_placement_is_refused_before_the_run_is_live` | none |
| A deletion copies the results first, and a copy that fails keeps the server. | `tests/test_fleet_archive_results.py::test_kill_copies_exactly_the_results_of_every_run_directory`, `tests/test_fleet_archive_results.py::test_a_copy_that_fails_still_keeps_the_server` | none |
| No label write moves a clock back or drops a label. | `tests/test_fleet_deletion_safety.py::test_no_controller_label_write_moves_a_clock_back_or_drops_a_label` | none |
| An incomplete reading never counts as idle, and the controller's own failure keeps every server. | `tests/test_fleet_reconcile.py::test_an_unreachable_reading_never_counts_as_idle` | none |
| A server joins the tailnet under its own name, and its ssh config is written from the listing. | `tests/test_fleet_server_creation.py::test_status_writes_one_alias_per_listed_server_reached_over_the_tailnet`, `tests/test_fleet_sshconfig.py::test_one_host_per_server_with_its_tailnet_name_user_and_key` | none |
| The bake leaves one labelled image and no builder. | `tests/test_fleet_bake.py::test_an_applied_bake_leaves_one_labelled_image_and_no_builder` | none |
| Every fleet command prints one JSON shape per key and exits by one table. | `tests/test_fleet_one_contract.py::TestOneShapePerKeyAcrossTheCommands::test_every_key_the_commands_print_holds_one_json_type`, `tests/test_fleet_one_contract.py::TestOneExitTable::test_each_command_exits_by_the_table` | none |
| The idle guard fences the box and records its intent before it deletes. | `tests/test_fleet_idle_guard.py::test_an_idle_server_is_fenced_and_its_intent_recorded_before_it_deletes_itself` | none |
| A reclaim notice is recorded and the runs ended while the machine still answers. | `tests/test_fleet_reclaim_watch.py::test_a_notice_is_recorded_in_both_run_roots_before_every_live_run_is_ended` | none |
| The metadata block refuses the runner's uid on both address families. | `tests/test_fleet_metadata_block.py::test_the_block_installs_one_owner_rule_per_family_refusing_the_runners_uid` | none |
| A run's environment is chosen by the one precedence, highest row first. | `tests/test_run_variables.py::TestTheEnvBannerFollowsThePrecedence::test_row_1_an_export_wins_over_a_pools_table_and_the_pools_line_says_so`, `tests/test_run_variables.py::TestTheEnvBannerFollowsThePrecedence::test_row_3_a_type_entry_wins_over_the_box_defaults_and_their_line_says_which` | none |
| The server-number record never hands a name out twice, and a machine with no record of its own still numbers past every server created before it. | `tests/test_fleet_server_creation.py::test_a_deleted_servers_name_is_not_given_to_the_next_server`, `tests/test_fleet_server_creation.py::test_a_machine_that_never_created_a_server_still_numbers_past_recent_ones` | none |
| A created server is probed between the looks, and the probe's first answer places the run within ten seconds. | `tests/test_fleet_created_server_probe.py::TestTheWaitProbesTheServerItCreated::test_between_the_looks_only_the_servers_this_wait_created_are_probed`, `tests/test_fleet_created_server_probe.py::TestTheWaitProbesTheServerItCreated::test_the_probes_first_answer_places_the_run_within_ten_seconds` | none |

## Gaps on `main`

The following gaps separate `main` from the design:

| Gap | Where | Bead |
|---|---|---|
| `fleet/placement.py` writes `REMOTE_TEST_HOST` through `main._pin_host`, the one write of the environment outside an entry point's preamble: the daemon boundary (the open epic `cassini-ry7g`; its constructor half, `cassini-ry7g.3`, landed without the per-host derivation) would have each capability built from a host, and the fleet's reach into `main.py` is recorded against it. | `main.py`, `fleet/placement.py` | cassini-ry7g |
| The metadata block keeps test containers off the cloud metadata service: live-accepted on both providers' rootless daemons (cassini-9rx5.38, closed); a container on the rootful daemon beside them still answers, and the rootful dockerd's reason to run is undecided. | `cassini/fleet/cloud-init.yaml` | cassini-2i57.61 |


### Concurrent inventory reads and provider quotas

Ordinary status/placement reads coalesce Hetzner provider metadata for at most
30 seconds in a private local listing store. All launchers using the same
configuration, token, endpoint and pool share one refresh. Each look still
probes the machine and its run slots afresh; the cached metadata is never
used for growth planning, label merging, reclaim or deletion safety reads.
AWS metadata continues to be read directly. Expired, corrupt or failed
listings never become an empty pool or fresh capacity.

The local store's kernel lock covers metadata refreshes and mutations. A
mutation acquires it and invalidates the old record before calling the
official SDK. No fallible cache write follows an acknowledged mutation, and
a process that dies leaves no lasting lock. Different pool/account scopes
use independent files, so one slow provider does not hold up the others.

Placement's seen-at heartbeat writes are coalesced for at most 60 seconds,
or a tenth of that pool's unreachable timeout when shorter. Missing and
unreadable values are written immediately. The chosen machine's busy-at is
always stamped. A separate local per-pool critical section serializes fresh
label merges; provider identity checks and later clock preservation remain
in the common label writer.

A Hetzner rate-limit response starts a shared 60-second cooldown for that
token and endpoint, across pools and all SDK operations. The official SDK
can finish its five retries (six requests) before returning this refusal;
operations already in flight can each finish those retries too. New local
operations then refuse without a provider request. Diagnostics retain
unknown inventory instead of announcing that every machine is full, and
never include the provider's token prefix. The store coordinates one user's
local launchers, not unrelated hosts sharing the same public IP.

The representative three-worker, twelve-waiter HTTP replay counts every
lookup, heartbeat write and growth reread: 72 requests before this change
(36 GET and 36 PUT), 18 for sequential looks after it, and 28 when twelve
processes all start from the same old snapshot. These measurements cover
one-page healthy worker listings. Pagination, auxiliary create-action
history, controller reconciliation, baking and independent hosts consume
additional provider requests; these figures are not a fleet-wide quota
guarantee.
