# Provisioning a new cassini compute box — checklist

This is the part that ISN'T safe to blindly script, because it depends on
whatever disk/RAID state the box arrived in and on decisions only the box
owner should make. `scripts/provision-vm.sh` and
`scripts/setup-rootless-docker.sh` handle the parts that are the same every
time; this doc is the parts that aren't.

Why a VM at all: a container shares the host kernel, so only a hypervisor
gives a real crash boundary. The workload runs in a KVM guest, and the
physical host keeps its own services. `docs/architecture/topology.md` has the
design; this checklist is the procedure.

## 1. Audit before touching anything

```
ssh <new-box> "lscpu; free -h; lsblk; df -h; cat /etc/os-release"
```

Confirm: how many disks, what type (NVMe vs SATA — mixing them in one RAID
caps the array at the slowest member's throughput), whether it's still in
Hetzner's rescue system (hostname `rescue`, root on an NFS overlay — no OS
installed on the real disks yet) or already has an OS on it.

## 2. Decide the disk layout — ask the box owner, don't assume

Ask these explicitly every time rather than defaulting:

- **Is this box purely CI compute, or does it also run the general
  services stack** (wiki, Argilla, auth, agent tooling, etc.)? This decides
  how much host capacity to reserve before sizing the VM.
- **How much redundancy does the data on this box actually need?** RAID0
  has zero redundancy — fine for disposable test-run data, NOT fine if the
  box also holds anything that isn't trivially reproducible elsewhere. A
  split (small RAID1 for real data, RAID0 for the disposable CI pool) is
  usually the right compromise, not an all-or-nothing choice.
- **Did Hetzner's `installimage` already claim the disks?** Its default
  template on a 3-disk box RAID5's *all three disks together* (including
  slow SATA if present) for a modest root partition, leaving the rest of
  each NVMe unpartitioned. That's usually fine to leave alone — don't
  re-partition disks with an existing filesystem without a clear reason;
  carve new partitions in the *unused* space instead.

## 3. If adding partitions to already-partitioned disks

Wait for any in-progress `mdadm` resync/rebuild to finish first — check
with `mdadm --detail /dev/mdN | grep -E 'State|Rebuild'`. Partitioning
unused space on a disk that's also an active RAID member is metadata-safe,
but heavy writes (mkfs, building a new array) contend for the same physical
I/O and will slow the resync (and get slowed by it).

Then, for a RAID1-slice-plus-RAID0-pool split (adjust sizes to what was
agreed in step 2):

```
# on each NVMe, add a partition in the free space for the RAID1 slice,
# then another for the RAID0 pool — exact start/end depend on what's
# already there, check with `parted /dev/nvmeXn1 print free` first.
parted /dev/nvme0n1 --script mkpart primary <start> <end>   # RAID1 slice
parted /dev/nvme1n1 --script mkpart primary <start> <end>
parted /dev/nvme0n1 --script mkpart primary <start> <end>   # RAID0 pool
parted /dev/nvme1n1 --script mkpart primary <start> <end>

mdadm --create /dev/md3 --level=1 --raid-devices=2 /dev/nvme0n1pN /dev/nvme1n1pN
mkfs.ext4 /dev/md3
mdadm --create /dev/md4 --level=0 --raid-devices=2 /dev/nvme0n1pM /dev/nvme1n1pM
mkfs.ext4 /dev/md4

# persist across reboot
mdadm --detail --scan >> /etc/mdadm/mdadm.conf
update-initramfs -u
echo '/dev/md3  /srv/services   ext4  defaults  0  2' >> /etc/fstab
echo '/dev/md4  /srv/vm-images  ext4  defaults  0  2' >> /etc/fstab
mkdir -p /srv/services /srv/vm-images
mount -a
```

Verify with `lsblk`, `mount | grep /srv`, `df -h` before moving on — same
"verified, live, not assumed" rule as everything else here.

## 4. Provision the VM

```
scripts/provision-vm.sh \
  --name worker-a-vm --vcpu <N> --ram-gib <N> --disk-gib <N> \
  --pool-path /srv/vm-images \
  --ssh-pubkey "$(cat ~/.ssh/saci_ci.pub)"
```

Sizing: reserve host capacity for the services that actually run there
(8 cores / 32 GB covered controller-host's footprint) and give the rest to the VM.
Size RAM above the *measured* peak of a heavy run, not a guess: a full
salesagent run peaks near 77 GB on worker-a-vm and near 100 GB on an AWS
m7a.12xlarge (`docs/architecture/topology.md`). Re-measure when the test suite grows.

### What the script does, and where it bites

- **Storage and image.** A directory-backed pool `vmpool` at `/srv/vm-images`
  (autostart on), and the Ubuntu 24.04 cloud image
  (`noble-server-cloudimg-amd64.img`) copied to a qcow2 and resized. qcow2 is
  sparse: disk use grows with real writes.
- **Cloud-init.** A NoCloud seed built with `cloud-localds`. Create the
  identity with explicit `runcmd:` commands (`groupadd -g 1001 ci`,
  `useradd -m -u 1003 -U -G ci,docker,sudo ...`), never the declarative
  `groups:`/`users:` modules: `groups: [ci: [1001]]` means "add a user named
  `1001` to group `ci`", fails schema validation, and fails silently.
- **Read cloud-init's state; don't infer it from elapsed time.**
  `virt-cat --format=qcow2 -a <image> /var/log/cloud-init-output.log` reads
  the log straight off the disk, without ssh, even while the VM runs. Elapsed time says nothing about whether cloud-init finished.
- **CPU and I/O.** `virt-install --cpu host-passthrough` with virtio disk and
  network drivers.
- **Networking.** libvirt's default NAT network, not a bridge: bridging is
  unreliable on a single-public-IP dedicated box. Pin the VM's IP with a
  static DHCP reservation on its MAC; the script does not do this yet
  (cassini-pseh), so add it by hand with `virsh net-update`.
- **Crash recovery.** The script sets `on_crash=restart` in the domain's
  persistent configuration. libvirt applies it only after the current boot
  ends, so verify it after the next restart:
  `virsh dumpxml <vm> | grep on_crash`.
- **Identity.** `sacirunner` (uid 1003) in group `ci` (gid 1001), with
  `docker` and `sudo` membership. The mode of `/srv/sa-runs` and
  `/srv/sa-tests` differs between `scripts/provision-vm.sh` (2775) and
  `docs/vm-cloud-init.yaml` (1777); cross-identity sharing under rootless
  Docker needs world-writable (cassini-pseh).

### Host cleanup

Never run a blanket `docker system prune -a --volumes` on the physical host.
It cannot tell this project's disposable images from another tenant's
stopped deployment, and it destroys anonymous volumes holding another tenant's data. Clean up only what you labelled.

## 5. Rootless Docker inside the guest

```
scripts/setup-rootless-docker.sh worker-a-vm --uid 1003
```

The script also installs a drop-in for every identity's rootless
`docker.service`. When the daemon stops, for any reason, the drop-in stops its
containers too. Without it, a container whose daemon died keeps running and
keeps its memory (`docs/architecture/topology.md`, "A daemon's death").

## 6. Wire up SSH

Add to `~/.ssh/config` (adjust the alias names):

```
Host example-b
    HostName <box public IP>
    User root
    IdentityFile ~/.ssh/<key for this box>
    IdentitiesOnly yes
    AddKeysToAgent yes
    ControlMaster auto
    ControlPath ~/.ssh/cm-%r@%h:%p
    ControlPersist 10m
    ServerAliveInterval 30
    ServerAliveCountMax 3

Host worker-a-vm
    HostName <DHCP lease IP from provision-vm.sh's output>
    User sacirunner
    ProxyJump example-b
    IdentityFile ~/.ssh/saci_ci
    IdentitiesOnly yes
    AddKeysToAgent yes
    ControlMaster auto
    ControlPath ~/.ssh/cm-%r@%h:%p
    ControlPersist 10m
    ServerAliveInterval 30
    ServerAliveCountMax 3
```

`IdentitiesOnly yes` matters — without it an agent holding several keys can
exhaust the guest sshd's `MaxAuthTries` before offering the right one.

`ControlMaster`/`ControlPath`/`ControlPersist` are NOT an optional performance
nicety here — omit them and cassini's `daemon.py` calls and `run_remote()` open a
brand-new SSH session for every single remote call instead of reusing one
multiplexed connection. Combined with `loginctl enable-linger` on the guest
(step 5, deliberately kept on so rootless docker survives an SSH disconnect),
each of those sessions gets stuck in logind's "closing" state forever instead
of being reaped. The leaked sessions accumulate until they exhaust the guest identity's kernel keyring quota (`kernel.keys.maxkeys`, default 200), and then container creation and other keyring operations for that identity fail (cassini-wzp6). Copy
this block verbatim; do not drop these lines to save space.

## 7. Verify end to end

```
DOCKER_HOST=ssh://worker-a-vm docker version      # reaches the guest daemon
REMOTE_TEST_HOST=worker-a-vm cassini host          # prints worker-a-vm
REMOTE_TEST_HOST=worker-a-vm saci test unit -k ... # real sync + build + run
```

No cassini code changes are needed for this — `runtime.host()` already
reads `REMOTE_TEST_HOST` as the single source of truth
(`tests/test_one_host_definition.py` guards exactly this). Don't add a
second box-selection mechanism inside cassini; that's the duplication this
codebase has been actively collapsing.

## 8. Concurrency cap — tune, don't guess

`/srv/sa-runs/.slots/.cap` on the guest caps how many runs the supervisor
lets execute concurrently. worker-vm's value of 5 (on 16 vCPU) came from
*measured* contention data (raised to 4, saw 20-23.5min vs ~14.5min solo on
the same test count, dropped back) — not a formula. Start conservative on
a new box, measure the same way, and record the measurement in this repo
(or via `bd remember`) so the next person doesn't re-derive it from
scratch.

## 9. A default (no `-n`) `cassini test` slice is NOT a fair comparison across boxes

`cassini test <suite>`'s default is serial — no `-n` — by design
(`lifecycle.py`'s `slice_command()` docstring; measured on worker-vm,
where narrowing usually beats xdist's worker-spinup cost). That default is a
single-core-CLOCK-SPEED benchmark, not a core-count one, so it does not rank
boxes the way their core counts would suggest.

Measured (cassini-1eu), same worktree, same `unit` suite:

```
worker-vm  (i9-12900K, 16C/24T)   cassini test unit          230.96s
worker-a-vm  (EPYC 7401P, 40 vCPU)  cassini test unit          490.73s   -- 2.1x SLOWER, serial default
worker-a-vm  (EPYC 7401P, 40 vCPU)  cassini test unit -n 16    ~109s     -- 2.1x FASTER than worker-vm once parallel
```

worker-a-vm's far higher core count only pays off once the workload is
actually parallel: `cassini run`'s multi-suite `tox -p`, or a slice with an
explicit `-n` (`REMOTE_TEST_HOST=worker-a-vm cassini test unit -n 16`). Its
much lower per-core clock (Zen 1, ~2.0GHz base) makes the serial default
markedly worse than worker-vm for the same suite. If you're routing an
agent's default dev-loop `cassini test <suite>` (no explicit `-n`) at
worker-a-vm specifically, tell it to add `-n 16` — cassini's own default
intentionally stays serial (right call for worker-vm and for narrow
`-k`/single-file slices on either box; see step 7's note against
box-selection logic inside cassini itself), so this is caller-side routing
guidance, not something to fix in the tool.

## 10. Update the docs

- Add the new box's live specs (`virsh dominfo`, `virsh dumpxml` excerpts)
  to the table below — this is what makes "the third time" faster.
- Test that a guest kernel panic stays inside the VM. Nobody has tested this
  yet, and it is the one property the VM layout exists for.
- If DNS (`b.example.example.invalid` etc.) gets wired up for real, note it here too —
  this checklist intentionally does not touch Route53/DNS itself.

## Boxes

The following boxes run cassini workloads. Verify each value with
`virsh dominfo` before relying on it:

| VM | Host | vCPU | RAM | Disk | Notes |
|---|---|---|---|---|---|
| worker-vm | controller-host | 16 | 88 GB | 300 GB | Concurrency cap 5 (step 8). |
| worker-a-vm | example-b | not recorded | 196 GB | not recorded | At most two stack runs at once, box-wide. |
