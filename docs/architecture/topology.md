# Topology: boxes, daemons, and capacity

Where runs execute, how cassini reaches the daemon, how many runs a box admits,
and what happens when a daemon dies. The procedure for building a box is
`docs/box-provisioning-checklist.md`.

## Design

### Boxes and daemons

- **The workload runs in a VM, never on the physical host.** A container shares
  the host kernel, so a kernel panic under a heavy test run takes the host down
  with it; only a hypervisor contains it. The physical host keeps its own
  services and is one more client of the VM.
- **Each identity on a box has its own rootless Docker daemon.** Rootless Docker
  maps only the invoking identity's uid, so containers run as that identity and
  cassini needs no uid or gid workaround (`identity.py` holds none). State shared
  across identities on one box, such as slot files, must be world-writable,
  because a shared Unix group does not cross the user-namespace mapping.
- **cassini addresses the daemon per process.** It derives
  `DOCKER_HOST=ssh://<host>/run/user/<uid>/docker.sock` for each invocation and
  persists no Docker context (cassini-i388). Docker's ssh transport follows the
  ssh configuration, including a `ProxyJump` through the physical host. A
  missing address fails loudly and never falls back to the local daemon, and a
  local-socket `DOCKER_HOST` is overridden off the box, so test containers never
  land on a physical host's daemon.
- **cassini verifies which daemon answered before every call.**
  `runtime.verified_daemon()` checks the daemon's identity, and a refusal raises
  `DaemonRefused` for reads and writes alike (cassini-ockg, cassini-4ly5).
- **A box that does not answer ends the call that asked it within a bound.**
  Every ssh `runtime._run_remote()` builds carries `ConnectTimeout` (10 s, the
  handshake's own budget) and `BatchMode=yes`, which leaves a ControlMaster
  that is already up working. A call whose command is an instant check also
  has an overall timeout: the socket probe, the first ssh of every command
  (20 s), and the handshake (10 s), whose refusal names the box. A box build or
  a sync is bounded only at connect, so it runs as long as its work takes
  (cassini-074f). The ssh that rsync starts for `sync.py` carries the same two
  bounds through `-e`: a run's push and pull, and the fleet's archive copy,
  whose failure names the host. No copy has an overall timeout, because a big
  copy can take long (cassini-u1yd).
- **A repository's facts live in its profile, never in the tool.** A malformed
  or incomplete profile is refused by name and never replaced by another
  repository's (cassini-txgi). salesagent's profile ships inside cassini
  (`cassini/profiles/salesagent.toml`), because salesagent is a public
  repository and this toolchain's box conventions do not belong in it.

### Admission and capacity

- **Admission measures the resource that runs out.** A launch is refused when
  the box lacks the memory for another stack (cassini-78ep).
- **Slots are files under `flock`.** `slots.py` admits a run by locking a slot
  file; no queue daemon holds admission, so a crash releases the slot with the
  process.
- **worker-a-vm runs at most two stack runs at once, box-wide, with slices
  alongside.** A stack run is a full run that brings up the compose stack. The
  box's slot cap holds the limit (`.slots/.cap` is 2, set with `cassini cap`),
  counted separately from slices. Fleet placement puts one run there
  (`max_runs = 1`, owner, 2026-11-23), and a run pinned there with the fleet
  configured is admitted against that limit too, and refused past it
  (cassini-2i57.59). Only a client with no fleet configured reaches the
  cap's second run (cassini-9rx5.32).
- **Size a box from measured peaks.** A full salesagent run peaks near 77 GB on
  worker-a-vm and near 100 GB on an AWS m7a.12xlarge, and the fleet budgets
  80 GB per run (cassini-9rx5.32).
- **Burst capacity comes from the fleet.** A full run that does not fit goes to
  another machine with room for it, never onto an oversubscribed one
  (cassini-9rx5, [Fleet](fleet.md)).

### A daemon's death

Rootless `dockerd` runs in `docker.service`, a unit of its identity's user
manager, and that unit's cgroup holds dockerd, containerd and one containerd
shim per container. Each container's processes run beside it, in a transient
unit of the same user manager, `docker-<id>.scope`. When the daemon dies,
systemd stops its unit and the shims with it, and the containers keep running
and keep their memory with no daemon to stop them, while Docker's record says
they are not running or is gone. One OOM kill on worker-a-vm on 2026-11-22 left
117 processes in 25 such units holding 42.6 GB. The hand cleanup killed what
`docker ps -a` did not list, so on 2026-11-25 another 13 units of that death
still held 19.4 GB: Docker listed them as not running (cassini-tjzo).

- **The service manager that starts the daemon stops its containers with it.**
  Every path that provisions rootless Docker installs one drop-in,
  `/etc/systemd/user/docker.service.d/50-cassini-stop-containers.conf`. Its
  `ExecStopPost` kills every `docker-*.scope` of the user manager once
  `docker.service` has stopped, for any reason, before `Restart=` starts it
  again. The drop-in is box-wide, so it covers every identity's daemon, and a
  sweep that fails or hangs cannot keep the daemon down. The fleet's
  cloud-init, `docs/vm-cloud-init.yaml` and `scripts/setup-rootless-docker.sh`
  install the same file. A user manager that has `docker.service` loaded
  already reads the drop-in only after a `daemon-reload`, never a restart: the
  script reloads every running user manager on the box, and the fleet's
  runcmd reloads sacirunner's.
- **cassini names what no daemon manages and never stops it.** The host probe
  reads the identity's container cgroups, every cgroup in each container's
  subtree, and its containerd shims. A cgroup that holds processes while no
  shim runs for it is named by its unit, with its processes and memory, in
  `top --once` and `stats --once` (`unmanaged_containers`) and in a warning
  before each full-run launch is admitted. When the probe could not read the
  tree or list the shims, the key is null and nothing is named. cassini's reaper never sweeps processes or cgroups that Docker
  does not know, because it removes only what it can prove cassini owns. On
  the box, `systemctl --user kill --signal=SIGKILL docker-<id>.scope` frees
  one. Never use a glob while the daemon is up: it matches the live
  containers too.

### Images are run by digest

An image tag can disappear for a short window: Docker events have shown
`create/tag`, then `untag/delete` two seconds later, then about 60 seconds with
no such tag, then `create/tag` of identical content, on a box with one daemon
and one builder. The cause is unknown; the reaper and `purge_stale_data()` are
ruled out. A launch that names the tag in that window fails with "No such
image". cassini resolves an image to its digest at launch and runs by digest, so
a tag that disappears afterwards cannot take the image away (cassini-unhj).
`supervisor.py` recognises the failure text, and `lifecycle.py` replays image
events for the window around a failure.

## Done when

Topology is done when every line names a passing test and the gaps table is
empty:

| Done when | Test | Bead |
|---|---|---|
| `verified_daemon()` refuses two transports that name different daemons, and a daemon other than the expected one. | `tests/test_verified_daemon.py::TestOrchestration::test_transports_naming_different_daemons_refuses_and_names_both`, `tests/test_verified_daemon.py::TestOrchestration::test_expected_daemon_mismatch_refuses_even_when_both_transports_agree` | none |
| An image runs by digest: its tag never leaves `ensure_image()`. | `tests/test_image_digest_confirmation.py::TestEnsureImageReturnsDigestNotTag::test_the_tag_never_leaves_ensure_image` | none |
| cassini never falls back to the local daemon. | no test yet | cassini-xyy7 |
| A failed or timed-out socket probe is not cached. | no test yet | cassini-d6ar |
| Slices and full runs are admitted against separate caps. | no test yet | cassini-9rx5.32 |
| Slot admission counts an unreadable reservation file as taken. | no test yet | cassini-c26m |
| The supervisor's wait message names the box's real slot cap. | no test yet | cassini-8hqw |
| An rsync ssh hop's connect is bounded, so an archive copy cannot stop reconcile. | no test yet | cassini-u1yd |
| Every path that provisions rootless Docker installs the drop-in that kills a stopped daemon's container scopes and no other unit, and nothing in it can keep the daemon from restarting. A user manager that loaded `docker.service` before the file landed is reloaded, never restarted. | `tests/test_a_dead_daemons_containers_die_with_it.py::test_the_sweep_kills_every_container_scope_and_no_other_unit`, `tests/test_a_dead_daemons_containers_die_with_it.py::test_the_sweep_cannot_keep_the_daemon_from_coming_back`, `tests/test_a_dead_daemons_containers_die_with_it.py::test_a_fleet_server_reloads_sacirunners_manager_and_never_restarts_dockerd`, `tests/test_a_dead_daemons_containers_die_with_it.py::test_the_vm_template_carries_the_fleets_drop_in_byte_for_byte`, `tests/test_a_dead_daemons_containers_die_with_it.py::test_setup_rootless_docker_installs_the_same_drop_in_and_reloads_every_running_manager` | cassini-tjzo |
| A container cgroup that holds processes, at any depth of its subtree, while no shim runs for it is named in `top --once` and `stats --once`, and before a full-run launch is admitted; a shim listing that could not be read names nothing. | `tests/test_a_container_no_daemon_manages_is_named.py::test_a_cgroup_with_processes_and_no_shim_is_named_by_its_unit`, `tests/test_a_container_no_daemon_manages_is_named.py::test_processes_levels_down_in_the_scope_are_counted`, `tests/test_a_container_no_daemon_manages_is_named.py::test_a_container_whose_shim_runs_is_never_named`, `tests/test_a_container_no_daemon_manages_is_named.py::test_a_shim_listing_that_could_not_be_read_says_null_never_every_container`, `tests/test_a_container_no_daemon_manages_is_named.py::test_stats_once_names_the_same_containers`, `tests/test_a_container_no_daemon_manages_is_named.py::TestAFullRunLaunchWarns::test_the_launch_names_every_unmanaged_container_and_what_it_holds`, `tests/test_a_container_no_daemon_manages_is_named.py::TestAFullRunLaunchWarns::test_a_refusal_for_memory_names_them_first` | cassini-tjzo |
| A check holds `docs/vm-cloud-init.yaml` and `scripts/provision-vm.sh` to the same directory modes, default Docker context, and address pools. | no test yet | cassini-pseh |

## Gaps

The following gaps separate the boxes and `main` from the design:

| Gap | Where | Bead |
|---|---|---|
| One semaphore counts slices and full runs together, with a default cap of 5. | `lifecycle.py`, `supervisor.py` | cassini-9rx5.32 |
| `cassini stats`'s screen does not show unmanaged containers; only the two `--once` payloads and a full-run launch do. | `stats_app.py` | none |
| `/srv/sa-runs` and `/srv/sa-tests` are mode 1777 in `docs/vm-cloud-init.yaml` and 2775 in `scripts/provision-vm.sh`; cross-identity sharing needs world-writable. | the two files | cassini-pseh |
| `docs/vm-cloud-init.yaml` keeps rootful as the box's default Docker context, and `scripts/setup-rootless-docker.sh` switches it to rootless; a comment in the cloud-init still describes a per-host Docker context. | the two files | cassini-pseh |
| Address pools are configured only for the rootful daemon; the rootless daemons may need them too. | `daemon.json` | cassini-pseh |
| The VM's static DHCP reservation is not scripted. | `scripts/provision-vm.sh` | cassini-pseh |
| Nobody has tested that a guest kernel panic stays inside the VM. | `docs/box-provisioning-checklist.md` | cassini-pseh |
| The cause of the disappearing image tag is unknown. | box image events | none |
| An rsync copy whose box stops answering after the connect can still hang. `ConnectTimeout` bounds nothing once the session opens, and macOS openrsync's `--timeout` reports the stall and then waits for its ssh. Whether GNU rsync's `--timeout` ends `rsync_pull_tree()` on the fleet's Linux controller has not been measured. | `sync.py` | none |
| A `_run_remote()` call whose command is an instant check, other than the socket probe, the handshake and the slot script, has no overall timeout. A box whose sessions open and never run their command can still hang it after a handshake succeeded. | `top.py`, `daemon.py`, `runtime.py`, `lifecycle.py`, `main.py`, `sync.py` | none |
| A refused handshake is not remembered within a process, so each daemon call against a box that does not answer waits out the bounded handshake again. `cassini status` makes three such calls and ends after about 77 s. | `runtime.py` | none |
