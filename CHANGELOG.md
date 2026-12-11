# Changelog

## 0.2.10 (2026-12-11)

- Publish Cassini under Apache-2.0 from `postindustria-tech/cassini`, with
  installable packages, checksums and deployment examples. Private deployment
  values and credentials stay outside the distribution.

- Retire idle temporary workers after preserving interrupted and orphaned results,
  without turning provisional records into completed test verdicts. Snapshot
  regular files safely, verify their bytes, and account for nested sockets and
  symlinks without following them. Real preservation failures still stop deletion.
- Show the latest exact-instance deletion failure and overdue deadline in fleet
  status using the controller's current and rotated journal history.

- Finish supervisor image builds when the Docker client exits, even if a
  credential helper keeps inherited output descriptors open. Capture the build's
  output without waiting for helper EOF and clean up its owned process group.
- Bound supervisor image builds to twenty minutes and refuse to launch an
  unconfirmed image after timeout or failure. Existing Docker credentials,
  daemon selection, source freshness and image digest checks are preserved.
- Stop counting leftover provisioning services as a live run after its
  supervisor exits. Actual running tests still occupy capacity, and orphan
  cleanup continues to preserve live runs and unrelated services.
- Renew a preparing run's reservation every five minutes for at most thirty
  minutes, using the worker's clock and the existing fifteen-minute expiry.
  Unknown admission refuses a pinned fleet run or sends automatic placement
  elsewhere; a busy fleet supervisor refuses instead of queuing.
- Share short-lived Hetzner listings and rate-limit cooldowns between local
  processes, and avoid redundant placement heartbeat writes. Worker probes and
  mutation safety checks stay fresh; unknown inventory is reported explicitly.
- Keep run provenance JSON out of suite totals and warnings while preserving
  actual pytest reports, including suites named `meta`.
- Correct `top --help` to advertise the supported `REMOTE_TEST_HOST` selector.

## 0.2.9 (2026-12-08)

- Preserve literal runner delimiters and quoted test filters through `cassini run`,
  detached preparation and the supervisor. Cassini options stop at the runner
  delimiter, so a filtered invocation reaches the selected runner unchanged.

## 0.2.8 (2026-12-08)

- `cassini fleet dashboard` shows workers, builders, live/reserved runs and
  durable costs in one terminal view, refreshing every five minutes. Separate
  currencies and unknown, incomplete or stale readings stay explicit.
- Keep builder SSH routes through ordinary worker refreshes, and remove them
  only after confirmed deletion. Bound startup readiness to five minutes while
  allowing cloud-init login setup to finish; refuse host-key/daemon identity
  mismatches immediately.
- Preserve and enrich exact-generation billing metadata independently of
  workload health, including closed records and listed-gone instances.
  Refuse conflicting known facts and keep historical missing data unpriced.
- Reports distinguish priced charges from incomplete historical data; missing
  amounts are never presented as zero.

## 0.2.7 (2026-12-03)

- Fleet costs reports separate actual elapsed run seconds from allocated
  machine seconds consistently for cloud and permanent machines. Concurrent
  runs keep their full elapsed durations while sharing the bill; rate and
  storage components do not duplicate time, and unknown ends stay unknown.

## 0.2.3 (2026-12-02)

### Reliability

- Count unreadable slot reservations as occupied to prevent overlapping runs.
- Retry failed Docker socket probes instead of caching an unavailable socket.
- Stop and join preparation cancellation watchers before handoff or context
  cleanup, preventing late interrupts and leaked background reads.
- Refuse supervisor image rebuilds from stale source copies.
- Resume Docker logs from exact records, preserving stdout, stderr and partial
  lines across reconnects and bounded cancellation.
- Report invalid status profiles before contacting a machine.
- Recognize colored security-audit verdicts without changing anchored patterns,
  failure precedence, missing-evidence refusal or raw logs.

### Team setup and archives

- A generic team setup installs the latest stable release using `uv`, imports
  each member's supplied reader credentials, and configures the shared fleet
  and SSH access. Downloaded credential files are kept private.
- Controllers can retain the latest 50 completed run payloads globally with
  `archive_keep_runs`, independently of durable journals.
- Count-retention dry runs report the planned removals. Failed payload cleanup
  preserves manifests so the next controller tick can retry it.

## 0.2.2 (2026-12-01)

- Preserve run identity and reports through detached provisioning and fleet
  reclamation, including routing run IDs to their recorded machines.
- Recover completed reports and positive reclaim evidence through the SSH
  controller. Preserve preparation locks and durable cancellation identity.
- Reject invalid profiles with one diagnostic and exit code 2.

## 0.2.1 (2026-11-25)

### Fleet

- An idle temporary server goes after 30 minutes by default. A project sets
  its own with `idle_timeout_minutes` in its profile (at most 60); salesagent
  sets 30. AWS bills by the second, so an AWS server goes at its timeout.
  Hetzner bills every started hour, so a Hetzner server past its timeout is
  kept to the last 8 minutes of its paid hour.
- A full run pinned with `REMOTE_TEST_HOST` to a fleet machine that already
  holds its full-run limit is refused (exit 2), never queued; it says to
  unset `REMOTE_TEST_HOST`.
- The idle guard on each server fences its box, reads its slots, reservations,
  live runs and pull markers, records its intent on Hetzner, and reads them
  again before it deletes. The reclaim watcher fences before it ends runs.
- Pool timeouts above a day are refused, and a reading with an oversized
  number marks its machine incomplete instead of failing the look.

## 0.2.0 (2026-11-25)

The fleet: `cassini run` places every full run on a machine with room,
creating a temporary server when none has any, and a controller deletes
idle servers through one gate.

### Fleet

- `cassini run` places each full run, for every project, when
  `~/.config/cassini/fleet.toml` exists and `REMOTE_TEST_HOST` is unset. It
  takes the machine already running the worktree's run, then the machine the
  worktree's last full run went to, then a permanent machine, then a ready
  server of the first pool in order, and otherwise creates a server and
  waits for it. The run reserves its slot before the sync, and the banner
  names the machine and why.
- Pools on AWS (spot and on-demand) and Hetzner Cloud, each with its own
  server types, locations, limits, and idle timeout.
- `cassini fleet status`, `reconcile`, `up`, `kill`, and `bake`, with one
  JSON shape per key and one exit table.
- A controller (`scripts/fleet-cron.sh`) runs `fleet reconcile --apply`
  every two minutes and rebakes images when their inputs change. Only the
  delete gate deletes a server: it fences the machine, reads its slots and
  runs again, and copies results first.
- Each server has a lifecycle phase, recorded intents, and a transition
  journal, so a deletion the fleet did not ask for reads as an anomaly.
- A reclaim watcher on each server ends its runs as `reclaimed` inside a
  spot interruption's notice, and the follower pulls what they left.
- Images bake from the profile's `[tool.cassini.bake]` facts. Hetzner images
  boot with `spec_rstack_overflow=off`.
- Secrets come from AWS SSM Parameter Store.

### Runs and boxes

- The reaper judges every container and network by Docker's own clock
  (start, finish, or creation time plus its TTL), with one rule.
- A rootless dockerd that dies takes its containers with it, and
  `cassini top`/`stats` name any container no daemon manages.
- The stats TUI moves the cursor to the first run that `a` reveals.
- The salesagent profile forwards the GAM suite settings.
- `cassini --help`, `cassini run --help`, and `cassini prime` describe
  placement.

## 0.1.0

The single-box offload: `cassini run`, `test`, `status`, `fetch`, `kill`,
`top`, and `stats` against one CI box.
