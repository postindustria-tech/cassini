# Fleet runbook

This runbook is for the operator of the cassini fleet: the person who sets up
its accounts, writes its configuration, runs its controller on example, and
cleans up after it. It covers every `cassini fleet` command and
`scripts/fleet-cron.sh`. For how the fleet decides, see the
[fleet design](architecture/fleet.md).

A command that acts on more than the one target it names is a dry run
unless you pass `--apply`: `reconcile`, `reap`, `up`, and `bake`. Run it without
`--apply` first, read its plan, and then run it again with `--apply`.
`cassini fleet kill` names its target and acts.

## Before you begin

You need the following accounts, credentials, and tools. None of them goes into
the configuration file itself: the file names a path or a profile, and only the
command that needs a credential reads it.

### Accounts

- A Hetzner Cloud project that holds only the fleet. Every fleet server carries
  the project's API token for its idle guard, so the token must be unable to
  reach anything else.
- The AWS account 123456789012, region `eu-central-1`, with a default VPC that
  has a default subnet in each zone your pools list.
- A Tailscale tailnet that example and your own devices are on.

### AWS profile and IAM

The fleet's AWS permissions come from pi-terraform merge request !5, branch
`cassini-fleet` (cassini-9rx5.31). It holds two roots; apply
`aws-cassini-fleet` first, then `aws-iam`:

- `aws-cassini-fleet` creates the `cassini-fleet-server` instance role and its
  instance profile, which every server launches with, and the ECR repositories
  `cassini-fleet/stack` and `cassini-fleet/salesagent-cache`.
- `aws-iam` gives the `cassini-fleet` IAM user the `cassini_fleet_ec2` policy,
  which lets it pass only that role to EC2, and the `cassini_fleet_ecr` policy.

The policy refuses any create without the `Project=cassini-fleet` tag and
lets the user change only resources that carry it. `cassini/fleet/aws.py`
writes `Project` and `Owner` on every resource. This repository's
`scripts/aws-fleet-iam.sh` creates a similar user with the lowercase tag keys
`project` and `owner`; the fleet uses the pi-terraform user.

To set up the profile, do the following:

1. On each machine that runs `cassini fleet` or `cassini run` against an AWS
   pool, store the `cassini-fleet` user's access key as the AWS profile
   `cassini-fleet`, with `eu-central-1` as its region:

   ```bash
   aws configure --profile cassini-fleet
   ```

2. Check that the profile reaches the right account:

   ```bash
   aws sts get-caller-identity --profile cassini-fleet
   ```

   The `Account` field is `123456789012`.

### Tailscale auth key

In the Tailscale admin console, generate an auth key with these settings:
reusable, ephemeral, pre-approved, and tagged `tag:cassini-fleet`. An ephemeral
node leaves the tailnet on its own once its server is deleted. The tailnet's
access policy must let example and your devices reach `tag:cassini-fleet` on
port 22 (cassini-9rx5.11).

Save the key in a file that only you can read, and name that file in each
pool's `tailscale_authkey_file`:

```bash
install -m 600 /dev/null ~/.config/cassini/tailscale-fleet-authkey
"${EDITOR:-vi}" ~/.config/cassini/tailscale-fleet-authkey
```

The file holds one line with the key and nothing else. An auth key expires, 90
days at most, so renew the file before then. A server created with an expired
key never joins the tailnet, and the provisioning timeout deletes it.

### Hetzner token and firewall

In the fleet's Hetzner project, do the following:

1. Create an API token with read and write access. Save it in a file that only
   you can read, and name that file in the Hetzner pool's `token_file`:

   ```bash
   install -m 600 /dev/null ~/.config/cassini/hcloud-fleet-token
   "${EDITOR:-vi}" ~/.config/cassini/hcloud-fleet-token
   ```

2. Create a firewall that allows no inbound TCP and allows inbound UDP on port
   41641 only, for Tailscale's direct connections. Name it in the pool's
   `firewalls`. The fleet attaches it to every server it creates, but it does
   not create it.

### SSH key

The fleet logs in with a key of its own, never a personal one. Create it at the
default path, `~/.ssh/cassini-fleet`:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/cassini-fleet -C cassini-fleet
```

Each server's cloud-init authorizes every key in `~/.ssh/cassini-fleet.pub` for
the user `sacirunner`. To use another key, set the pool's `identity_file`; its
`.pub` file must sit beside it.

### The controller machine

The dedicated `cassini-controller` libvirt guest on controller-host is sized at
2 vCPUs, 4 GiB RAM and a 25 GiB disk. It runs as `cassini`, with no Dolt
service or test workloads. The former root controller on example was removed
after a verified VM backup and restore; only the guest runs the controller.
As the user whose crontab runs the controller, make sure of the following:

- `cassini`, `flock`, `git`, and `bash` are on `PATH`.
- The configuration file, the key files, and the AWS profile from this section
  are in place.
- Each pool's `archive_root` exists, is writable, and has room for the results
  of every server it deletes.

The guest's top-level `archive_keep_runs = 50` replaces archive age expiry:
reconcile retains the newest 50 completed run identities across all configured
archive roots, pools and projects. Successful and failed runs count alike;
duplicate server copies count once. This counts runs, not server directories.
Run-scoped reports/logs and manifests outside that set are removed under the
same locks used by archive copy and recovery. Shared reports needed by a kept
run remain. Copies/readers in progress defer cleanup, and unfinished runs and
live-server copies are protected. Historical order uses preserved manifest
timestamps and explicit displacement links. Provider fallback disk snapshots
keep their independent `snapshot_retention_days` policy.

The guest uses a scoped SSM reader restricted to the four Cassini parameters,
with requests restricted to controller-host's public source IP. It has no copy of the
host administrator's AWS or SSH credentials. Host and guest firewall assets
live in `scripts/controller-vm/`; the guest permits administrator SSH from the
owner's Mac, fleet SSH to fleet-tagged pool hostnames, and no access to Dolt, the
Mac, hypervisor management or other private networks. Worker egress addresses
refresh every 15 seconds. This does not yet expose a colleague submission API.
Private Cassini source access for image baking uses the repository's existing
read-only GitHub deploy key; it grants no access to other repositories or hosts.

The migration build is identified as `0.2.2+controller.1`: release v0.2.2 plus
the optional count-retention feature. Clients may remain on v0.2.2; their
standalone SSH archive/journal readers are compatible. Set their endpoint to
`controller_host = "cassini-controller"`, using a local SSH alias for the guest.
Reinstall cron after moving binaries, since the schedule contains absolute
paths. Restore the VM backup if recovery is needed; do not install a second
controller schedule on the physical host.

### Controller VM backup and restore

The host's existing encrypted restic repository,
`s3:s3.amazonaws.com/example-restic`, backs up the controller alongside Caddy,
Authelia and the other services. `/root/services/restic/backup.sh` runs at
03:00 in the host's timezone. Its `pre-backup.sh` invokes
`cassini-controller-backup.py` to stage a consistent full VM disk under
`/tmp/restic-dumps/cassini-controller/`, which is already in the backup paths.
The helper uses libvirt's push backup, briefly freezes/thaws the filesystem,
and leaves an independent thaw watchdog running if the thaw response fails.
Incomplete staging directories are excluded. The completed directory also
contains domain/network XML, the seed ISO, hypervisor firewall definitions,
a manifest and SHA256 checksums. No host administrator credentials are copied
into the VM image. Restic supplies encryption and its existing retention of
7 daily, 4 weekly, 12 monthly and 3 annual backups. Backup history is separate
from the active result store's latest-50-runs policy.

Install the hook using `scripts/controller-vm/install-backup-hook.py --apply`
on the hypervisor; it preserves the original scripts and does not change the
repository, credentials or retention. The first verified restic snapshot is
`689987a52116415ab29e7bb57309e2ca64b2736e589bb40fbf9e886666bdb0e9`.
Restore with the existing restic environment and `restic restore SNAPSHOT
--target NEW_EMPTY_DIRECTORY --verify`, then check the restored `SHA256SUMS`
and run `qemu-img check` on the disk. Update disk paths in domain XML before
restoring on another host. A verification boot must use a different libvirt
domain name and **no network interface**, so the restored controller cannot
reconcile the live fleet or reuse the live Tailscale identity online. The
first restore boot verified 50 completed run identities, the full journal and
a retained `e2e.xml`; the temporary verification VM was then removed.

### Hypervisor disk pressure and controller availability

The hypervisor samples the controller's libvirt state and writable disk once
per minute. It follows the active file-backed disk in libvirt and measures bytes
available to nonroot processes, excluding the filesystem's root reserve. The
host Netdata Agent sends the alerts through its existing `sysadmin` notification
route, which operates while the guest is paused. The space alarm warns below
100 GiB and goes critical below 25 GiB, including zero. A pause or other
nonrunning state is critical. The VM alarm distinguishes an active I/O-error
pause from other pauses. An unreadable or stale sample also raises a critical
probe alarm. Check the probe alarm when the dashboard shows `-1` for available
bytes or VM state, which means that measurement is unknown. A firing space or
VM alarm retains its severity until the next valid measurement.

On the hypervisor, set `CONTROLLER_DOMAIN` and `CONTROLLER_DISK_TARGET` in the
root-owned `/etc/cassini-controller/host-health.env`. Use the domain and writable
root disk target from `virsh --readonly --connect qemu:///system domblklist
DOMAIN --details`. The Netdata user reads the status under
`/run/cassini-controller-health/` and needs no libvirt permissions.

From the reviewed checkout, install the sampler and timer. Adjust the two
Netdata paths for the host's Agent installation.

```sh
ops=scripts/controller-vm
netdata_config=/etc/netdata
netdata_plugins=/usr/libexec/netdata/plugins.d
install -m 0755 "$ops/host-health.py" /usr/local/sbin/cassini-controller-host-health
install -m 0644 "$ops/host-health.service" /etc/systemd/system/cassini-controller-host-health.service
install -m 0644 "$ops/host-health.timer" /etc/systemd/system/cassini-controller-host-health.timer
install -m 0755 "$ops/cassini-controller.plugin" "$netdata_plugins/cassini-controller.plugin"
install -m 0644 "$ops/host-health.conf" "$netdata_config/health.d/cassini-controller.conf"
systemctl daemon-reload
systemctl start cassini-controller-host-health.service
systemctl enable --now cassini-controller-host-health.timer
netdatacli reload-health
```

If new external plugins are disabled, set `cassini-controller = yes` in the
Agent's `[plugins]` configuration and apply it through the host's usual Netdata
service procedure. Check the sampler journal and status file for positive
`available_bytes` and `vm_state` of zero. Confirm that the two
`cassini_controller` charts and the three alarms appear in Netdata, and that
the existing `sysadmin` notification route reaches the operator. Test alert
and recovery transitions with synthetic measurements in an isolated Agent.

For a pressure alert, locate the writable disk's filesystem and check its
space as seen by nonroot services. For a VM I/O alert, check `virsh domstate
DOMAIN --reason`, `virsh domblkerror DOMAIN`, and the QEMU log. Restore sufficient
headroom on the backing filesystem before any manual resume. The monitor only
observes the VM.

### Hypervisor uv cache maintenance

Enable the daily prune timer only for the owner of the dedicated dependency
cache at `~/.cache/uv`. Verify that the owner's jobs use this cache and that
their environments live elsewhere and use copy, hardlink, or clone mode.
Cached project environments and symlink-linked environments can depend on
cache entries after an installer exits. The helper requires a canonical,
owner-owned uv cache and refuses unknown top-level contents, including
centralized environment buckets. It invokes only the supported offline
`uv cache prune` under the cache owner's account and keeps uv's in-use lock.
The timer bounds the time that prunable entries accumulate. The space alarms
cover continued growth from retained entries or other disk usage.

Install the files on the hypervisor with the cache owner, passwd home and uv
executable selected locally.

```sh
ops=scripts/controller-vm
install -m 0755 "$ops/cache-prune.py" /usr/local/sbin/cassini-controller-cache-prune
install -m 0644 "$ops/cache-prune@.service" /etc/systemd/system/cassini-controller-cache-prune@.service
install -m 0644 "$ops/cache-prune@.timer" /etc/systemd/system/cassini-controller-cache-prune@.timer
```

Set `UV_EXECUTABLE=/absolute/path/to/uv` in the root-owned
`/etc/cassini-controller/cache-prune-OWNER.env`. For the selected instance
`cassini-controller-cache-prune@OWNER.service`, install a systemd drop-in with
the owner's full cache path. The unit keeps the rest of the filesystem
read-only and runs offline.

```ini
[Service]
ReadWritePaths=/absolute/owner/home/.cache/uv
```

Reload systemd, then start the service once during a quiet period. Check
`journalctl -u cassini-controller-cache-prune@OWNER.service` for uv's result
and enable `cassini-controller-cache-prune@OWNER.timer` after verification.
The default window starts at 05:00 in the host's timezone with up to 15 minutes
of jitter. Choose a quiet window on the hypervisor. If uv holds the cache lock
past the unit's timeout, inspect the journal and retry in a quiet window with
the same guarded service. Use the existing host capacity alarm to verify
available space after maintenance.

### Shared Cassini access

`scripts/controller-vm/tailscale-policy.json` is the tailnet policy
for the owner and the Cassini team. It preserves the owner's network access and the
default own-device SSH check rule. The Cassini group can reach TCP 22 on
`tag:cassini-controller` and `tag:cassini-fleet`; only the owner can assign
those tags. The controller can reach workers on TCP 22. Colleagues share the
same Cassini permissions; future initiator metadata is for billing only.

Apply the policy through the Tailscale admin console, replacing the default
allow-all grant rather than adding these grants alongside it. Preserve any
unrelated existing policy sections. The included denial tests protect the
owner's Mac, physical host and Dolt service. The console must accept the
policy before the controller is tagged and shared SSH is enabled.

Fleet admission must use a reusable, ephemeral, pre-approved key bound only to
`tag:cassini-fleet`. Revoke the previous untagged key as well as replacing
the SSM value: old parameter versions and baked images can contain it.
Do not open shared controller access while its admission key can enroll
machines under the owner's personal identity. Validate the new key with two
temporary enrollments: each must receive only `tag:cassini-fleet` and disappear
after logout. A controller-to-worker TCP 22 probe must succeed, while probes
from the worker to the Mac, Dolt and physical host must fail. Confirm the old
key is actually rejected; saving a new value in SSM does not revoke it.

The guest's `worker-network.py` requires both the fleet tag and a configured
worker/builder hostname. An exact `[[machine]].name` also admits a permanent
worker, including when there are no pools. Prefixes and SSH aliases do not
authorize another peer. Only Tailscale IPv4/IPv6 addresses enter the worker
sets; physical/private addresses and malformed peer identities are excluded.
Matching the controller's user ID is insufficient: service identities must
not inherit trust through a shared or changed ID. The physical-host deny
rules remain in effect.

Permanent workers can use the existing controller-to-fleet Tailscale SSH rule
as `sacirunner`; this does not require persisting a fleet SSH private key or
changing the worker's conventional administrator SSH authorization. Pin their
advertised public SSH host keys from the authenticated peer map. Preserve
private Tailscale state and verify identity and host keys after restarting
the daemon. Ephemeral admission is not permanent enrollment: after extended
offline removal, a node needs reauthentication and can receive a different
IP. A permanent worker using that key needs a private reusable-key bootstrap
and authenticated address/key refresh, with key expiry reported as a failure.
Do not treat one online probe as proof that unattended recovery works.

After key rotation and the network checks, enable Tailscale SSH with
`sudo tailscale set --ssh=true`. Members of the Cassini group then log in as
`cassini`, using `tailscale ssh cassini@cassini-controller`. The policy permits
this shared Unix account; it has administrative access inside the isolated VM.
Tailscale SSH publishes a different host key from OpenSSH. For existing
OpenSSH client aliases, pin the advertised public host key from the local
Tailscale client's authenticated peer map in a dedicated known-hosts file
before using archive recovery again. Keep the existing administrator key for
the conventional SSH recovery path. Server access alone does not provide a
local `cassini run` submission interface.

### Reading results and reclaim history from another machine

The controller's archive and journal stay available after a workload server
has disappeared. On a client that should retrieve those records, add this
at the top level of its fleet configuration, before any `[[machine]]` or
`[[pool]]` table:

```toml
controller_host = "cassini-controller"
```

For one shell or command, `CASSINI_FLEET_CONTROLLER=cassini@cassini-controller` overrides
that setting. There is no default controller endpoint. This does not change
`REMOTE_TEST_HOST`, which addresses a workload server.

The client uses the operator's SSH configuration and key for this endpoint;
check access with `ssh -o BatchMode=yes -o ConnectTimeout=10 root@example.example.invalid true`.
Controller retrieval reads archived results and journal records without
changing controller configuration or starting, stopping, or deleting a
server. It requires Python 3 on the controller, not an identical cassini
installation. Each request is noninteractive and has a total timeout as
well as a connection timeout. An unreachable controller leaves the run's
state unknown; it is not evidence that the run never existed.

### Docker client on the controller

Fleet health probes verify the worker's Docker daemon using the controller's
Docker client. The controller needs the `docker` executable on its scheduler
PATH, even though it runs no Docker daemon itself. A missing client can make
every worker appear unreachable and prevent the controller from reclaiming
idle instances.

Fresh VM provisioning runs
`scripts/controller-vm/install-docker-cli.py`. For an existing Ubuntu controller,
run that script with `sudo python3` on the guest. It verifies the Ubuntu package
digest and installs only the client executable, preserving an existing client.
It does not install or start Docker services. Verify with `docker --version`
and `cassini fleet status` as the scheduler's `cassini` user.

### Secrets in AWS SSM on the controller

The controller keeps its secrets in AWS SSM Parameter Store, never in files,
for every provider's pool. Each credential setting names its parameter as
`ssm:<parameter name>`, and `cassini` reads it itself (cassini-2i57.5):

```toml
secrets_region = "us-east-1"   # required once a value reads ssm:; no default
# secrets_profile = "default"  # optional; absent, boto3's default credentials

[[pool]]
name = "burst"
token_file = "ssm:/example/cassini-fleet/hcloud-token"
tailscale_authkey_file = "ssm:/example/cassini-fleet/tailscale-authkey"
identity_file = "ssm:/example/cassini-fleet/ssh-private-key"
# ... the rest of the pool
```

The profile and region are the secrets' own. An AWS pool's `profile` (the
`cassini-fleet` profile, through `credential_process`) is unrelated and does
not change. The identity reading the parameters needs `ssm:GetParameter` on
them, and `kms:Decrypt` on the key of each SecureString.

How `cassini` handles them:

- A command reads each `ssm:` parameter once, when it first uses it, and
  holds the value in memory: the token when it lists the pool, the ssh key
  before it reads a server or creates one, and the auth key when it creates
  a server. `fleet status`, `kill` and `reconcile` create nothing, so they
  never read the auth key. The token and the auth key are written nowhere.
- ssh needs its key in a file, so the identity goes to
  `/dev/shm/cassini-fleet-<uid>/`, the directory 0700 and the key 0600, with
  the `.pub` every new server authorizes beside it. Without `/dev/shm`, or
  when that directory is a link, a file, another user's, or cannot be made,
  the key goes to `$XDG_RUNTIME_DIR/cassini-fleet-<uid>/` instead. Cron sets
  no `$XDG_RUNTIME_DIR`, so cron needs `/dev/shm`. The key is rewritten only
  when the parameter changes, and stays after the command exits, because
  cron's reconcile and a run share the ssh file that names it. A reboot
  clears it, and the next command that reads a server writes it again.
- A parameter that cannot be read stops the command that uses it with exit 2
  and names the parameter and the AWS error, never a value; the cron log
  shows `== exit 2`. A token file that cannot be read stays that pool's
  error, and the rest of the fleet is still read.
- The ssh key is the exception. When AWS refuses or cannot answer the read
  of its parameter, and an earlier command left the key in RAM, the command
  reads the servers with that key. It prints one line on stderr that names
  the parameter, the AWS error and the key file, and the cron log shows
  that line. The command still exits 2 when no key is in RAM, when SSM
  returns the parameter empty, or when the key file is a link, readable by
  others, or empty.
- A key rotated in SSM replaces the RAM file at the next command that reads
  the parameter. If SSM cannot be read before then, servers that authorize
  only the new key reject the old one and read unreachable. A look in which
  every machine reads incomplete deletes nothing. A server that reads
  unreachable while others read complete is deleted after its unreachable
  timeout, as any unreachable server is.
- Any prefix but `ssm:` is refused by the key that holds it. A file whose path
  starts with a word and a colon is written `./word:...`.

To check the controller after a change, run `cassini fleet status` as the
cron user. When it lists a server, `ls -l /dev/shm/cassini-fleet-$(id -u)/`
then lists the key and its `.pub`, and nothing else. With no server to read,
the key is not read, and the directory may be empty.

The retired physical-host controller and its credential wrapper have been
removed. The VM's installed `cassini` reads the `ssm:` references directly;
its cron points at `/home/cassini/cassini-fleet/.venv/bin/cassini`.

## Set up Cassini for the team

Your operator supplies your already-provisioned credentials and these files
in one folder:
[setup-cassini.py](examples/setup-cassini.py),
[team-fleet.toml](examples/team-fleet.toml), and the private
`cassini.credentials` file for your identity.

Use a machine with `uv`, Python 3, AWS CLI v2, a Docker client and GitHub SSH
access. Sign into Tailscale with the invited account. Keep the existing
`worker-a-vm` SSH alias and Unix login; if the alias differs, edit `ssh_alias`
in the supplied `team-fleet.toml` before setup.

From the supplied folder, run once:

```bash
python3 setup-cassini.py
cassini fleet status
```

Once status lists the fleet without pool or SSH errors, run from the project
checkout:

```bash
unset REMOTE_TEST_HOST
cassini run
```

After setup, the everyday command is `cassini run` from the project checkout.

### How the team setup works

The setup script installs the latest stable `vMAJOR.MINOR.PATCH` tag from
Cassini's Git repository using `uv`; it resolves tags each time, so the next
release needs no instruction changes. Prerelease tags are skipped. To print
the exact generated install command, use `python3 setup-cassini.py --install-command`.

It also installs the supplied reader credentials, fleet configuration,
worker SSH key and SSH configuration, including the controller's existing
public host-key pins. It checks both AWS identities against
company account `123456789012` before installing the settings. Other AWS
profiles and the permanent worker's SSH login are preserved; replaced files
have private `.pre-cassini-*` backups beside them. Running setup again refreshes
the worker SSH key after a rotation.

The `cassini-secrets` profile is your IAM reader. It reads the four
existing parameters in `us-east-1`: fleet AWS credentials, Hetzner token,
worker SSH key and Tailscale admission key. The `cassini-fleet` profile obtains
the shared AWS worker credentials through that reader and uses `eu-central-1`.
Cassini selects the profiles automatically. The two profiles represent two
sets of permissions used by the same person.

Tokens remain `ssm:` references in `fleet.toml`; the worker SSH key is installed
as a private local file. The fleet configuration preserves placement order:
permanent worker, AWS spot, AWS on-demand, Hetzner. Reconcile and bake cron jobs
remain on the controller.

IAM and SSM provisioning are operator work maintained in `pi-terraform`.
The operator creates each person's reader and privately supplies their file
before they follow these setup steps.
Project-specific SSM namespaces remain future work in `cassini-9aqz.4`.

## Write the configuration file

To configure the fleet, do the following:

1. Write `~/.config/cassini/fleet.toml`. The
   [fleet design's configuration section](architecture/fleet.md#configuration) lists
   every key and gives an example with one Hetzner pool and one AWS pool. To
   use another path, set `CASSINI_FLEET_CONFIG`.
2. Check the file:

   ```bash
   cassini fleet status
   ```

   An invalid file prints `invalid fleet configuration:` and the reason, and
   the command exits 2. A pool whose provider cannot be listed prints
   `pool <name>: not listed:` and the error.
3. If the command prints that `~/.ssh/config` does not include the fleet's ssh
   configuration, add the `Include` line it prints to `~/.ssh/config`, above
   the first `Host` block. Every fleet command rewrites
   `~/.ssh/cassini-fleet.conf`, and servers are reachable as `fleet-<name>`
   only through it.
4. Bake each pool's image before its first server; see
   [Bake an image](#bake-an-image). A pool whose `image` names a bake's
   description cannot create a server until that image exists. To boot stock
   Ubuntu 24.04 on an AWS pool instead, set its `image` to
   `/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id`.
   The bake refuses such a pool, so change `image` back before you bake.

## Commands

The following table lists every command, what it does, and when to run it:

| Command | What it does | When to run it |
|---|---|---|
| `cassini fleet status [--json]` | Lists every machine, its state, live runs, free slots, load, and memory, and every disk snapshot | To see the fleet, and after you edit the configuration |
| `cassini fleet reconcile [--apply] [--json]` | Stamps the clocks, deletes idle and unreachable servers, retires old snapshots, and sweeps leftover builders | Cron runs it every two minutes; run it by hand to see what it decides |
| `cassini fleet up [--count N] [--apply] [--json]` | Creates servers, pool by pool in order | Ahead of a planned burst |
| `cassini fleet kill NAME [--force] [--no-archive] [--json]` | Copies one server's results to the archive, then deletes it | To remove one server at once |
| `cassini fleet bake [--pool NAME] [--if-changed] [--apply] [--json]` | Bakes a pool's image with salesagent main pre-built, as salesagent's profile declares it | To bake by hand; cron's rebake runs the same command |
| `scripts/fleet-cron.sh install [--pool NAME]... [--apply]` | Writes the reconcile and rebake lines into your crontab | Once, on example |
| `scripts/fleet-cron.sh remove [--apply]` | Takes those lines out again | To stop the controller |
| `scripts/fleet-cron.sh rebake [--if-changed] [--pool NAME]... [--apply]` | Runs `cassini fleet bake` once for each pool | What the rebake lines run |
| `cassini run [--fleet-wait N]` | Places a full run on the fleet, creating a server when nothing has room | For every full run |

Every `cassini fleet` command, and `cassini run` when it places a run on the
fleet, exits by the same table, which `cassini fleet --help` prints too:

| Exit | Meaning |
|---|---|
| 0 | Done, or a dry run planned it. `cassini fleet status` reports and exits 0 |
| 1 | A mutation the command applied failed: the provider refused or failed a call, a copy did not complete, or a server was deleted without its results. Also a listing the command needed failed, a write is stuck past its deadline, or `reconcile` could not read or write the journal |
| 2 | The command refused what it was asked, or no fleet is configured, or the configuration is invalid. `kill` refuses a server its policy or the delete gate keeps, and the outcome's `reason` says which keep (docs/architecture/fleet-state.md, "What a command reports"); `bake` refuses when no profile declares `[tool.cassini.bake]`, or when the one it reads is malformed; `reconcile` refuses to delete when every machine reads incomplete, because the controller itself is then suspect; `up` refuses a configuration with no `[[pool]]`; `cassini run` refuses an unreadable launch host and a `--fleet-wait` that ran out |
| 75 | Nothing was done; the same command may succeed later. Cron's lock was held, or a run's server was reclaimed |

A command that both failed and refused exits 1. Cron only logs the code.
`kill` and `up` warn of a journal they could not write and still exit by
their outcome: the server's label carries their intent, which the
controller's next look reads.

### Check the fleet

```bash
cassini fleet status
cassini fleet status --json
```

The table shows each machine's kind, pool, state, runs, free slots, load, and
available memory, with the probe's error in the last column. A state is one of
`provisioning`, `ready`, `idle`, `full`, or `unreachable`. The JSON adds each
machine's phase, capacity, open intent, last transition and anomaly, the
provider's record of its server (`server_id`, `provider_status`, its labels),
its `busy_at` and `seen_at` clocks, and reconcile's verdict on it with its due
time (`verdict.due_at`). Below the table, one line per idle server says when it
goes and why then.

Every fleet command's JSON gives a key one type and one meaning: `pools` is the
list of pool records, each with its listing's `error`; `pool` is a pool's name;
a server's id is `server_id`; and every row the command could act on has
`outcome`, an object `{code, reason, why}`, or null when nothing was done. Keys
are only ever added from here on, so scripts can rely on them.

### See and apply the controller's decisions

```bash
cassini fleet reconcile
cassini fleet reconcile --apply
```

The dry run prints each machine with its state, the action, and the reason,
including when an idle server is deleted unless a run starts. An idle server
goes its idle timeout after its last run ended: the `idle_timeout_minutes` that
run's project profile set, else the pool's, 30 minutes by default. An AWS
server goes then. A Hetzner server bills every started hour, so it stays to the
last 8 minutes of its paid hour, as `kept to the end of its paid hour at ...`
(the rule `paid-hour`), and is deleted inside them. With `--apply`,
the command carries out the decisions. It exits 1 when a mutation failed or a
server was deleted without its results, and 2 when every machine read
incomplete: the controller itself is then suspect, and nothing is deleted on an
incomplete reading. Cron runs the applied form and only logs the code; run it
by hand to act sooner, for example after a burst.

### Create servers ahead of a burst

```bash
cassini fleet up --count 2
cassini fleet up --count 2 --apply
```

Without `--count`, the command creates one server only when no machine has a
free run slot. Servers already provisioning count toward the request. A pool
creates up to its `max_servers`, and the rest of the request moves to the next
pool when a pool refuses. `cassini run` grows the fleet itself, so you need
`fleet up` only to have servers ready before a burst starts.

### Delete one server

```bash
cassini fleet kill burst-1764000000
```

The command copies the server's `/srv/sa-runs` and `/srv/sa-tests` to its
pool's `archive_root`, reads the server again, and deletes it. It refuses the
following, and says why:

- A permanent machine, or a server without the `cassini.fleet=ephemeral`
  label, always.
- A server with a live run, or one that gave no complete reading. Pass
  `--force` to delete it anyway.
- A server whose copy does not complete, even with `--force`. Pass `--force
  --no-archive` to delete it without a copy.

Use the name `cassini fleet status` shows. Server names are `<pool>-<n>`, where
`n` is at least the Unix time the name was handed out.

### Bake an image

`cassini fleet bake` pre-builds what salesagent's profile declares in
`[tool.cassini.bake]` (`cassini/profiles/salesagent.toml`, shipped with
cassini): the head of `main` of `https://github.com/prebid/salesagent.git`,
built by the profile's build steps. It reads that head and the digest of the
profile's build inputs itself, from a trees-only mirror under
`~/.cache/cassini/fleet-bake/`; `$CASSINI_PROFILE` names another profile.
Cron's rebake runs the same command, so a bake by hand decides as the cron
tick does:

1. See the plan:

   ```bash
   cassini fleet bake --pool spot
   ```

   It prints the salesagent commit and its inputs digest, the builder, the
   images it pulls, which old images the bake deletes, and any stale
   builders. With `--if-changed` it says whether the bake would run.

2. Bake, under the cron rebake's own lock, so an hourly tick does not start a
   second bake beside yours:

   ```bash
   flock -n ~/.local/state/cassini/fleet-bake.lock \
     cassini fleet bake --pool spot --apply
   ```

   Without `--pool`, it bakes the first Hetzner pool, or the first pool when
   there is none.

The bake pre-builds the supervisor image too (cassini-2i57.19): it resolves
the checkout of cassini's main from the same source cache a launch's own
fingerprint check reads (`~/.cache/cassini`, refreshed from the private
repository by this machine's credentials), copies it aside, and ships it to
the builder over rsync, building `cassini-supervisor` on the builder's
rootless daemon over ssh — the builder's guest fetches nothing and holds no
credential — with the same Dockerfile, stamping argument and tag a first
run's launch passes. The builder's own step waits up to an hour for the
image and refuses one whose `cassini.src-fingerprint` label is not the
fingerprint the bake resolved, so a snapshot can never serve a supervisor
from a source it does not name: a first run whose client's main is the
baked one builds nothing, which is what saves the 78–96 s a fresh server
otherwise spends building it. If the source cannot be read, the tree cannot
reach the builder, the image does not build, or the stamp does not match,
the bake fails with its why and the builder is deleted; nothing is
imaged.

A builder's SSH alias is kept in its own section of the generated fleet SSH
configuration until that exact server is confirmed deleted. Ordinary worker
status and reconcile refreshes preserve it. Waiting for the builder's rootless
daemon is limited to five minutes, or a shorter `--timeout-minutes` value;
this startup budget is separate from the longer image and snapshot waits.
An unresolved literal `fleet-…` alias, a host-key failure, or a refused daemon
identity fails immediately. A joining worker's MagicDNS name, a booting SSH
service and authentication before cloud-init installs the login key may be
retried within that startup budget.

The bake checks provider failures during startup and while waiting for
power-off. A failed builder goes straight to cleanup. A capacity refusal
allows the next hourly retry. A create request that times out may still
have created a billable server, so it counts as a failed attempt.

A failed bake that could have incurred builder charges leaves
`rebake-failed-<pool>-<inputs>` in `~/.local/state/cassini`. While it is
there, `--if-changed` bakes nothing for those inputs in that pool. A bake of
other inputs, or any bake without `--if-changed`, tries again, and a pool
that gets an image, or whose newest ready image holds its inputs, loses its
files. A failure before creation and a bake stopped by a signal or Ctrl-C
leave the attempt record alone. To retry before the weekly rebake, run the bake without
`--if-changed`.

A bake takes up to two waits of `--timeout-minutes` each, 75 minutes by
default and 300 at most: the builder's power-off, then the snapshot. It
deletes its builder on every exit path, keeps the pool's newest three ready
images, and deletes the older ones, any image the provider gave up writing,
and any image still being written 610 minutes after its creation (EC2's
`pending`, Hetzner's `creating`), which reconcile also deletes and reports
as stuck. An image in any other state that is neither ready nor failed,
such as a disabled AMI, is kept. A failing step never
powers the builder off, so the bake deletes the builder at the timeout and
makes no image. The builder uses the pool's `server_types`. `cassini fleet
bake --server-type` names another, but `rebake` passes none. A snapshot boots
only on a type with at least the builder's disk, so name the pool's smallest
type.

A Hetzner image boots with `spec_rstack_overflow=off` on its kernel command
line, and an AWS image keeps its base's (`docs/architecture/fleet.md`, "Kernel
command line"). The change moved no image label, so once a cassini with it
is installed, bake each Hetzner pool once without `--if-changed`, or wait for
the weekly rebake. To check a server booted from the new image:

```bash
ssh <server> 'cat /proc/cmdline /sys/devices/system/cpu/vulnerabilities/spec_rstack_overflow'
```

The command line holds `spec_rstack_overflow=off`, and the second line reads
`Vulnerable`. A server from an older image reads `Vulnerable: Safe RET,
no microcode`.

### Install the controller schedule in the VM

As `cassini` inside `cassini-controller`, do the following. Set `CASSINI_BIN`
to `/home/cassini/cassini-fleet/.venv/bin/cassini` when that binary is not
already on `PATH`:

1. See the lines and the changes to the crontab:

   ```bash
   scripts/fleet-cron.sh install --pool burst --pool spot
   ```

2. Write them:

   ```bash
   scripts/fleet-cron.sh install --pool burst --pool spot --apply
   ```

3. Follow the logs:

   ```bash
   tail -F ~/.local/state/cassini/fleet-reconcile.log ~/.local/state/cassini/fleet-bake.log
   ```

The rebake lines run `scripts/fleet-cron.sh rebake`, which runs `cassini fleet
bake` once for each `--pool` and decides nothing itself. Install the wheel and
copy `scripts/fleet-cron.sh` together: a `cassini` from before cassini-2i57.17
needs the script's old `--salesagent-commit` and `--salesagent-inputs`, and a
newer one refuses them. The lines changed with cassini-9rx5.24, which bounds
their logs, so after you copy a script from before it, run `install --apply`
once; the install replaces the old lines. The old script's mirror,
`~/.local/state/cassini/salesagent.git`, is no longer read and can be removed.

The install writes three lines:

- Reconcile with `--apply` every two minutes, under `flock -n`.
- A rebake every Sunday at 03:37, which picks up updated base images even when salesagent did not change.
- A rebake at minute 7 of every hour with `--if-changed`, which bakes only when
  salesagent main's build inputs differ from those of the pool's newest ready
  image.

Each `--pool` names a pool to rebake; without one, the rebake uses the bake's
default pool. The script resolves every binary's absolute path when it runs. If
cassini moves, run `install --apply` again. It leaves every other crontab line
alone. To take the lines out, run `scripts/fleet-cron.sh remove --apply`; the
logs and the locks stay.

Each tick appends `== <date>`, the command's output, and `== exit <n>` to its
log. Before it appends, a tick that finds its log past 10 MiB moves it to
`<log>.1`, replacing the one there, so each log and the one before it hold
about 20 MiB at most. Read older ticks in `fleet-reconcile.log.1` and
`fleet-bake.log.1`. Follow the logs with `tail -F`, which reopens a log by
name after a move; `tail -f` stops at the move.

### Run a full run on the fleet

With a configuration file in place and `REMOTE_TEST_HOST` unset, a bare
`cassini run` returns a request id before provisioning or syncing. Its local
preparation worker owns the same kernel lock and id until supervisor handoff.
A relaunch of that worktree attaches to the pending request. Poll
`cassini status --json ID`: preparation reads `running` with an explicit cause,
and a failed preparation reads `finished`, `provisioning_failed`, exit code 2.
The printed preparation log records placement, variables and handoff.
When nothing has room, the worker creates one server and waits for it:

```bash
cassini run --fleet-wait 3600
```

`--fleet-wait` is in seconds, 1,800 by default. With `--fleet-wait 0` the run
looks once and creates nothing. When the wait runs out, `cassini status ID`
reports preparation failure and exits 2; the initial detached command already
exited 0 after accepting preparation. `--nodetach` and the expectation flags
keep synchronous preparation and its refusal exit codes.
To cancel preparation, run `cassini kill ID` first. Once its worker has stopped,
use the printed `cassini fleet kill NAME --force --no-archive` command to remove
the provisioning server. A cancellation still cleaning up returns 75; retry
status before removing the server. To pin a host and skip placement, set
`REMOTE_TEST_HOST`. On a machine the configuration names, the pinned run
still takes one of its full-run slots, and is refused, exit 2, when they
are taken. A run on a server that AWS reclaimed reads `reclaimed` in
`cassini status`; nothing was graded, so run it again.

## Measure a machine type

A per-type entry in `cassini/profiles/salesagent.toml` holds the run variables
measured on one machine type. Only a measured value goes into an entry, and you
run every experiment as-is first, with the defaults cassini uses, before you
tune (bd memory `cassini-measure-as-is-before-tuning`).

To measure a type, do the following:

1. Write a separate configuration with one pool that lists only the type, and a
   separate ssh file, so the measurement leaves the main fleet alone:

   ```bash
   export CASSINI_FLEET_CONFIG=~/.config/cassini/fleet-measure.toml
   export CASSINI_FLEET_SSH_CONFIG=~/.ssh/cassini-fleet-measure.conf
   ```

   Give the pool its own `name`, such as `measure`, with `max_servers = 1` and
   `runs_per_server = 1`. Add the `Include` line the next command prints to
   `~/.ssh/config`. The example controller lists pools by name, so it never
   sees this server; its idle guard deletes it once it has been idle past the
   pool's idle timeout plus 30 minutes, and a client has pulled every run on
   it, or a day after its last run ended.
2. Create the server, and wait until `cassini fleet status` shows it `idle`:

   ```bash
   cassini fleet up --count 1 --apply
   ```

3. On the server, start a sampler that records memory, load, and disk every 15
   seconds:

   ```bash
   ssh fleet-<name> 'nohup sh -c "while :; do date -u +%s; free -g; cat /proc/loadavg; df -BG /; sleep 15; done" > ~/sampler.log 2>&1 &'
   ```

4. Run once as-is, with the host pinned. A pinned host gets no per-type entry,
   so the run uses cassini's defaults:

   ```bash
   REMOTE_TEST_HOST=fleet-<name> cassini run --nodetach
   ```

   This first run is cold: it builds every image, 13–14 minutes on every type
   measured.
5. Run again with the values you want to test exported. A variable you export
   wins over every default:

   ```bash
   REMOTE_TEST_HOST=fleet-<name> BDD_XDIST_N=24 E2E_WORKERS=10 cassini run --nodetach
   ```

6. Before you delete the server, collect and read its results: the sampler
   log, the kernel's OOM lines (`ssh fleet-<name> sudo journalctl -k | grep -i
   oom`), each suite's time from the run log, the failures against a baseline
   run of the same commit, and the build steps' times (cassini-9rx5 notes).
7. Delete the server. The kill copies its run directories to the pool's
   `archive_root` first:

   ```bash
   cassini fleet kill <name>
   ```

8. Add the entry to `cassini/profiles/salesagent.toml`. `measured` is
   required: say which bead, date, machine, and salesagent commit the figures
   come from:

   ```toml
   [tool.cassini.machine_types."m8a.12xlarge"]
   measured = "cassini-9rx5.8, 2026-11-23, salesagent eb57c0f569b5: this entry 900 s warm, peak 109.3 GB of 185; defaults 1551 s cold; no OOM"
   env = { BDD_XDIST_N = 24, E2E_WORKERS = 10 }
   ```

   An entry without `env` records that the defaults are the measured values
   there.
9. Add the type to a pool's `server_types` in the main configuration, in order
   of preference.
10. Install the changed cassini wherever `cassini run` runs. The next run that
    placement puts on a server of that type prints the entry's variables and
    its `measured` string in its banner.

A variable from a machine's or pool's `env` table in the fleet configuration
wins over the entry, and a variable you export wins over both.

## Find and remove leftovers

The fleet removes what it labels: reconcile deletes idle and unreachable
servers, retires old disk snapshots, and sweeps stale builders, and each bake
prunes its pool's old and failed images. The following table lists what can be
left behind, how to tell, and how to remove it:

| What | How to tell | How to remove it |
|---|---|---|
| A server stuck provisioning | `cassini fleet status` shows `provisioning` well past its creation, or `unreachable` with no `seen_at` | Cancel a pending launcher with `cassini kill ID` first, then `cassini fleet kill NAME --force --no-archive`. Reconcile also deletes a server past its provisioning timeout. |
| An unreachable server | `unreachable` with a `seen_at` in `cassini fleet status --json` | Reconcile deletes it once its unreachable timeout passes, after a copy or a disk snapshot. To delete it at once: `cassini fleet kill NAME --force`, and add `--no-archive` if the copy fails. |
| A server whose deletion is blocked | `<name>: deletion blocked:` in `fleet status` or `fleet reconcile` | Fix the reason, most often a missing or full `archive_root`. The failed copy is recorded in `<archive_root>/<name>-<id>/.archive-failed.json`. The next tick copies again. |
| A leftover builder | `fleet reconcile` prints `builder ... outlived any bake`, or the provider lists a server labelled `cassini.fleet=builder` | Reconcile with `--apply` deletes it once its `cassini.deadline` passes. The next bake of its pool does too. |
| A leftover image | The provider lists an image labelled `cassini.fleet=image` that is failed, or older than the pool's newest three | The next applied bake of its pool deletes it. |
| A disk snapshot | `fleet status` lists `snapshot ... of <server>` with its deletion time | Reconcile deletes it the pool's `snapshot_retention_days` after it was taken. |
| A server without fleet labels | It is in the provider's console but not in `fleet status` | The fleet never touches it. Delete it in the provider's console or CLI. |
| A stale ssh alias | `~/.ssh/cassini-fleet.conf` lists a deleted server | The next fleet command that lists servers rewrites the file. |

To list fleet resources on Hetzner, run the following commands with the fleet
project's context:

```bash
hcloud server list --selector cassini.fleet=builder
hcloud image list --type snapshot --selector cassini.fleet=image
```

To list them on AWS, run the following commands:

```bash
aws ec2 describe-instances --profile cassini-fleet \
  --filters Name=tag:cassini.fleet,Values=builder \
  Name=instance-state-name,Values=pending,running,stopping,stopped
aws ec2 describe-images --profile cassini-fleet --owners self \
  --filters Name=tag:cassini.fleet,Values=image
```

To delete one by hand, use `hcloud server delete`, `hcloud image delete`,
`aws ec2 terminate-instances`, or `aws ec2 deregister-image`. An AMI's EBS
snapshots outlive its deregistration, so delete them too with `aws ec2
delete-snapshot`. Never stop a server instead of deleting it: Hetzner bills a
stopped server, and AWS bills a stopped instance's volume.

## Messages and what they mean

### Warnings from cassini run

The following table lists the warnings `cassini run` prints while it places a
full run. It leaves out each line's `fleet :` prefix:

| Message | Meaning | What to do |
|---|---|---|
| `no machine has room for a full run — ...` | This look found no machine with a free slot and enough memory. The line names each machine's state, and each waiting line is stamped with the time (cassini-2i57.58). | Nothing; the run waits and looks again every minute, probing a server it created every few seconds between the looks and saying on each line why it is not ready. |
| `not created NAME in pool POOL (...): ...` | A pool refused a create, for lack of stock or another provider error. The request moves to the next pool. | If every look prints it for a pool, check that pool's credentials, quota, and image. |
| `no server was created — ...; trying again at the next look` | No pool created a server, and none is on its way. | Read the reason; it names each pool's server count and refusal. |
| `every pool is at max_servers — ...` or `no listed pool can grow — ...` | No pool has room for another server. The run waits for a run slot. | Raise a pool's `max_servers`, or wait. |
| `no server can be created: ...; waiting for a run slot` | No pool could be listed. | Check each pool's provider credentials and network access. |
| `NAME NN GB in all, needs 80: ... passed over and the next pool is tried` | A server this run created is too small for it, so its pool is passed over and the next pool is tried. | List larger types in that pool. |
| `creating no more servers for this run — ...` | Every pool made a server too small for the run. | List larger types. |
| `clocks not stamped on ...` or `clocks not stamped within 5s` | The run could not stamp the servers it read. The run goes ahead, and the controller times those servers by older clocks. | Nothing, unless it repeats; then check the provider. |
| `✗ this worktree's last full run went to '...'; the fleet cannot read it` | The machine of this worktree's last full run is unreadable, and that run may still be live. Nothing was launched. The command exits 2. | Run it again once `cassini fleet status` reads the machine, or set `REMOTE_TEST_HOST`. |
| `✗ no machine in the fleet had room for this full run within --fleet-wait Ns.` | The preparation wait ran out. Nothing was synced or launched; status reports provisioning failure and exits 2. A synchronous invocation exits 2 itself. The preparation log names any created server. | Retry, raise `--fleet-wait`, or set `REMOTE_TEST_HOST`. Remove an unused server explicitly or let its idle timeout expire. |
| `✗ <machine> refused this pinned full run a run slot: ...` | `REMOTE_TEST_HOST` pins the run to a fleet machine whose box refused it a slot: its full runs reach its `max_runs` (a pool's `runs_per_server`), every slot is taken, or a deletion fences it. Nothing was synced or launched, and the command exits 2. | Unset `REMOTE_TEST_HOST` so the fleet places the run, or wait for that machine's run to end. |
| `a pool can still grow (...), but --fleet-wait 0 does not wait for a new server` | `--fleet-wait 0` never creates a server. | Pass `--fleet-wait N`. |
| `invalid fleet configuration: ...` | The configuration file is invalid. Nothing was launched, and the command exits 2. | Fix the file, or set `REMOTE_TEST_HOST`. |
| `state : reclaimed — ...`, from `cassini status` | AWS took back the spot server with the run on it. It is not a test failure. | Run it again. |

### Messages from fleet commands

The following list explains what the fleet commands print about servers,
snapshots, builders, and images:

`<config> does not include the fleet's ssh configuration; add this line ...`
: `~/.ssh/config` lacks the `Include` line. Add the line the message prints.

`fleet ssh configuration not written: ...`
: The ssh file could not be written. The command's own work still stands.

`pool <name>: not listed: ...`
: The pool's provider could not be listed, so nothing is decided or created
  for it. The other pools are acted on.

`<name>: deletion blocked: ...`
: A deletion waits for its copy: the pool sets no `archive_root`, or the last
  copy failed.

`<name>: deleted once snapshot <id> of its disk is ready`
: The server is past its unreachable timeout, its copy failed, and its disk
  snapshot is being written.

`<name>: snapshot <id> of its disk failed; ... one fresh snapshot is taken, its only retry`
: The first snapshot failed; the next tick takes one more if the copy still
  fails.

`<name>: DELETED, results of ... NOT preserved`
: The copy, the snapshot, and its retry all failed, so reconcile deleted the
  server without its results, and the command exits 1.

`<name>: not deleted: read again before the delete, it reads ...`
: A run arrived during the copy, or the server's labels changed, so reconcile
  kept it.

`snapshot <id>: delete planned` or `delete done`
: The disk snapshot is past its pool's retention.

`builder <name> (<id>) in pool <pool>, created ..., outlived any bake: delete ...`
: A bake that stopped left its builder past its deadline. Reconcile with
  `--apply` deletes it.

`no image baked: ...`
: The bake made no image; the reason names the step.

`... was NOT deleted and bills until it is`
: The bake could not delete its builder. Delete it by hand, or let
  reconcile's sweep delete it once its deadline passes.

`up to date: image <id> ... nothing to bake (--if-changed)`
: The pool's newest ready image holds the same salesagent build inputs.

`pool <name> (<provider>): a bake of these build inputs (<inputs>) failed at <time>; not retried by --if-changed until they change, or a bake without it (the weekly rebake) tries them again`
: The hourly rebake skips inputs whose bake failed. Fix salesagent main or the
  bake, then bake without `--if-changed`, or wait for the weekly rebake.

`== exit 75` in a cron log
: The tick was skipped because the previous one still held the lock.

### Idle guard log

Each server's idle guard logs one decision every five minutes. To read it, run
`ssh fleet-<name> journalctl -u cassini-fleet-idle-guard`. The following lines
are the ones it writes:

`N cassini runs or slices live: the clock restarts`
: A run or slice is live, so the server stays.

`no live run for X s of the Y s limit`
: The server is idle but inside its limit, the pool's idle timeout plus 30
  minutes.

`...: kept`
: Past the limit, something kept the server: the controller's recent
  `cassini.seen-at` or `cassini.busy-at`, a busy pool under
  `min_idle_servers`, another operation's draining intent, or what the box
  holds. `its box was not fenced: ...` names another operation's live fence;
  `run slots are held or reserved: ...` names a run placed or running there;
  `no client pulled <run directories>, and a run ended N s ago, inside 86400
  s` names runs whose results no client brought home, which keep the server
  for a day after the newest run ended.

`no /home/sacirunner/cassini/cassini/slots.py to fence its box with: it reads the box unfenced`
: No run has synced cassini to this server yet, so the guard cannot fence
  it. It reads `.slots` instead, and deletes the server only while that holds
  nothing but the cap file, or nothing there changed for a day.

`this instance can write no tag: its fence alone records its intent`
: On AWS, the guard records no `draining.guard` intent before it powers off,
  so the controller's next look reports the deletion as `unrequested-delete`
  (cassini-2i57.64).

`its fence could not be removed: it expires by itself`
: A keep could not remove the guard's fence. The box admits no run until the
  pool's unreachable timeout passes.

`deleted server ...` or `powering off, which terminates the instance`
: Nothing kept the server, so the guard deleted it on Hetzner or powered it off
  on AWS. On Hetzner it wrote `cassini.intent=draining.guard` first; a look that
  saw it reads the deletion as the guard's, and one after a stopped controller
  reports it as `unrequested-delete` (cassini-2i57.64).

`a daemon could not be read: nothing decided`, or `nothing done, tried again next run: ...`
: The guard could not read a daemon or its labels, so it decided nothing.

`the instance metadata gave no tags`
: On AWS, the guard could not read its tags. Check that the instance's launch
  template enables instance metadata tags.

## Measured numbers

The following table lists the full salesagent runs measured for the fleet
(cassini-9rx5.8, 2026-11-22 and 2026-11-23). Every run used salesagent main
`eb57c0f569b5`, except the first m7a.12xlarge runs, which used `0d22df9b8`. Each
ran on one machine at a time, one run per machine unless the settings say
otherwise. A cold run builds every image; a warm run finds them built:

| Machine | Settings | Cold run (min) | Warm run (min) | Peak memory (GB) | Notes |
|---|---|---|---|---|---|
| m7a.12xlarge, 48 vCPU EPYC 9R14, 184 GB | Defaults | 34.3 | 22.3 | 101.6 | Spot at $1.13/h: $0.65 a cold run, $0.42 warm. Ready in 67 s. |
| m7a.12xlarge | Defaults, two runs at once | – | 60.6 each | 183.6 of 184 | One run alone: 33.1 min. 3 OOM kills, extra failures. |
| c7a.24xlarge, 96 vCPU EPYC 9R14, 192 GB | All four doubled: unit 32, integration 16, E2E 12, BDD 32 | 31.7 | – | 151 | BDD shards 33% faster; unit and integration no faster. |
| c7a.24xlarge | Defaults | – | 22.0 | 102.7 | |
| c7a.24xlarge | Defaults, two runs at once | – | 36.5 and 36.8 | 183.3 of 184 | 22 and 26 failing tests against 1 alone. |
| c7a.24xlarge | BDD 32, E2E 12 | – | 19.2 | 131 | Not disk-bound: iowait 0.1%, half the cores idle. |
| c8a.24xlarge, 96 vCPU EPYC 9R45 4.5 GHz | Defaults | 24.8 | – | | |
| c8a.24xlarge | BDD 32, E2E 12 | – | 14.4 | 134.5 | Fallback type. |
| m8azn.24xlarge, 96 vCPU EPYC 9R05 5.0 GHz, 384 GB | Defaults | 24.7 | – | | |
| m8azn.24xlarge | BDD 32, E2E 12 | – | 13.8 | 129.1 | Fastest measured, at about $2.83 an hour. |
| m8a.12xlarge, 48 vCPU EPYC 9R45, 192 GB | Defaults | 25.9 | – | | |
| m8a.12xlarge | BDD 32, E2E 12 | – | 14.9 | 125 | |
| m8a.12xlarge | BDD 24, E2E 10 | – | 15.0 | 109 | Recommended. |
| m8azn.12xlarge, 48 vCPU 5.0 GHz, 192 GB | Defaults | 24.9 | – | | |
| m8azn.12xlarge | BDD 32, E2E 12 | – | 14.2 | 122.5 | |
| m8azn.12xlarge | BDD 24, E2E 10 | – | 14.2 | 112.0 | Fallback type. |
| c8a.16xlarge, 64 vCPU, 128 GB | Defaults | 25.9 | – | | |
| c8a.16xlarge | BDD 32, E2E 12 | – | 16.4 | 122 of 123 | Three extra integration failures. |
| c8a.16xlarge | BDD 24, E2E 10 | – | 15.4 | 114.8 | No memory headroom; drop it. |
| worker-a-vm, 40 vCPU EPYC 7401P, 196 GB | Defaults, shared box | – | 22.4 to 56.2 | 77 | Its own clean passes over three days. |
| Hetzner CPX62, 16 vCPU, 30 GB | E2E 2 | – | – | 29.9 | Too small: a full run saturated its memory. A unit slice took 405 s cold. |

Defaults are unit 16, integration `auto`, and E2E 8. "BDD 32, E2E 12" means
`BDD_XDIST_N=32 E2E_WORKERS=12`. On every type measured on 2026-11-23, the
cold image build took 13–14 minutes, and each server finished cloud-init 41–76
seconds after its creation. Warm-run iowait stayed under 3%. The same GAM reporting cases of
`test_admin_tenant_scoping` failed in every run; they fail in salesagent main,
not because of the machine.

The recommended AWS type is m8a.12xlarge with `BDD_XDIST_N=24` and
`E2E_WORKERS=10`, about $0.34 a warm run on spot at $1.22 an hour. Use
c8a.24xlarge and m8azn.12xlarge as fallbacks when m8a spot capacity is short,
and drop c8a.16xlarge. The profile holds the entries for all of these types.
One full run per machine stays the rule, even on 96 cores.

### Authoritative completed-run ingestion

Set `results_archive_root = "/srv/fleet-archive"` at the top level of the
controller's fleet configuration. This setting enables ingestion during
`cassini fleet reconcile --apply`, including a fleet containing only permanent
machines. Leave it on the controller; teammates continue using the checkout-side
CLI and its existing controller readback setting. Ingestion uses the existing
worker SSH aliases, noninteractive sudo and rsync; no worker-to-controller upload
credentials or new network listener are needed.

Each applied look inventories both worker run roots and copies every finalized
exact run's manifest, owned result directories, slice report and run logs. Client
pull markers do not suppress these copies. Active provisional records are not
published. Before deleting an exact temporary server, the deletion gate requests
an authoritative raw preservation copy under its existing fence. That copy also
covers interrupted records and orphaned reports/logs without a manifest. Original
provisional verdicts remain provisional; preservation does not assert that tests
finished. Existing disk-snapshot fallback still covers unreachable workers.

The fixed worker program reads result files through directory-relative no-follow
descriptors into a private mode-0700 snapshot. Only that private snapshot is sent
to rsync. Regular-file SHA256 hashes and source identity/change metadata are
checked before acknowledgement; a changed source or failed transfer still keeps
the server. Nested symlinks, sockets, FIFOs and devices are inventoried as metadata,
without following their targets or recreating them in the archive. Every final
retry takes a fresh snapshot, even when a provisional manifest did not change.
The snapshot also includes custom log names declared by its exact copied record.
Source manifest timestamps remain unchanged, preserving historical retention order.
Declared report roots and required log/report files still require their proper
types for ordinary completed-run ingestion.

Final server envelopes carry `preservation_only`, the exact provider server ID,
and an inventory of preserved bytes and nonregular entries. Each distinct instance
and inventory generation has an immutable envelope. A verified unchanged generation
is reused; a changed generation creates a new copy, retaining earlier bytes even
when the worker has removed them. All generations are protected while their exact
server remains listed. Failed partial attempts are retained and reported for
recovery rather than silently discarded. Provisional and
manifestless data do not consume the completed-run keep count and are protected
from completed-run pruning. With age-based archive retention they follow the
pool's existing archive retention; with `archive_keep_runs` enabled, an operator
must review and explicitly discard ungraded data when no longer needed. Back up
these envelopes with the existing controller archives.

A failed deletion is recorded with its reason in the controller journal. Fleet
status reads current and rotated history and shows the latest failed attempt and
overdue deadline for the exact provider/pool/server ID. A reused machine name does
not inherit an older instance's failure; missing history is reported explicitly.

A failed slice that never produced JUnit XML remains a valid completed failure.
Its original verdict and available logs are preserved; the missing report path is
recorded explicitly in the completion metadata and durable receipt. Successful
slices and slices reporting a positive executed-test count still require their
report. Declared report directories and log/XML files must have their proper
file types; symlinks are refused.

A checkout with `controller_host` (or `CASSINI_FLEET_CONTROLLER`) also confirms
central preservation before a normal `fleet kill` or a reconcile deletion. Under the
worker's deletion fence it asks the controller to run
`cassini fleet ingest NAME --server-id ID --final --json`. The controller must
list that exact provider server ID and have `results_archive_root` configured.
It preserves results and returns the authoritative archive location without deleting or submitting a run. A missing controller,
older controller without this command, or mismatched confirmation keeps the
worker during a normal kill. Upgrade and enable ingestion on the controller
before using this path. Explicit `--force --no-archive` retains its existing
meaning of deleting without preserving results.

This confirmation uses the existing SSH login and the controller's deployed
`~/cassini-fleet/.venv/bin/cassini`, uv tool, or system executable. It introduces
no service or new account permission. Existing archive and journal recovery
remains read-only and version-independent.

One run is published as an immutable `run-<identity digest>` archive entry using
the existing completed-archive layout and locks. Hidden `.ingest-*` staging is
never offered to readers or retention. A transfer failure leaves staging for the
next attempt, and retry after process death recovers a published entry whose
receipt was not yet written. Conflicting finalized records for one exact identity
fail visibly instead of replacing its evidence. Reconcile JSON exposes
`ingested_runs` and `ingestion_errors`; any ingestion error fails the command.

Every applied scan also checks a batch of 32 own staging directories, even when
their worker is no longer listed. The existing identity lock protects active
copies. A validated completion can be published after source loss; an inactive
partial transfer is accounted in `.ingestion-failures/` before its bytes are
discarded, without creating a completion receipt. Cleanup retries do not double
count the attempt. Unknown or provisional staging is preserved and reported.
`ingestion_recovery` reports recovered/discarded identities, active locks, pending
stages (`remaining_stages`) and errors. A staged completion is committed only
after payload fsync; recovery requires that durable-payload witness. Archive
writers serialize per root, while completed readers
continue using their existing per-entry locks.
Passes start in age order and preserve a cursor, so protected unknown/provisional
stages cannot permanently starve later abandoned transfers.

The archive root's `.ingested/` receipts retain the exact identity, finalized
manifest and source independently of payload expiry. Keep this directory in
controller backups alongside the transition journals. A receipt prevents the
next periodic scan from reimporting a payload intentionally removed by retention.
Journals and receipts are not payload-retention targets. Full central entries take
precedence over historical deletion copies that omitted client-fetched reports.
`cassini reconcile --run-id ...` can recover the exact reports through the existing
controller fallback after a worker or its launching client disappears.

The release's global `archive_keep_runs = 50` policy applies to these entries
through the same archive contract. This ingestion feature adds no second retention
policy. Configure that release policy together with ingestion when deploying the
controller; the controller remains the sole periodic writer.

Backfill invokes that released retention port after each published run, so the
first history import cannot accumulate one lock pair per historical run before
pruning starts. A busy reader defers pruning and pauses further backfill. Retention
removes expired own run envelopes after preserving their receipts, while legacy
server metadata remains. Old empty own envelopes are checked one lock at a time
before the global selection acquires its descriptors, covering recovery from a
previous process stopping between payload and envelope removal.

## Bound unreadable worker costs

Each ephemeral worker has a controller observation lease. The timeout is its
pool's `unreachable_timeout_s`, 3600 seconds by default. Only a complete
applying controller observation renews it; a colleague's status or placement
reading cannot keep an otherwise uncontrolled worker billing.

Inspect `cassini fleet reap --json` before `cassini fleet reap --apply`.
The latter uses only provider APIs and can terminate an expired worker while
all probes fail or the main reconcile lock/copy/snapshot is stuck. It does not
wait to recover final results. Its report says final results are unverified;
existing central archives remain available. Configured permanent machines
are excluded. API failures exit nonzero and are retried on subsequent ticks.

For an upgrade, first run applying reconciliation with the new version and
verify healthy workers have fresh canonical observations in `fleet reap --json`. Inspect the reaping
plan, then install the updated cron through `scripts/fleet-cron.sh install
--apply` with the existing pool arguments. The independent reaper runs on odd
minutes under `fleet-reap.lock`; follow `~/.local/state/cassini/fleet-reap.log`.
A busy main audit log cannot block it, but missing audit writes are reported.
Keep its schedule enabled alongside reconciliation. A stopped controller VM
or unavailable provider API still prevents enforcement; the worker's existing
idle guard is a separate best-effort fallback.

## Costs and billing metadata

Run `cassini fleet costs --since 2026-12-01 --by project`, or use `--by run`,
`day`, or `server`. Add `--json` for exact decimal strings, durable quote
rates/rules, coverage and separate USD/EUR totals. Clients use the configured
controller's bounded fixed reader; they never price through providers or use
their own local journal as a substitute. The controller reads all current
and canonical/legacy rotated journals. Keep those files: rotations are
historical evidence, not redundant logs.

The command reports catalogue calculations, estimates, time-only permanent
usage and unknown amounts separately. Incomplete accounting exits1 and still
prints known evidence. Idle and bake are separate from actual run use;
overlapping runs share an interval equally. The table shows `Elapsed (s)`
for each run's actual recorded lifetime and `Allocated machine (s)` for its
share of machine time. Two concurrent one-hour runs each show 3600 elapsed
and 1800 allocated machine seconds, with half the bill each. Permanent and
unpriced cloud runs use the same units. JSON names these `elapsed_seconds`
and `allocated_machine_seconds`; `time_rows` records each logical run/day
once, while grouped `amounts` keeps USD/EUR separate. Rate changes and disk
components never multiply elapsed time. Open ends remain unknown with `time_status=incomplete`,
not an assumed server-end duration; image-storage machine time is n/a.
Creator metadata never assigns later users' warm-machine usage to that creator. Set `billing_identity` in
fleet.toml to a canonical user identifier, otherwise Git's `user.email` is
used; missing identity remains unattributed. It changes no permissions.

Applying reconcile prices at most two queued resources after observations
and cleanup, with a durable fair cursor and ten-second owned-child budget.
Pricing errors do not authorize a delete and do not block healthy cleanup.
AWS needs `ec2:DescribeSpotPriceHistory` and `pricing:GetProducts` read
permissions (Price List endpoint in us-east-1), plus its existing instance
read permissions for builder gone witnesses. Hetzner uses GET /pricing.
Missing type/location facts can be filled from the same exact provider
generation even after its end was recorded and even when its workload probe
fails. Missing metadata may use one existing exact-instance read within the
same bounded pricing batch. Conflicting known facts are refused, not replaced.
No historical type or zone is guessed from today's pool configuration;
deleted legacy resources without authoritative receipts remain unpriced.
An all-unpriced live report is a functional acceptance failure, regardless
of passing transport or offline SDK tests. A proposed release requires
representative real priced evidence and Maintainer's explicit approval.

Reports make none of these API calls. Do not grant Cost Explorer access or
call it automatically: paid next-day comparison is a separate operator step.

The billed-size history for incremental AMI snapshots and some historical
root disks is unavailable. Daily image-storage rows therefore remain
explicitly unpriced; they are not zero and totals are not full invoices.
AWS spot history expires after90 days, and a current Price List term cannot
replace a missing historical one. Hetzner termination quotes carry their
collection time and historical-coverage limitation. Live-day AWS bill and
Hetzner invoice acceptance remains open under cassini-2i57.63.6.

The owner provisions a versioned S3 journal-backup bucket and scoped IAM
through Terraform (cassini-2i57.63.5), then configures both
`journal_backup_bucket` and `journal_backup_prefix`. No default bucket is
invented. A configured destination is not proof of a running nightly copy
or a successful restore; JSON reports backup verification as false until
that operational evidence exists. Preserve all rotations and verify restore
before claiming the backup dependency complete. See
[the billing contracts](architecture/fleet-costs.md).

### Preparation reservations and busy workers

Fleet placement reserves a worker slot before synchronizing the checkout.
During preparation, the client renews that same live reservation every five
minutes for at most thirty minutes. Each renewal uses the worker's clock and
SSH, without a cloud-provider request. Expired, reassigned, adopted or fenced
reservations cannot be renewed. If the client exits, renewal stops; its last
reservation expires after the unchanged fifteen-minute TTL. A stuck client
therefore cannot reserve capacity indefinitely.

If reservation admission cannot be read, automatic placement tries another
machine and a pinned fleet launch refuses before synchronization. A supervisor
whose reservation was lost and whose worker is now busy also refuses and
records a provisioning failure; it never queues behind another fleet run.
Standalone hosts outside the configured fleet retain their local slot policy.
