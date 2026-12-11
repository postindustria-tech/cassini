## The builder's last runcmd step: what `cassini fleet bake` appends to the
## fleet's cloud-init (cassini/fleet/cloud-init.yaml), and the pre-build it
## runs as the runner (cassini-9rx5.6, cassini-9rx5.41). A packaged resource
## beside cloud-init.yaml since cassini-2i57.17: it was shell text in
## fleet/bake.py. bake.builder_user_data() fills every __PLACEHOLDER__ (the
## pool's images to pull; the profile's repository, commit, name and build
## steps), drops these `##` lines, and appends the rest to the runcmd as one item
## that `sh -e` runs: any failing line ends it before the marker the
## builder's power-off waits for, so a failed step never powers it off.
# Every one-time install landed (cassini/fleet/cloud-init.yaml).
test -f /var/lib/cassini-fleet-cloud-init-done
command -v uv >/dev/null
command -v tailscale >/dev/null
test -x /home/__FLEET_USER__/bin/dockerd
## The pool's kernel arguments (bake.KERNEL_ARGS, cassini-2i57.20), empty
## for a provider with none (AWS), whose image's boot configuration this
## then leaves as it is. Only a boot applies them, so they go into the
## image. A grub.d file named to sort late (99-) appends them to the
## arguments the image already has: Ubuntu noble's grub-mkconfig sources
## /etc/default/grub, then each /etc/default/grub.d/*.cfg in glob order
## (grub2 at f34d2dd1, util/grub-mkconfig.in:160-169), and the default
## entry takes ${GRUB_CMDLINE_LINUX} ${GRUB_CMDLINE_LINUX_DEFAULT}
## (util/grub.d/10_linux.in:500); single quotes, so grub-mkconfig expands
## the variable when it sources the file. The builder never reboots, so the
## grub.cfg update-grub wrote is the step's one proof: without the arguments
## on a linux line the step ends here, before the pre-build, and the
## builder is never imaged.
# The provider's kernel arguments, into the image's boot entry.
if [ -n "__KERNEL_ARGS__" ]; then
  mkdir -p /etc/default/grub.d
  echo 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT __KERNEL_ARGS__"' > /etc/default/grub.d/99-cassini-fleet.cfg
  update-grub
  grep -q -- '^[[:space:]]*linux[[:space:]].* __KERNEL_ARGS__' /boot/grub/grub.cfg
fi
# The runner's rootless daemon, the one cassini uses on a fleet server
# (identity.docker_socket()), not the rootful one: through the
# `rootless` context its installer creates, which names its socket.
tries=0
until su - __FLEET_USER__ -c "docker --context rootless info" >/dev/null 2>&1; do
  tries=$((tries + 1)); [ "$tries" -lt 60 ] || exit 1; sleep 5
done
# The pool's prepull_images, into that daemon: each one word (bake.py
# refuses any other).
for image in __PREPULL_IMAGES__; do
  su - __FLEET_USER__ -c "docker --context rootless pull $image"
done
# Pre-build the repository the profile names, as the runner (cassini-9rx5.41).
cat > /run/cassini-fleet-prebuild.sh <<'__PREBUILD_END__'
# cassini fleet bake (cassini-9rx5.41): the repository built once, as a run builds it,
# so the image holds its BuildKit cache and the images its build pulls.
# Public sources only, fetched anonymously; the checkout is removed after.
# The compose project: its images are cassini-fleet-bake-*, a name
# reaper._WID_IMAGE (a wid, sa-<8 hex>) never matches, so the reap cron's
# purge_stale_data leaves them and the layers they hold.
export DOCKER_CONTEXT=rootless BUILDX_NO_DEFAULT_ATTESTATIONS=1 COMPOSE_PROJECT_NAME=cassini-fleet-bake
rm -rf "$HOME/cassini-fleet-bake"
mkdir -p "$HOME/cassini-fleet-bake/__NAME__"
cd "$HOME/cassini-fleet-bake/__NAME__"
git init -q
git fetch -q --depth 1 __REPO__ __COMMIT__
git checkout -q --detach FETCH_HEAD
# BuildKit keys a COPY on file modes, and the supervisor opens every run's
# tree with `chmod -R a+rwX .` before it builds (supervisor.py): give this
# checkout the same modes, or no layer past the first COPY carries over.
chmod -R a+rwX .
# The commit the image is labelled with. Its build inputs' digest, on the
# label too, is the controller's of this commit (fleet/bake.py inputs_digest).
if [ "$(git rev-parse HEAD)" != __COMMIT__ ]; then
  echo "__NAME__: fetched $(git rev-parse HEAD), not __COMMIT__" >&2; exit 1
fi
# The profile's build steps, in its order ([tool.cassini.bake] build).
__BUILD__
# cassini's own supervisor image (cassini-2i57.19): the image a run's launch
# builds on this daemon from the client's checkout of main (srccache.py,
# images.assert_image_matches_source), 78-96 s on a fresh box of either
# provider (the Hetzner investigation of 2026-11-23). The repository is
# private, so this step cannot fetch the commit: the bake itself ships the
# controller's checkout of it over ssh and runs the launch's own build on
# this daemon (fleet/bake.py, through its port), while this step waits for
# the image and refuses one whose stamp is not the fingerprint the bake
# resolved from the same source a launch's check reads -- so a first run
# whose client holds that main finds the image current and builds nothing,
# and one holding another main rebuilds it, as the check already does.
# An image built without this stamp -- a Dockerfile that dropped its LABEL,
# say -- would leave every first run rebuilding the supervisor, so the bake
# bought nothing: refuse, and the builder is never imaged.
tries=0
until docker image inspect cassini-supervisor >/dev/null 2>&1; do
  tries=$((tries + 1)); [ "$tries" -lt 720 ] || exit 1; sleep 5
done
docker image inspect cassini-supervisor \
  | grep -q "\"cassini.src-fingerprint\": \"__SUPERVISOR_FINGERPRINT__\""
# The checkout the pre-build made, salesagent's and nothing else: the
# image holds its BuildKit cache, and a fresh boot copies nothing from it.
rm -rf "$HOME/cassini-fleet-bake"
__PREBUILD_END__
chmod 0755 /run/cassini-fleet-prebuild.sh
su - __FLEET_USER__ -c "sh -eu /run/cassini-fleet-prebuild.sh"
rm -f /run/cassini-fleet-prebuild.sh
# Seal: what every server booted from the snapshot makes for itself.
tailscale logout || true
systemctl stop tailscaled
rm -f /var/lib/tailscale/tailscaled.state
# And what it is given again at its own boot: cloud-init's stored copy
# of this user data (/var/lib/cloud, which holds the Tailscale auth key
# and the Hetzner token) and its logs, and the file the token went to.
# The final stage running this never stores the user data again.
# `cloud-init clean` (cloud-init 24.4, cmd/clean.py) removes
# /var/lib/cloud/* but its seed.
cloud-init clean --logs
rm -rf /etc/cassini-fleet
rm -f /var/lib/cassini-fleet-cloud-init-done
truncate -s 0 /etc/machine-id
# `if`, not `!`: sh -e does not stop on a failing `! command`.
for left in /var/lib/cloud/instance /var/lib/cloud/instances /etc/cassini-fleet; do
  if [ -e "$left" ]; then echo "the seal left $left" >&2; exit 1; fi
done
# Under /run, a tmpfs: it gates this boot's power-off and is never baked in.
touch __BAKED_MARKER__
