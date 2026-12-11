#!/usr/bin/env bash
#
# setup-rootless-docker.sh — turn on rootless Docker for the test-runner
# user inside a cassini VM guest, the same way worker-vm ended up
# configured. Run from YOUR OWN machine, targeting the guest over SSH —
# not from inside the guest, and not via cloud-init (see provision-vm.sh
# for why: this needs a live systemd user session / dbus, which is fragile
# to get right unattended on first boot, and worth verifying step by step
# instead of hoping).
#
# Idempotent: safe to re-run, each step checks the target state first.
#
# On worker-vm this was NOT installed via apt (`docker.io` doesn't ship
# rootless-extras on Ubuntu) — it came from Docker's own convenience
# script, get.docker.com/rootless, which drops dockerd-rootless.sh and
# dockerd-rootless-setuptool.sh into ~<user>/bin and wires the systemd
# --user unit. This script reproduces exactly that.
#
# Usage:
#   setup-rootless-docker.sh <ssh-alias> [--user sacirunner] [--uid 1003]

set -euo pipefail

ALIAS=""
USER_NAME="sacirunner"
USER_UID=1003

while [ $# -gt 0 ]; do
  case "$1" in
    --user) USER_NAME="$2"; shift 2 ;;
    --uid) USER_UID="$2"; shift 2 ;;
    -h|--help) echo "usage: $0 <ssh-alias> [--user NAME] [--uid UID]"; exit 0 ;;
    *) ALIAS="$1"; shift ;;
  esac
done

[ -n "$ALIAS" ] || { echo "usage: $0 <ssh-alias> [--user NAME] [--uid UID]" >&2; exit 1; }

# The guest only has an SSH key for the unprivileged user (no root login
# set up by cloud-init), so root-level commands go through that user's
# passwordless sudo. Piped over stdin rather than interpolated into the
# ssh command line so multi-line content (heredocs) survives intact.
run_root() { printf '%s\n' "$*" | ssh "$ALIAS" "sudo -n bash -s"; }
run_user() { ssh "$ALIAS" "sudo -u $USER_NAME -H env XDG_RUNTIME_DIR=/run/user/$USER_UID HOME=/home/$USER_NAME $*"; }

echo "== subuid/subgid =="
run_root "grep -q '^${USER_NAME}:' /etc/subuid || echo missing subuid entry for ${USER_NAME}"
if ! run_root "grep -q '^${USER_NAME}:' /etc/subuid" 2>/dev/null; then
  echo "adding subuid/subgid range for ${USER_NAME}"
  run_root "usermod --add-subuids 165536-231071 --add-subgids 165536-231071 ${USER_NAME}"
fi

echo "== dependencies (uidmap, dbus-user-session) =="
run_root "dpkg -s uidmap dbus-user-session >/dev/null 2>&1 || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq uidmap dbus-user-session)"

echo "== linger (user services run without an active login) =="
run_root "loginctl show-user ${USER_NAME} 2>/dev/null | grep -q 'Linger=yes' || loginctl enable-linger ${USER_NAME}"

echo "== apparmor unprivileged-userns restriction (Ubuntu 23.10+ guests) =="
# rootlesskit needs to create a user namespace; recent Ubuntu kernels block
# that for unconfined processes by default. Without this, dockerd-rootless
# fails with "fork/exec /proc/self/exe: permission denied" and the systemd
# user service never starts. Not needed on worker-vm (Ubuntu 24.04 guest,
# predates the restriction) but real on a 26.04 guest.
if [ "$(run_root 'sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null')" = "1" ]; then
  run_root "test -f /etc/apparmor.d/home.${USER_NAME}.bin.rootlesskit" || run_root "cat > /etc/apparmor.d/home.${USER_NAME}.bin.rootlesskit <<'PROFILE'
abi <abi/4.0>,
include <tunables/global>

/home/${USER_NAME}/bin/rootlesskit flags=(unconfined) {
  userns,
  include if exists <local/home.${USER_NAME}.bin.rootlesskit>
}
PROFILE
systemctl restart apparmor.service"
fi

echo "== rootless install =="
if run_root "test -x /home/${USER_NAME}/bin/dockerd-rootless-setuptool.sh" 2>/dev/null; then
  echo "already installed, skipping fetch"
else
  echo "fetching get.docker.com/rootless and running as ${USER_NAME}"
  run_root "curl -fsSL https://get.docker.com/rootless -o /tmp/rootless-install.sh"
  # worker-vm runs classic dockerd (from the docker.io package, root
  # daemon) alongside the rootless one for ${USER_NAME} — the installer
  # refuses that by default ("rootful Docker is running and accessible"),
  # so this matches the reference box rather than fighting it.
  run_user "FORCE_ROOTLESS_INSTALL=1 sh /tmp/rootless-install.sh"
fi

echo "== enabling the user service =="
run_user "/home/${USER_NAME}/bin/dockerd-rootless-setuptool.sh install --skip-iptables" || true
run_user "systemctl --user enable --now docker"

echo "== a dead daemon's containers die with it (cassini-tjzo) =="
# Each container runs in a transient unit of the user manager,
# docker-<id>.scope, beside docker.service rather than inside it, so when the
# OOM killer or a crash ends dockerd, systemd stops the daemon's unit and its
# shims, and the containers run on with no daemon to stop them (117 processes
# holding 42.6 GB on worker-a-vm). This drop-in's ExecStopPost kills them once
# docker.service has stopped. Box-wide under /etc/systemd/user, so it covers
# every identity's rootless daemon; byte for byte the file
# cassini/fleet/cloud-init.yaml and docs/vm-cloud-init.yaml install
# (tests/test_a_dead_daemons_containers_die_with_it.py). A user manager that
# has docker.service loaded already reads the drop-in only once it reloads, so
# every running user manager on the box reloads, ${USER_NAME}'s and every
# colleague's alike; one that starts later reads it as it loads the unit. A
# reload never restarts dockerd: a restart would end every run on a shared box.
run_root "mkdir -p /etc/systemd/user/docker.service.d && cat > /etc/systemd/user/docker.service.d/50-cassini-stop-containers.conf <<'UNIT'
[Service]
# cassini-tjzo: once dockerd stops, kill its containers' docker-<id>.scope units.
ExecStopPost=-/usr/bin/timeout 60 /usr/bin/systemctl --user kill --signal=SIGKILL docker-*.scope
UNIT
for unit in \$(systemctl list-units --plain --no-legend --state=running 'user@*.service' | awk '{print \$1}'); do
  uid=\${unit#user@}; uid=\${uid%.service}
  sudo -u \"#\$uid\" XDG_RUNTIME_DIR=/run/user/\$uid systemctl --user daemon-reload || echo \"could not reload the user manager of uid \$uid\" >&2
done"

echo "== registering the CLI's default context =="
# cassini's own remote-poll path (runtime.run_remote -> bare `ssh host "docker
# ps ..."`) sets no DOCKER_HOST at all — it relies on the box's own docker CLI
# resolving to the right daemon via its PERSISTED default context
# (~/.docker/config.json), not an env var, so `env | grep docker` shows
# nothing even when this is set correctly. dockerd-rootless-setuptool.sh
# normally creates and activates a context named 'rootless' as part of a
# clean install; ours errored out before reaching that step (the "needs to be
# present under $PATH" error above), so it's done explicitly here instead.
# Missing this makes every cassini command that reads runs (`cassini
# status`/`stats`) silently see nothing, while cassini's own context-based docker
# calls (which DO set DOCKER_CONTEXT explicitly) work fine — a confusing
# partial-failure shape, found the hard way on worker-a-vm.
ssh "$ALIAS" "docker context inspect rootless >/dev/null 2>&1 || docker context create rootless --docker 'host=unix:///run/user/${USER_UID}/docker.sock'"
ssh "$ALIAS" "docker context use rootless"

echo "== verifying (not assuming) =="
VERSION="$(ssh "$ALIAS" "sudo -u $USER_NAME env DOCKER_HOST=unix:///run/user/$USER_UID/docker.sock docker version --format '{{.Server.Version}}'" 2>&1)" || {
  echo "verification FAILED — rootless daemon did not answer. Debug with:" >&2
  echo "  ssh $ALIAS sudo -u $USER_NAME journalctl --user -u docker -n 50" >&2
  exit 1
}
echo "rootless docker ${VERSION} confirmed live on ${ALIAS} (unix:///run/user/${USER_UID}/docker.sock)"

cat <<EOF

Done. From your own machine:
  DOCKER_HOST=ssh://${ALIAS} docker version    # should show the same server version
  REMOTE_TEST_HOST=${ALIAS} cassini host       # should print '${ALIAS}'
EOF
