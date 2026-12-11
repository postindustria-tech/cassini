#!/usr/bin/env bash
#
# provision-vm.sh — create a KVM guest for cassini test workloads, the same
# way worker-vm was built (see docs/box-provisioning-checklist.md). Run AS
# ROOT on the physical box (locally, or piped over ssh).
#
# This handles the part that is genuinely the same every time: base image,
# storage pool, cloud-init identity, virt-install, on_crash=restart, and
# waiting for a VERIFIED boot rather than assuming one from elapsed time.
#
# It deliberately does NOT set up rootless Docker inside the guest — that
# step is fiddly (systemd user sessions, linger, dbus) and easier to get
# right and verify as a separate, idempotent, post-boot step. Run
# setup-rootless-docker.sh next, from your own machine, once this script
# reports the guest is up.
#
# Disk/RAID/storage-pool decisions are box-specific and NOT made here — the
# pool given via --pool-path must already exist as a directory backed by
# whatever this box's disk layout is. See docs/box-provisioning-checklist.md.
#
# Usage:
#   provision-vm.sh --name cassini-vm --vcpu 16 --ram-gib 88 --disk-gib 300 \
#     --pool-path /srv/vm-images --ssh-pubkey "ssh-ed25519 AAAA..."
#
# All flags below have the worker-vm values as defaults so a bare
# `provision-vm.sh --pool-path X --ssh-pubkey "..."` reproduces it exactly.

set -euo pipefail

NAME="cassini-vm"
VCPU=16
RAM_GIB=88
DISK_GIB=300
POOL_PATH=""
SSH_PUBKEY=""
USER_NAME="sacirunner"
USER_UID=1003
GROUP_NAME="ci"
GROUP_GID=1001
GUEST_OS="noble"          # Ubuntu 24.04 — matches worker-vm's guest
BASE_IMAGE_URL="https://cloud-images.ubuntu.com/${GUEST_OS}/current/${GUEST_OS}-server-cloudimg-amd64.img"
NETWORK="default"
IMAGE_CACHE="/srv/vm-images/.base-images"
CLOUDINIT_WAIT_SECS=180

usage() { grep '^#' "$0" | sed -n '2,$p' | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="$2"; shift 2 ;;
    --vcpu) VCPU="$2"; shift 2 ;;
    --ram-gib) RAM_GIB="$2"; shift 2 ;;
    --disk-gib) DISK_GIB="$2"; shift 2 ;;
    --pool-path) POOL_PATH="$2"; shift 2 ;;
    --ssh-pubkey) SSH_PUBKEY="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    --uid) USER_UID="$2"; shift 2 ;;
    --group) GROUP_NAME="$2"; shift 2 ;;
    --gid) GROUP_GID="$2"; shift 2 ;;
    --guest-os) GUEST_OS="$2"; BASE_IMAGE_URL="https://cloud-images.ubuntu.com/${GUEST_OS}/current/${GUEST_OS}-server-cloudimg-amd64.img"; shift 2 ;;
    --base-image-url) BASE_IMAGE_URL="$2"; shift 2 ;;
    --network) NETWORK="$2"; shift 2 ;;
    -h|--help) usage 0 ;;
    *) echo "unknown flag: $1" >&2; usage 1 ;;
  esac
done

[ -n "$POOL_PATH" ] || { echo "--pool-path is required" >&2; exit 1; }
[ -n "$SSH_PUBKEY" ] || { echo "--ssh-pubkey is required (the key that will reach ${USER_NAME}@guest)" >&2; exit 1; }
[ "$(id -u)" = 0 ] || { echo "run as root on the physical box" >&2; exit 1; }

echo "== prerequisites =="
apt-get update -qq
# qemu-kvm was a transitional package; dropped on newer Ubuntu releases
# (e.g. 26.04 "resolute") in favor of qemu-system-x86 directly.
# libguestfs-tools provides virt-cat, used below to read the guest's
# cloud-init log directly off the disk without needing SSH to work yet.
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  qemu-system-x86 libvirt-daemon-system libvirt-clients virtinst \
  cloud-image-utils libguestfs-tools >/dev/null
systemctl enable --now libvirtd >/dev/null

echo "== network =="
virsh net-info "$NETWORK" >/dev/null 2>&1 || { echo "libvirt network '$NETWORK' does not exist" >&2; exit 1; }
# Idempotent rather than check-then-act: libvirtd's own autostart of
# 'default' races with `systemctl enable --now libvirtd` returning, so a
# prior state check here can be stale by the time net-start actually runs.
virsh net-start "$NETWORK" 2>/dev/null || true

echo "== storage pool at $POOL_PATH =="
mkdir -p "$POOL_PATH" "$IMAGE_CACHE"
if ! virsh pool-info vmpool >/dev/null 2>&1; then
  virsh pool-define-as vmpool dir --target "$POOL_PATH"
  virsh pool-build vmpool
  virsh pool-start vmpool
  virsh pool-autostart vmpool
fi

echo "== base image =="
BASE_IMAGE="$IMAGE_CACHE/${GUEST_OS}-server-cloudimg-amd64.img"
if [ ! -f "$BASE_IMAGE" ]; then
  echo "downloading $BASE_IMAGE_URL"
  curl -fSL -o "$BASE_IMAGE.tmp" "$BASE_IMAGE_URL"
  mv "$BASE_IMAGE.tmp" "$BASE_IMAGE"
else
  echo "reusing cached $BASE_IMAGE"
fi

DISK_PATH="$POOL_PATH/${NAME}.qcow2"
if [ -e "$DISK_PATH" ]; then
  echo "refusing to overwrite existing $DISK_PATH — remove it first if this is intentional" >&2
  exit 1
fi
cp "$BASE_IMAGE" "$DISK_PATH"
qemu-img resize "$DISK_PATH" "${DISK_GIB}G"

echo "== cloud-init seed =="
WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

cat > "$WORKDIR/meta-data" <<EOF
instance-id: ${NAME}-001
local-hostname: ${NAME}
EOF

# Identity via explicit runcmd, not the declarative groups:/users: modules —
# `groups: [${GROUP_NAME}: [${GROUP_GID}]]` reads as "gid assignment" but
# cloud-init parses it as "add user literally named ${GROUP_GID} to the
# group", fails schema validation, and the failure is silent (see
# docs/box-provisioning-checklist.md). runcmd shell is unambiguous.
cat > "$WORKDIR/user-data" <<EOF
#cloud-config
hostname: ${NAME}
manage_etc_hosts: true

package_update: true
packages:
  - docker.io
  - docker-compose-v2
  - git
  - rsync
  - uidmap
  - dbus-user-session

runcmd:
  - groupadd -g ${GROUP_GID} ${GROUP_NAME}
  - useradd -m -u ${USER_UID} -U -G ${GROUP_NAME},docker,sudo -s /bin/bash ${USER_NAME}
  - mkdir -p /home/${USER_NAME}/.ssh
  - echo "${SSH_PUBKEY}" > /home/${USER_NAME}/.ssh/authorized_keys
  - chown -R ${USER_NAME}:${USER_NAME} /home/${USER_NAME}/.ssh
  - chmod 700 /home/${USER_NAME}/.ssh
  - chmod 600 /home/${USER_NAME}/.ssh/authorized_keys
  - echo "${USER_NAME} ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-${USER_NAME}
  - chmod 440 /etc/sudoers.d/90-${USER_NAME}
  - systemctl enable --now docker
  # cassini's own box-side self-update (cassini/sync.py) shells out to `uv
  # tool install --reinstall --editable`. Without this it fails non-fatally
  # every sync (a printed warning, not a run-blocker — the actual suites run
  # inside Docker via tox, unrelated to this), but the box's own cassini
  # install then never picks up changes. Found the hard way on worker-a-vm.
  - sudo -u ${USER_NAME} sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
  - ln -sf /home/${USER_NAME}/.local/bin/uv /usr/local/bin/uv
  - ln -sf /home/${USER_NAME}/.local/bin/uvx /usr/local/bin/uvx
  - mkdir -p /srv/sa-runs /srv/sa-tests
  - chown ${USER_NAME}:${GROUP_NAME} /srv/sa-runs /srv/sa-tests
  - chmod 2775 /srv/sa-runs /srv/sa-tests
  - loginctl enable-linger ${USER_NAME}
EOF

SEED_PATH="$POOL_PATH/${NAME}-seed.iso"
cloud-localds "$SEED_PATH" "$WORKDIR/user-data" "$WORKDIR/meta-data"

echo "== virt-install =="
virt-install \
  --name "$NAME" \
  --memory "$((RAM_GIB * 1024))" \
  --vcpus "$VCPU" \
  --cpu host-passthrough \
  --disk path="$DISK_PATH",bus=virtio \
  --disk path="$SEED_PATH",device=cdrom \
  --network network="$NETWORK",model=virtio \
  --os-variant ubuntu24.04 \
  --graphics none \
  --import \
  --noautoconsole

virsh autostart "$NAME"

echo "== on_crash=restart (persistent config; needs a reboot to go live) =="
virt-xml "$NAME" --edit --events on_crash=restart >/dev/null

echo "== waiting for cloud-init (up to ${CLOUDINIT_WAIT_SECS}s), reading the guest's own log, not guessing from elapsed time =="
# -d/--domain must come before --format, and virt-cat exits non-zero (with
# stderr noise) until the domain's disk is actually readable — both swallowed
# below since absence-of-match is the normal "still booting" case; a genuinely
# broken virt-cat invocation would fail every iteration and hit the timeout,
# which does surface as an error.
elapsed=0
until virt-cat -d "$NAME" /var/log/cloud-init-output.log 2>/dev/null | grep -q "Cloud-init.*finished"; do
  sleep 5
  elapsed=$((elapsed + 5))
  if [ "$elapsed" -ge "$CLOUDINIT_WAIT_SECS" ]; then
    echo "cloud-init did not report finished within ${CLOUDINIT_WAIT_SECS}s — inspect with:" >&2
    echo "  virt-cat -d $NAME /var/log/cloud-init-output.log" >&2
    exit 1
  fi
done
echo "cloud-init finished after ~${elapsed}s"

echo "== cycling the domain so on_crash=restart is actually live =="
# `virsh reboot` is a soft ACPI reset INSIDE the same QEMU process — it does
# NOT re-read the persistent XML, so on_crash stays at its old value
# (destroy) no matter how long you wait afterward. Only a full stop/start
# (a new QEMU process) picks up the change. Confirmed the hard way once.
virsh shutdown "$NAME"
for _ in $(seq 1 24); do
  [ "$(virsh domstate "$NAME")" = "shut off" ] && break
  sleep 5
done
virsh start "$NAME"
sleep 5
virsh dumpxml "$NAME" | grep -q '<on_crash>restart</on_crash>' && echo "on_crash=restart confirmed live" || {
  echo "on_crash is still not 'restart' after a full stop/start — inspect manually" >&2
  exit 1
}

echo "== DHCP lease =="
virsh net-dhcp-leases "$NETWORK" | grep "$NAME" || echo "no lease yet — check again in a few seconds with: virsh net-dhcp-leases $NETWORK"

cat <<EOF

Done. Next:
  1. Add the lease IP above to ~/.ssh/config as a ProxyJump alias through this box.
  2. Run setup-rootless-docker.sh <alias> --uid ${USER_UID} from your own machine.
  3. Verify: ssh <alias> 'docker version' and 'DOCKER_HOST=ssh://<alias> docker version' from your machine.
EOF
