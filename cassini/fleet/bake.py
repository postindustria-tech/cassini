"""`cassini fleet bake`: the snapshot fleet servers boot from (cassini-9rx5.6).

A cold fleet server spent about ten billed minutes building images before
its first test (the manual run on 2026-11-22). The bake moves that work out
of every server's first run and into one snapshot, on Hetzner and on AWS
alike (cassini-9rx5.39):

1. Create a builder server (CloudMutator.create_builder) from the base
   Ubuntu 24.04 image, booting the fleet's
   own cloud-init (cloudinit.user_data()) plus a tail (cassini/fleet/bake.sh)
   that writes the provider's kernel arguments into the image's boot
   configuration (KERNEL_ARGS: spec_rstack_overflow=off on Hetzner, none on
   AWS, cassini-2i57.20), pulls the pool's `prepull_images` into the
   runner's rootless Docker daemon, pre-builds the profile's repository
   there (below), checks every step landed, seals what each
   clone must make for itself (its tailnet
   identity, its machine id, its cloud-init done marker) or is given again
   (cloud-init's stored user data and the token file, which hold the auth
   key and the Hetzner token), and only then powers the builder off. The
   power-off is cloud-init's own `power_state`, conditioned on a marker the
   tail writes last, so "off" means "done": the bake needs no network path
   to the builder. A failing step never powers it off; the builder keeps
   running until the bake's deadline deletes it, and nothing is imaged.
   On EC2 the builder launches on-demand from a launch template that stops
   on shutdown (the servers' terminates), and aws.py lists it `off` only
   when EC2 says its own operating system stopped it
   (`Client.InstanceInitiatedShutdown`); a stop for any other reason is
   EC2's `stopped`, and the bake deletes the builder at once, unimaged.
   What neither provider can tell apart is a guest that powers itself off
   before its steps finished: that stays unprovable (docs/architecture/fleet.md,
   "Bake").
2. Wait for the provider to list the builder as off, snapshot it with the
   pool's `image` as the description and the fleet's image labels, and wait
   for the snapshot to be ready.
3. Delete the builder. On every exit path: a refused snapshot, a builder
   that never powers off or is stopped by anything but itself, an image
   never ready, an exception, Ctrl-C, SIGTERM, or SIGHUP. A bake killed
   outright (SIGKILL) leaves one behind; the builder carries its own
   deadline (`cassini.deadline`), and the next bake and reconcile's sweep
   delete it once that has passed, or, with no deadline they can read, once
   the longest budget any bake can have has (policy.LONGEST_BAKE,
   cassini-2i57.27). `--timeout-minutes` takes at most 300, which that
   budget rests on. Every builder this module deletes, a stale one or its
   own, goes through the delete gate (gate.delete_builder, cassini-2i57.9),
   which lists the pool's builders again first: one no longer listed as
   the pool's builder, or a stale one a bake owns again, is kept.

   SIGTERM or SIGHUP stops the bake where it is (_Stopped, a BaseException,
   so no `except Exception` on the way swallows it, the review's PP-01),
   creates nothing more, and runs the clean-up. A signal during the
   clean-up is recorded and raises nothing, so the delete it arrives in
   goes through; the bake then stops there and prunes nothing. Once the
   clean-up is over the process's own handlers are back, and the next
   signal ends it.
4. Keep the pool's newest `--keep` ready images and delete the older ones,
   and every image of the pool the provider gave up writing (cassini-9rx5.41).
   The ready wait stops at once when its own image fails. An image still
   being written past the longest budget is no bake's any more, so it goes
   too, and reconcile deletes it sooner (policy.stuck_image,
   cassini-2i57.27).

The pre-build (cassini-9rx5.41). A cold run spent 13-14 minutes building
images on every machine type (cassini-9rx5.8). A run's build is salesagent's
run_all_tests.sh: its creative-agent script, then `docker compose build` of
the runner profile, under COMPOSE_PROJECT_NAME=<wid> on the box's rootless
daemon (supervisor.run_environment). Its images are named per worktree,
sa-<wid>-*, so no tag carries over from an image; BuildKit's cache in that
daemon does, keyed by the Dockerfile's steps, the base images, and the
content of what they copy, not by the project or the tag. So the builder
fetches the commit the bake resolved and builds it the same way, once:
every layer before the source is copied (the uv sync of uv.lock, the
Playwright browser, the apt steps, the base images) is cached for a run
whose lock files match, and the cache mounts (uv's downloads) for one whose
lock files moved. The profile's repository is public and fetched
anonymously, and the checkout of it is removed: nothing the pre-build
leaves holds a credential. Cassini's own source is not public -- the bake
ships it to the builder over ssh, and the tree leaves the builder once the
image is built and stamped -- and the seal runs after both.

What is pre-built is the repository's to say (cassini-2i57.17): the
profile's `[tool.cassini.bake]` table (profile.Bake, salesagent's in
cassini/profiles/salesagent.toml) names the repository, the branch, the
build inputs and the build steps, where this module and
scripts/fleet-cron.sh each held salesagent's as literals (the review's
AR-08, LR-05, DRY-23). The bake resolves the branch's head and the digest of
its inputs itself (resolve_source: the repository read through the
command's ports.SourceReader, the digest by inputs_digest, the one
implementation), so `cassini fleet bake --if-changed` by hand and the cron's
tick decide the same. The guest checks the commit against its checkout
before it builds, so the image's `cassini.salesagent-commit` and
`cassini.salesagent-inputs` labels state what it holds. The builder's steps
are cassini/fleet/bake.sh, a packaged resource beside cloud-init.yaml.

The supervisor image too (cassini-2i57.19): every fresh server built it at
its first run, 78-96 s (the Hetzner investigation of 2026-11-23), because
the bake pre-built the repository it tests but not the image that runs the
run. A launch builds that image from the client's checkout of cassini's
main (srccache's clone, fingerprinted by cassini/fingerprint.py and stamped
on the image as `cassini.src-fingerprint`, images.assert_image_matches_source),
so the bake builds it the same way once, on the builder: resolve_supervisor
reads that checkout and its fingerprint through the command's
ports.SupervisorReader (fleet/source.py, over the same clone a launch's
check reads), and the bake itself ships the tree to the builder over ssh
and runs the launch's own build on its rootless daemon
(ports.SupervisorBuild, fleet/source.py: the tree by rsync through sync.py,
the command through runtime._run_remote, both addressed by the builder's ssh
alias, which this module writes into the fleet's ssh configuration beside
the pool's servers when it creates the builder). The repository is private,
so the builder cannot fetch the commit itself -- and no credential enters
it: the guest's step only waits for the image and refuses one whose stamp
is not the named fingerprint, so a failed build never powers the builder
off and nothing is imaged. A first run whose client's main is the baked one
finds the image current and builds nothing; one whose client holds any
other main rebuilds it, as the launch's own check already did: the reuse is
the fingerprint check's, never a tag's, so it cannot serve a wrong
supervisor.

The rebake (cassini-9rx5.41). `--if-changed`, the cron's hourly tick, bakes
nothing while the pool's newest ready image already holds the inputs, nor
while a bake of these inputs in this pool failed (ports.BakeAttempts, kept
on the machine that bakes), so a broken branch costs one builder a week and
not one an hour; a bake without it, the weekly tick, tries them again. A
failed attempt is an applied bake whose builder create could have billed
and that got no image. A failed capacity request can be retried on the next
tick. A signal stop leaves the attempt record alone. An image baked, or a
pool found up to date, forgets the pool's failures.

Labels are the inventory here as everywhere in the fleet. The builder is
`cassini.fleet=builder`, never `ephemeral`, so reconcile never places on,
probes, or reaps it; images are `cassini.fleet=image`. Nothing without those
labels and the pool's `cassini.pool` is touched. The words are
fleet/domain.py's (FleetValue, Selector, the status words, FLEET_USER) and
the rules fleet/policy.py's: which builder is stale and how long a bake may
own one (stale_builder, builder_budget, which reconcile's sweep asks too),
which images are pruned and which is newest (cassini-2i57.4).

Every mutation is a dry run unless `--apply`. Like reconcile.py, this module
reaches the outside only through a ports.CloudMutator, and deletes a
server only through the delete gate (fleet/gate.py). It returns what came
of each mutation (outcome.Outcome: the builder's deletion, each stale
builder's, each pruned image's); `cassini fleet bake`, in fleet/cli.py,
renders it and exits by fleet/exits.py (cassini-2i57.13: the command was
here, with its own copy of the exit codes, the review's LR-04 and CON-08).
"""

from __future__ import annotations

import enum
import hashlib
import re
import shlex
import signal
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from importlib import resources
from typing import Any, NoReturn

from cassini import profile
from cassini.fleet import cloudinit, domain, gate, inventory, outcome, policy, service
from cassini.fleet import context as context_mod
from cassini.fleet.config import FleetConfig, FleetConfigError
from cassini.fleet.context import FleetContext
from cassini.fleet.credentials import Credentials
from cassini.fleet.domain import (
    CREATED_AT_LABEL,
    DEADLINE_LABEL,
    FLEET_LABEL,
    FLEET_USER,
    POOL_LABEL,
    CloudServer,
    FleetValue,
    Pool,
    Provider,
    Selector,
    ServerRequest,
)
from cassini.fleet.outcome import DONE, Outcome, describe
from cassini.fleet.phases import Reported
from cassini.fleet.ports import (
    BakeAttempts,
    CloudImage,
    CloudMutator,
    CloudReader,
    OutOfCapacity,
    SourceUnreadable,
    SupervisorBuild,
    SupervisorSource,
)
from cassini.fleet.sweep import StaleBuilder

# The base the builder boots: the release the cloud-init was validated on
# (cassini-9rx5.11), and the AppArmor 4.0 ABI its rootless profile names.
# On Hetzner a system image name; on AWS Canonical's SSM parameter for its
# current Ubuntu 24.04 AMI, the one the IAM policy lets the fleet read
# (UbuntuImageLookup, ssm:GetParameter on /aws/service/canonical/*).
BASE_IMAGE = "ubuntu-24.04"
AWS_BASE_IMAGE = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
DEFAULT_KEEP = 3
# How long the builder may take to power itself off, and then the snapshot
# to be written (policy.BAKE_TIMEOUT_S). The manual run's cold provisioning
# plus pulls took well under 45 minutes; the pre-build adds a cold build,
# 13-14 minutes on the fleet's largest types and longer on a builder of the
# pool's smallest (cassini-9rx5.41). A bake past it has failed.
DEFAULT_TIMEOUT_S = policy.BAKE_TIMEOUT_S
# The longest --timeout-minutes may ask for (policy.MAX_BAKE_TIMEOUT_S).
MAX_TIMEOUT_S = policy.MAX_BAKE_TIMEOUT_S
_POLL_S = 15.0
# What a bake spends outside its two waits, at most (policy.builder_budget).
DEADLINE_SLACK_S = policy.DEADLINE_SLACK_S
# A builder that has started, in the rows its adapter maps its provider's
# status to (phases.Reported, cassini-2i57.23): booting, running, or in a
# status with no row (Hetzner's and EC2's `stopping` among them, on the way
# to its own power-off).
_UP = frozenset({Reported.BOOTING, Reported.ACTIVE, Reported.UNKNOWN})
# A builder that reports any of these cannot seal its disk:
# being deleted, failed, or gone. Nor did one its provider took back
# (CloudServer.reclaimed; builders are on-demand), or one stopped by
# anything but its own operating system (off, and not CloudServer.self_off:
# EC2 says why it stopped). Its disk is not known to be sealed, so it is
# never imaged, and the bake does not wait on it.
_ENDED = frozenset({Reported.DELETING, Reported.FAILED, Reported.GONE})


def _sealed(builder: CloudServer) -> bool:
    """Whether a started builder powered itself off: what the bake images."""
    return builder.reported is Reported.OFF and builder.self_off and not builder.reclaimed


# The builder's step and the pre-build it runs (cassini-2i57.17): a packaged
# resource beside cloud-init.yaml, its `##` lines its own documentation.
_STEP = "bake.sh"
_STEP_DOC = re.compile(r"##( |$)")
_STEP_PLACEHOLDER = re.compile(r"__[A-Z_]+__")
# Under /run, a tmpfs: it gates this boot's power-off and is never baked in.
# The step touches it last, and the power-off waits for it.
_BAKED_MARKER = "/run/cassini-fleet-bake-ok"
# The quoted here-document the step writes the pre-build with: no build step
# may be this line, or the pre-build would end there.
_PREBUILD_END = "CASSINI_PREBUILD"
# An image reference a shell reads as one word: registry/name:tag@digest.
_IMAGE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*")
# A profile's name as the pre-build's checkout directory and its messages
# take it: one plain word.
_PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# The image's record of what it holds: the commit and its inputs digest.
# Salesagent's names, kept for the images already labelled with them.
COMMIT_LABEL = "cassini.salesagent-commit"
INPUTS_LABEL = "cassini.salesagent-inputs"
# A git object id as git prints it (SHA-1): it fits a Hetzner label value
# (63 characters) and is one word to a shell.
_OBJECT_ID = re.compile(r"[0-9a-f]{40}")
# The image fingerprint's own form (cassini/fingerprint.py): sha256's first
# 16 hex characters, one word to a shell and to the label check below.
_FINGERPRINT = re.compile(r"[0-9a-f]{16}")


class _Failed(outcome.Said, RuntimeError):
    """One step of the bake did not complete; the message says which."""


class _Stopped(outcome.Said, BaseException):
    """A signal asked the bake to stop; its builder is still deleted.

    A BaseException, as KeyboardInterrupt is, so the `except Exception`
    around each provider call (a refused create, a delete that failed) does
    not take a stop for one more failure and carry on (the review's PP-01).
    The bake catches it by name where it means to stop."""


@dataclass(frozen=True)
class Source:
    """What a bake pre-builds (module docstring): a commit of the
    repository a profile's `[tool.cassini.bake]` names, the digest of its
    build inputs (inputs_digest), the recipe itself, and the profile's
    name. resolve_source() makes one from the branch's head; a test may
    hand bake() one of its own. The guest checks the commit before it
    builds."""

    commit: str
    inputs: str
    recipe: profile.Bake
    profile: str


def inputs_digest(paths: Sequence[str], objects: Mapping[str, str]) -> str:
    """The digest of a commit's build inputs: git's blob hash (SHA-1 of
    `blob <length>` and a NUL before the text) of one `<path> <object id>`
    line per path, in the profile's order, `missing` for a path the
    commit does not hold (`objects`, ports.SourceTree's).

    The one implementation (cassini-2i57.17). scripts/fleet-cron.sh, the
    builder's step and a test each computed it before, the first two in
    shell (`printf '%s %s\\n' "$path" "$(git rev-parse ...)" | git
    hash-object --stdin`), so an image labelled then holds this value.
    """
    text = "".join(f"{path} {objects.get(path, 'missing')}\n" for path in paths).encode()
    return hashlib.sha1(b"blob %d\0" % len(text) + text, usedforsecurity=False).hexdigest()


def resolve_source(ctx: FleetContext) -> Source:
    """The source a bake pre-builds now: the head of the branch the bake's
    profile names (profile.for_bake), read through the command's source
    reader, and the digest of its build inputs.

    Raises profile.ProfileError for a profile with no bake, or a malformed
    one, and ports.SourceUnreadable for a repository that cannot be read.
    """
    declared = profile.for_bake()
    recipe = declared.bake
    if recipe is None:
        # for_bake() returns only a profile that declares one.
        raise profile.ProfileError(f"profile in {declared.source} declares no [tool.cassini.bake] table")
    tree = ctx.source.read(declared.name, recipe.repo, recipe.branch, recipe.inputs)
    return Source(
        commit=tree.commit, inputs=inputs_digest(recipe.inputs, tree.objects), recipe=recipe, profile=declared.name
    )


def resolve_supervisor(ctx: FleetContext) -> SupervisorSource:
    """The supervisor image's source (module docstring): the checkout of
    the cassini main this machine's source cache holds, and that tree's
    image fingerprint, read through the command's port (fleet/source.py,
    over the same clone a launch's own fingerprint check reads). The bake
    ships that checkout to the builder over ssh and builds the image from
    it, stamped with that fingerprint.

    Raises ports.SourceUnreadable when the clone can be neither refreshed
    nor read.
    """
    return ctx.supervisor.read()


def _source_refusal(source: Source | None) -> str | None:
    """Why `source` cannot be baked, or None. The commit, the digest and
    the profile's name go into the builder's shell script, and the first
    two onto the image as labels; the build steps into a here-document."""
    if source is None:
        return "the bake has no source: no profile named what it pre-builds"
    wrong = [
        f"{what} {value!r}"
        for what, value in (("commit", source.commit), ("build inputs digest", source.inputs))
        if not _OBJECT_ID.fullmatch(value)
    ]
    if wrong:
        return f"the bake's {' and '.join(wrong)} is not a full git object id (40 lowercase hex characters)"
    if not _PROFILE_NAME.fullmatch(source.profile):
        return f"profile name {source.profile!r} is not one plain word, as the builder's checkout is named"
    if _PREBUILD_END in source.recipe.build:
        return f"profile {source.profile}'s build steps hold the line {_PREBUILD_END}, which ends the pre-build"
    return None


def _supervisor_refusal(supervisor: SupervisorSource | None) -> str | None:
    """Why the supervisor image's source cannot be baked, or None (None when
    the caller gave none: nothing to check). The fingerprint goes into the
    builder's shell script, into the pattern its label check greps for, and
    into the build the bake itself drives."""
    if supervisor is None:
        return None
    if not _FINGERPRINT.fullmatch(supervisor.fingerprint):
        return (
            f"the supervisor's fingerprint {supervisor.fingerprint!r} is not the image fingerprint's "
            "form (16 lowercase hex characters, fingerprint.py)"
        )
    return None


def _step(images: Sequence[str], source: Source, kernel_args: Sequence[str], supervisor: SupervisorSource) -> str:
    """The builder's last runcmd step (cassini/fleet/bake.sh), filled in:
    the pool's kernel arguments into the image's grub configuration
    (kernel_args_for; none leaves it untouched), the pool's pulls into the
    runner's daemon, the pre-build of `source` with the profile's build
    steps, and the wait for the supervisor image of `supervisor` (module
    docstring: the bake builds it over ssh, the step checks its stamp)."""
    template = resources.files("cassini.fleet").joinpath(_STEP).read_text()
    lines = [line for line in template.splitlines() if not _STEP_DOC.match(line)]
    values = {
        "__FLEET_USER__": FLEET_USER,
        "__KERNEL_ARGS__": " ".join(kernel_args),
        "__PREPULL_IMAGES__": " ".join(images),
        "__PREBUILD_END__": _PREBUILD_END,
        "__NAME__": source.profile,
        "__REPO__": shlex.quote(source.recipe.repo),
        "__COMMIT__": source.commit,
        "__BUILD__": "\n".join(source.recipe.build),
        "__BAKED_MARKER__": _BAKED_MARKER,
        "__SUPERVISOR_FINGERPRINT__": supervisor.fingerprint,
    }
    text = "\n".join(lines)
    left = set(_STEP_PLACEHOLDER.findall(text)) ^ set(values)
    if left:
        # A packaging defect: a placeholder the step holds and nothing fills,
        # or one filled that the step never holds.
        raise RuntimeError(f"cassini/fleet/{_STEP} and bake.py disagree on {sorted(left)}")
    # One pass, so a filled-in value that happens to spell a placeholder (a
    # build step) is never filled again.
    return _STEP_PLACEHOLDER.sub(lambda match: values[match.group(0)], text)


def _prepull_refusal(pool: Pool) -> str | None:
    unsafe = [image for image in pool.prepull_images if not _IMAGE_REF.fullmatch(image)]
    if not unsafe:
        return None
    return (
        f"pool {pool.name}'s prepull_images holds {unsafe!r}, not an image name: the names go into the "
        "builder's shell script as they are"
    )


def base_image_for(pool: Pool) -> str:
    """The image a builder for `pool` boots unless --base-image names one."""
    return AWS_BASE_IMAGE if pool.provider is Provider.AWS else BASE_IMAGE


# The arguments a provider's images add to the kernel command line
# (cassini-2i57.20). Only a boot applies one, so the builder's step writes
# them into the image's grub configuration (cassini/fleet/bake.sh), and a
# provider with no entry gets none: its image's boot configuration is left
# as the base image has it. Plain words, never configuration: the step puts
# them in single quotes and in a grep pattern as they are.
#
# Hetzner: spec_rstack_overflow=off, the owner's decision of 2026-11-23.
# Hetzner's host gives its Zen 3 guests no microcode for the cheap SRSO
# mitigation, so the guest kernel falls back to Safe RET on every kernel
# return (`spec_rstack_overflow:Vulnerable: Safe RET, no microcode`,
# docs/fleet-measurements/2026-11-22/hz-inv-bench-hetzner-asis.txt:33).
# Off alone, retpolines and every other mitigation kept
# (hz-inv-bench-hetzner-srso-off.txt:1, `vuln srso: Vulnerable; spectre_v2:
# Mitigation: Retpolines`), came within 1.5% of mitigations=off and cut a
# fresh ccx63 run about 15%. The accepted risk: code in the guest could in
# principle read guest kernel memory, but the tests already run as a user
# with passwordless sudo, so it reaches nothing new. The parameter, at
# torvalds/linux v6.8 (e8f897f4afef0031fe618a8e94127a0934896aba, the
# 6.8.0 kernel Hetzner's ubuntu-24.04 boots):
# Documentation/admin-guide/kernel-parameters.txt:6094-6097
# `spec_rstack_overflow=` `[X86] Control RAS overflow mitigation on AMD Zen
# CPUs` `off - Disable mitigation`; arch/x86/kernel/cpu/bugs.c:2413-2416
# returns before reading it on a CPU without X86_BUG_SRSO, so a non-Zen type
# boots as before.
# AWS: none. Its host mitigates SRSO itself (`Mitigation: IBPB on VMEXIT
# only`, hz-inv-bench-aws-m8azn12.txt:35). Azure, once its adapter lands
# (cassini-2i57.29): none until its hosts are measured.
KERNEL_ARGS: Mapping[Provider, tuple[str, ...]] = {Provider.HETZNER: ("spec_rstack_overflow=off",)}


def kernel_args_for(pool: Pool) -> tuple[str, ...]:
    """The arguments `pool`'s images boot with beyond the base image's own
    (KERNEL_ARGS): none for a provider without an entry."""
    return KERNEL_ARGS.get(pool.provider, ())


def _fixed(pool: Pool, base_image: str) -> bool:
    """Whether the pool's `image` names an image its provider resolves as
    that one image, not as the newest one with that description: a Hetzner
    id, an AMI id or an SSM parameter (aws.py `_image`), or the base."""
    if pool.image == base_image:
        return True
    if pool.provider is Provider.AWS:
        return pool.image.startswith(("ami-", "/"))
    return pool.image.isdigit()


def _refusal(pool: Pool, base_image: str) -> str | None:
    """Why this pool cannot be baked as configured, or None."""
    if _fixed(pool, base_image):
        return (
            f"pool {pool.name}'s image {pool.image!r} names a fixed image, and the snapshot takes it as its "
            "description, so it would shadow that image; set it to the snapshot's own name, such as 'cassini-box'"
        )
    return _prepull_refusal(pool)


def builder_user_data(
    pool: Pool,
    name: str,
    source: Source,
    supervisor: SupervisorSource,
    credentials: Credentials | None = None,
) -> str:
    """The cloud-init the builder called `name` boots with: the fleet's
    own, with the bake's step (cassini/fleet/bake.sh) appended to its
    runcmd and the power-off that step gates. The step writes the pool's
    kernel arguments into the image's boot configuration
    (kernel_args_for), pre-builds `source`, and waits for the supervisor
    image of `supervisor` -- built by the bake itself, over ssh, from the
    tree it resolved -- refusing one without the named stamp (module
    docstring).
    Holds the Tailscale auth key and the Hetzner token, like
    cloudinit.user_data(), read through `credentials` (the command's
    reader); the step's seal removes both from the disk the snapshot is
    taken of.

    Raises what cloudinit.user_data() raises, and ValueError for a pool whose
    pre-pull list a shell would misread, a `source` the step cannot carry
    (_source_refusal), or a `supervisor` of a form its script cannot carry
    (_supervisor_refusal).
    """
    refusal = _prepull_refusal(pool) or _source_refusal(source) or _supervisor_refusal(supervisor)
    if refusal is not None:
        raise ValueError(refusal)
    base = cloudinit.user_data(pool, name, credentials)
    top_level = [line.split(":", 1)[0] for line in base.splitlines() if re.match(r"[a-z_]+:", line)]
    if top_level[-1:] != ["runcmd"]:
        # A packaging defect: the step below is appended as runcmd items.
        raise RuntimeError("cassini/fleet/cloud-init.yaml must end with its runcmd list")
    tail = [
        "  # cassini fleet bake (cassini-9rx5.6): pre-pull, pre-build (cassini-9rx5.41), check, seal.",
        "  - - sh",
        "    - -ec",
        "    - |",
        *(
            f"      {line}"
            for line in _step(pool.prepull_images, source, kernel_args_for(pool), supervisor).splitlines()
            if line
        ),
        "power_state:",
        "  mode: poweroff",
        "  delay: now",
        "  message: cassini fleet bake done, powering off for the snapshot",
        f"  condition: [test, -f, {_BAKED_MARKER}]",
    ]
    return base.rstrip("\n") + "\n" + "\n".join(tail) + "\n"


@dataclass(frozen=True)
class Plan:
    """What an applied bake does, decided from one listing."""

    pool: Pool
    # The builder, without its user_data: that holds the auth key and the
    # Hetzner token, and is rendered only to create it.
    builder: ServerRequest
    description: str
    image_labels: Mapping[str, str]
    keep: int
    # The pool's images an applied bake would delete: ready ones past
    # --keep, oldest last, failed ones, and ones stuck in writing.
    would_prune: tuple[CloudImage, ...]
    # Builders a killed bake left, older than any live bake can be.
    stale_builders: tuple[CloudServer, ...]
    # What it pre-builds, None when nothing named it (the bake is then
    # refused).
    source: Source | None = None
    # The pool's newest ready image, and whether it already holds the
    # source's build inputs: the first thing --if-changed asks.
    newest: CloudImage | None = None
    up_to_date: bool = False
    # When a bake of the source's inputs in this pool failed (this
    # machine's ports.BakeAttempts), or None: the second (cassini-2i57.17).
    failed_attempt: datetime | None = None


class Skip(str, enum.Enum):
    """Why --if-changed baked nothing (cassini-2i57.17)."""

    # The pool's newest ready image holds the source's build inputs.
    UP_TO_DATE = "up-to-date"
    # A bake of these inputs in this pool failed, and no bake without
    # --if-changed has tried them since.
    FAILED_ATTEMPT = "failed-attempt"


@dataclass(frozen=True)
class Pruned:
    """One of the pool's images the bake asked the provider to delete, and
    what came of it."""

    image: CloudImage
    outcome: Outcome


@dataclass(frozen=True)
class Baked:
    applied: bool
    plan: Plan | None = None
    builder: CloudServer | None = None
    image: CloudImage | None = None
    # What came of the builder's deletion: None when no builder was created;
    # DONE; kept, the gate found it no longer the pool's builder; or failed,
    # and it bills until it is deleted.
    builder_outcome: Outcome | None = None
    # Each stale builder a killed bake left that this bake asked the gate to
    # delete, with what came of it.
    swept: tuple[StaleBuilder, ...] = ()
    # Each old image this bake asked the provider to delete.
    pruned: tuple[Pruned, ...] = ()
    # Why no image was baked, or why the bake was refused.
    error: str | None = None
    # The bake refused before it created anything (`error` says why): no
    # profile names what it pre-builds, or not in a form the builder's
    # script can carry; a fixed image; a pre-pull that is no image name.
    # exits.REFUSED, not FAILED.
    refused: bool = False
    # What could not be cleaned up, each naming the resource still billed.
    leftovers: tuple[str, ...] = ()
    # Why --if-changed created nothing, or None.
    skipped: Skip | None = None
    # The builder create could have billed: without an image, this is a
    # failed attempt (module docstring).
    create_may_bill: bool = False
    # A signal or Ctrl-C ended it: no failed attempt, whatever it got.
    stopped: bool = False
    # Why this machine's record of failed attempts could not be read or
    # written, or None. Said, and the exit stays the bake's own.
    unrecorded: str | None = None

    @property
    def builder_deleted(self) -> bool:
        return self.builder_outcome == DONE

    @property
    def failed(self) -> bool:
        return (self.error is not None and not self.refused) or bool(self.leftovers)


def _prunable(
    pool: Pool, images: Sequence[CloudImage], keep: int, new: str | None, now: datetime
) -> tuple[CloudImage, ...]:
    """The pool's images this bake deletes at `now` (policy.prunable): its
    ready ones past the newest `keep`, counting the image this bake makes
    (`new`) as the newest, then every one the provider gave up writing, and
    every one stuck in writing."""
    by_id = {image.id: image for image in images}
    facts = [domain.image_facts(image, FleetValue.IMAGE, pool.name) for image in images]
    return tuple(by_id[f.id] for f in policy.prunable(facts, keep, new, now))


def _newest_ready(pool: Pool, images: Sequence[CloudImage]) -> CloudImage | None:
    """The image the pool's next server boots: its newest ready one
    (policy.newest_ready)."""
    newest = policy.newest_ready([domain.image_facts(image, FleetValue.IMAGE, pool.name) for image in images])
    return next((image for image in images if newest is not None and image.id == newest.id), None)


def chosen_pool(name: str | None = None, config: FleetConfig | None = None) -> Pool:
    """The pool a bake makes an image for: the one called `name`, or else
    the first Hetzner pool (cassini-9rx5.18), or else the first pool. Either
    provider's pool can be baked (cassini-9rx5.39).

    `config` is the command's (context.build() reads one when None).
    Raises FleetNotConfigured, and FleetConfigError for a configuration with
    no pool or no pool called `name`.
    """
    cfg = config if config is not None else context_mod.build().config
    if not cfg.pools:
        raise FleetConfigError(f"{cfg.path} declares no [[pool]]: there is no pool to bake an image for")
    if name is not None:
        pool = next((p for p in cfg.pools if p.name == name), None)
        if pool is None:
            names = ", ".join(p.name for p in cfg.pools)
            raise FleetConfigError(f"{cfg.path} declares no pool {name}; its pools: {names}")
    else:
        pool = next((p for p in cfg.pools if p.provider is Provider.HETZNER), cfg.pools[0])
    return pool


def plan(
    *,
    pool_name: str | None = None,
    keep: int = DEFAULT_KEEP,
    server_types: Sequence[str] = (),
    base_image: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    source: Source | None = None,
    supervisor: SupervisorSource | None = None,
    provider: CloudReader | None = None,
    now: datetime | None = None,
    context: FleetContext | None = None,
) -> tuple[Plan, str | None]:
    """The bake's plan for the pool chosen_pool(pool_name) picks,
    pre-building `source` and the supervisor image of `supervisor`, and why
    it must not run (None when it may).

    Raises what chosen_pool() raises, whatever the provider raises for a
    listing, and OSError when the record of failed attempts cannot be read.
    `context` is the command's (one is built when None).
    """
    ctx = context_mod.resolve(context)
    pool = chosen_pool(pool_name, ctx.config)
    base_image = base_image or base_image_for(pool)
    now = now or datetime.now(timezone.utc)
    provider = provider or ctx.providers(pool)
    stamp = policy.stamp_label(now)
    # A bake lasts at most its two waits plus the calls around them (the sweep,
    # the create, CreateImage, a poll past each wait), which DEADLINE_SLACK_S
    # covers; a builder past that is one whose bake was killed before it could
    # delete it. Without the slack, a bake still in its ready wait a minute past
    # two timeouts would see reconcile sweep its builder before its image is
    # available.
    budget = policy.builder_budget(timeout_s)
    builder = ServerRequest(
        name=f"bake-{pool.name}-{stamp}",
        server_types=tuple(server_types) or pool.server_types,
        locations=pool.locations,
        image=base_image,
        labels={
            FLEET_LABEL: FleetValue.BUILDER.value,
            POOL_LABEL: pool.name,
            CREATED_AT_LABEL: stamp,
            DEADLINE_LABEL: policy.stamp_label(now + budget),
            domain.CREATOR_LABEL: context_mod.system_creator("bake").identifier,
        },
        ssh_keys=pool.ssh_keys,
        firewalls=pool.firewalls,
    )
    # The sweep's own rule (domain.stale_builder), the pool's term included:
    # a listing that returned another pool's builder must not have this bake
    # delete one whose own bake is still running (cassini-2i57.4). Nor is a
    # builder without a readable deadline judged by this bake's budget,
    # which may be shorter than its own bake's (cassini-2i57.27).
    stale = tuple(
        s
        for s in provider.list_servers(Selector.of(FleetValue.BUILDER, pool.name))
        if domain.stale_builder(s, pool.name, now)
    )
    refusal = _refusal(pool, base_image) or _source_refusal(source) or _supervisor_refusal(supervisor)
    image_labels = {FLEET_LABEL: FleetValue.IMAGE.value, POOL_LABEL: pool.name, CREATED_AT_LABEL: stamp}
    if source is not None and refusal is None:
        image_labels |= {COMMIT_LABEL: source.commit, INPUTS_LABEL: source.inputs}
    images = provider.list_images(Selector.of(FleetValue.IMAGE, pool.name))
    newest = _newest_ready(pool, images)
    try:
        failed_attempt = (
            None if source is None or refusal is not None else ctx.attempts.failed_at(pool.name, source.inputs)
        )
    except OSError as exc:
        raise OSError(f"the record of failed bakes in pool {pool.name} could not be read: {describe(exc)}") from exc
    the_plan = Plan(
        pool=pool,
        builder=builder,
        description=pool.image,
        image_labels=image_labels,
        keep=keep,
        would_prune=_prunable(pool, images, keep, None, now),
        stale_builders=stale,
        source=source,
        newest=newest,
        up_to_date=source is not None and newest is not None and newest.labels.get(INPUTS_LABEL) == source.inputs,
        failed_attempt=failed_attempt,
    )
    return the_plan, refusal


class _Signals:
    """SIGTERM and SIGHUP while a bake may create or holds a builder: by
    default either one ends the process without its clean-up.

    The first one raises _Stopped where the bake is, so it creates nothing
    more and runs its clean-up. Every one is recorded (`stopped`), and
    during the clean-up (cleaning()) none raises, so the delete it arrives
    in goes through. Once the clean-up is over the process's own handlers
    are back, and the next signal ends it, as it would have without the
    bake (cassini-2i57.9, the review's PP-01: every signal after a first one
    used to be ignored for the rest of the bake, a first one that a handler
    swallowed included). Only the main thread can set handlers; elsewhere
    nothing changes."""

    def __init__(self) -> None:
        self._fired: list[int] = []
        self._cleaning = False
        self._previous: dict[int, Any] = {}

    def __enter__(self) -> _Signals:
        if threading.current_thread() is threading.main_thread():
            wanted = [s for s in (signal.SIGTERM, getattr(signal, "SIGHUP", None)) if s is not None]
            self._previous = {s: signal.signal(s, self._stop) for s in wanted}
        return self

    def __exit__(self, *exc: object) -> None:
        self._restore()

    def _stop(self, signum: int, frame: Any) -> None:
        self._fired.append(signum)
        if self._cleaning or len(self._fired) > 1:
            return
        raise _Stopped(f"stopped by {signal.Signals(signum).name}")

    def _restore(self) -> None:
        previous, self._previous = self._previous, {}
        for s, handler in previous.items():
            signal.signal(s, handler)

    @contextmanager
    def cleaning(self) -> Iterator[None]:
        """The clean-up: a signal is recorded and raises nothing; the
        process's own handlers are back once it is over."""
        self._cleaning = True
        try:
            yield
        finally:
            self._restore()

    @property
    def stopped(self) -> str | None:
        """`stopped by SIGTERM`, naming the first signal, or None."""
        return f"stopped by {signal.Signals(self._fired[0]).name}" if self._fired else None


class _Waiter:
    """Polls the provider until a deadline, on an injectable clock."""

    def __init__(
        self,
        provider: CloudReader,
        pool: Pool,
        timeout_s: float,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        progress: Callable[[str], None],
    ) -> None:
        self.provider, self.pool, self.timeout_s = provider, pool, timeout_s
        self.clock, self.sleep, self.progress = clock, sleep, progress
        self._started = False

    def current(self, builder: CloudServer) -> CloudServer | None:
        """Read the builder and stop on a terminal state, even before it ran."""
        current = next(
            (
                s
                for s in self.provider.list_servers(Selector.of(FleetValue.BUILDER, self.pool.name))
                if s.id == builder.id
            ),
            None,
        )
        if current is not None:
            self._started = self._started or current.reported in _UP
            if current.reported in _ENDED or current.reclaimed:
                self._unsealed(current)
        return current

    @staticmethod
    def _unsealed(builder: CloudServer) -> NoReturn:
        raise _Failed(
            f"builder {builder.name} (server {builder.id}) went {builder.status} without powering itself "
            "off: something other than its own operating system stopped or ended it, so its disk is not "
            "known to be sealed; nothing was imaged"
        )

    def powered_off(self, builder: CloudServer) -> CloudServer:
        """Until the provider lists the builder as off after it has run: the
        power-off its cloud-init does only once the bake step succeeded.
        Raises _Failed at once for a builder that went any other way down."""
        deadline = self.clock() + self.timeout_s
        last = None
        while True:
            current = self.current(builder)
            if current is None:
                raise _Failed(f"builder {builder.name} (server {builder.id}) is no longer listed by the provider")
            if current.status != last:
                self.progress(f"builder {builder.name}: {current.status}")
                last = current.status
            if self._started and current.reported is Reported.OFF:
                if _sealed(current):
                    return current
                self._unsealed(current)
            if self.clock() >= deadline:
                raise _Failed(
                    f"builder {builder.name} (server {builder.id}) did not power itself off within "
                    f"{self.timeout_s / 60:.0f} minutes (status {current.status}): its cloud-init failed "
                    "or ran long; nothing was snapshotted"
                )
            self.sleep(_POLL_S)

    def ready(self, image: CloudImage) -> CloudImage:
        deadline = self.clock() + self.timeout_s
        while True:
            current = next(
                (
                    i
                    for i in self.provider.list_images(Selector.of(FleetValue.IMAGE, self.pool.name))
                    if i.id == image.id
                ),
                None,
            )
            if current is None:
                raise _Failed(f"snapshot {image.id} is no longer listed by the provider")
            if current.ready:
                return current
            if current.failed:
                # It will never be ready (cassini-9rx5.41): waiting out the
                # timeout would only bill the builder longer.
                raise _Failed(f"the provider gave up writing snapshot {image.id}; it will never be ready")
            if self.clock() >= deadline:
                raise _Failed(f"snapshot {image.id} was not ready within {self.timeout_s / 60:.0f} minutes")
            self.sleep(_POLL_S)


# What a leftover builder line tells the operator to do.
_DELETE_IT = "delete it by hand, or the controller's `cassini fleet reconcile --apply` sweeps it once stale"


def _delete_builder(
    provider: CloudMutator, pool: Pool, server: CloudServer, clock: gate.Clock, ctx: FleetContext, *, own: bool
) -> tuple[Outcome, str | None]:
    """Delete one builder through the delete gate (gate.delete_builder,
    cassini-2i57.9): what came of it, and the line that says it still bills,
    or None. A stale one the gate kept because a bake owns it again bills
    nobody it should not. A stop (_Stopped) passes through."""
    what = "builder" if own else "stale builder"
    said = gate.delete_builder(server, pool, provider, clock, own=own)
    if isinstance(said, gate.Deleted):
        failures = []
        try:
            service.remember_billing_builder_deletion(ctx, pool, said, original=server if own else None)
        except (OSError, ValueError) as exc:
            failures.append(f"deleted {what} {server.name}, but its billing evidence could not be journalled: {exc}")
        try:
            service.forget_builder_ssh(server.id)
        except OSError as exc:
            failures.append(f"deleted {what} {server.name}, but its SSH alias could not be removed: {exc}")
        return DONE, "; ".join(failures) or None
    if isinstance(said, gate.Kept):
        kept = outcome.kept(said.why, said.reason)
        if not own:
            return kept, None
        return kept, f"{what} {server.name} (server {server.id}) was NOT deleted: {said.why}; {_DELETE_IT}"
    return outcome.failed(said.why), (
        f"{what} {server.name} (server {server.id}) was NOT deleted and bills until it is: {said.why}; {_DELETE_IT}"
    )


def bake(
    *,
    apply: bool = False,
    pool_name: str | None = None,
    keep: int = DEFAULT_KEEP,
    server_types: Sequence[str] = (),
    base_image: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    source: Source | None = None,
    supervisor: SupervisorSource | None = None,
    build: SupervisorBuild | None = None,
    if_changed: bool = False,
    provider: CloudMutator | None = None,
    now: datetime | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    on_progress: Callable[[str], None] | None = None,
    context: FleetContext | None = None,
) -> Baked:
    """Plan the bake, and with `apply` carry it out (module docstring).

    `source` is what the bake pre-builds; when None it is resolved from the
    bake's profile now (resolve_source), after the pool is chosen, so a
    configuration error is said before anything is read: a profile that
    names no bake is a refusal, a repository that cannot be read a
    failure, each in the result. `supervisor` is the supervisor image's
    source (resolve_supervisor when None), read the same way: a cassini
    whose source cache can be neither refreshed nor read is a failure. With
    `if_changed`, nothing is done while the pool's newest ready image holds
    the source's build inputs, nor while a bake of them in this pool
    failed. An applied bake records a failed attempt, or forgets the
    pool's (module docstring).

    Raises what plan() raises, and what cloudinit.user_data() raises for the
    builder's cloud-init, before anything is created. Every later failure is
    in the result: `error` for the bake, `leftovers` for what is still billed.
    """
    ctx = context_mod.resolve(context)
    provider = provider or ctx.providers(chosen_pool(pool_name, ctx.config))
    # The delete gate's clock: the time given, or the wall clock at each read.
    given = now
    deleting: gate.Clock = (lambda: given) if given is not None else (lambda: datetime.now(timezone.utc))
    # The plan's time. The prune, hours later, judges a stuck image at it
    # too: an earlier time never prunes an image sooner.
    now = now or datetime.now(timezone.utc)
    if source is None:
        try:
            source = resolve_source(ctx)
        except profile.ProfileError as exc:
            return Baked(apply, error=str(exc), refused=True)
        except SourceUnreadable as exc:
            return Baked(apply, error=str(exc))
    if supervisor is None:
        try:
            supervisor = resolve_supervisor(ctx)
        except SourceUnreadable as exc:
            return Baked(apply, error=str(exc))
    build = build if build is not None else ctx.supervisor_build
    the_plan, refusal = plan(
        pool_name=pool_name,
        keep=keep,
        server_types=server_types,
        base_image=base_image,
        timeout_s=timeout_s,
        source=source,
        supervisor=supervisor,
        provider=provider,
        now=now,
        context=ctx,
    )
    if refusal is not None:
        return Baked(apply, the_plan, error=refusal, refused=True)
    if if_changed and the_plan.up_to_date:
        return _remembered(ctx.attempts, Baked(apply, the_plan, skipped=Skip.UP_TO_DATE), source, deleting)
    if if_changed and the_plan.failed_attempt is not None:
        return Baked(apply, the_plan, skipped=Skip.FAILED_ATTEMPT)
    # Rendered on a dry run too, so a missing key file is found before --apply.
    user_data = builder_user_data(the_plan.pool, the_plan.builder.name, source, supervisor, ctx.credentials)
    if not apply:
        return Baked(False, the_plan)
    progress = on_progress or (lambda line: None)
    done = _carry_out(
        the_plan,
        user_data,
        provider,
        keep,
        _Waiter(provider, the_plan.pool, timeout_s, clock, sleep, progress),
        deleting,
        now,
        supervisor,
        build,
        timeout_s,
        ctx,
    )
    return _remembered(ctx.attempts, done, source, deleting)


def _remembered(attempts: BakeAttempts, done: Baked, source: Source, clock: gate.Clock) -> Baked:
    """`done`, with this machine's record of failed attempts brought up to
    date: an applied bake that got an image, or found the pool up to date,
    forgets the pool's failures; one whose builder create could have billed
    and got no image records `source`'s inputs at `clock`'s time,
    unless a signal stopped it. Nothing else changes the record: a dry run,
    a refusal, a failure before the create (module docstring)."""
    if not done.applied or done.plan is None:
        return done
    pool = done.plan.pool.name
    try:
        if done.image is not None or done.skipped is Skip.UP_TO_DATE:
            attempts.clear(pool)
        elif done.create_may_bill and not done.stopped:
            attempts.record(pool, source.inputs, clock())
    except OSError as exc:
        return replace(done, unrecorded=f"the record of failed bakes in pool {pool} was not updated: {describe(exc)}")
    return done


def _builder_alias(provider: CloudMutator, pool: Pool, builder: CloudServer) -> str:
    """The builder's ssh alias, its Host block written into the fleet's ssh
    configuration beside the pool's own servers (service.write_ssh, the
    file's one writer, from this pool's listing with the builder added):
    the source the bake ships and the build it runs reach the builder the
    way every fleet machine is reached, by alias, with the pool's own user
    and key. The pool's servers keep their blocks; pools the listing does
    not name keep theirs."""
    servers = provider.list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))
    listing = inventory.Listing((pool,), tuple(domain.ephemeral_machine(s, pool) for s in servers), {})
    service.write_ssh(listing, created=(builder,))
    return domain.alias_for(builder.name)


def _carry_out(
    the_plan: Plan,
    user_data: str,
    provider: CloudMutator,
    keep: int,
    waiter: _Waiter,
    deleting: gate.Clock,
    now: datetime,
    supervisor: SupervisorSource,
    build: SupervisorBuild,
    timeout_s: float,
    ctx: FleetContext,
) -> Baked:
    """An applied bake of `the_plan`: the stale builders swept, the builder
    created from `user_data`, the supervisor image built on it by `build`
    (module docstring), the builder waited on, imaged, and deleted on every
    exit path, then the old images pruned."""
    pool = the_plan.pool
    progress = waiter.progress
    leftovers: list[str] = []
    swept: list[StaleBuilder] = []
    with _Signals() as signals:
        try:
            for stale in the_plan.stale_builders:
                came, failure = _delete_builder(provider, pool, stale, deleting, ctx, own=False)
                swept.append(StaleBuilder(pool.name, stale, came))
                if failure is not None:
                    leftovers.append(failure)
        except _Stopped as exc:
            return Baked(
                True,
                the_plan,
                swept=tuple(swept),
                error=f"{exc}; no builder created",
                leftovers=tuple(leftovers),
                stopped=True,
            )
        try:
            builder = provider.create_builder(replace(the_plan.builder, user_data=user_data))
        except _Stopped as exc:
            refused = (
                f"no builder created: {exc}; the create may have gone through, so list the servers labelled "
                f"{Selector.of(FleetValue.BUILDER, pool.name)} (the next bake sweeps one once stale)"
            )
            return Baked(
                True,
                the_plan,
                swept=tuple(swept),
                error=refused,
                leftovers=tuple(leftovers),
                create_may_bill=True,
                stopped=True,
            )
        except Exception as exc:  # noqa: BLE001 -- OutOfCapacity included: the bake's outcome
            refused = f"no builder created: {describe(exc)}"
            return Baked(
                True,
                the_plan,
                swept=tuple(swept),
                error=refused,
                leftovers=tuple(leftovers),
                create_may_bill=not isinstance(exc, OutOfCapacity),
            )
        image: CloudImage | None = None
        error: str | None = None
        stopped = False
        deleted: Outcome | None = None
        try:
            try:
                try:
                    service.remember_billing_builder(ctx, pool, builder)
                except OSError as exc:
                    leftovers.append(f"builder billing evidence could not be journalled: {exc}")
                # Inside the clean-up's guard: a stop while this line is
                # written must not leave the builder billing (the review of
                # cassini-2i57.9's merge).
                progress(
                    f"created builder {builder.name} (server {builder.id}, {builder.server_type} in {builder.location})"
                )

                # The supervisor image (module docstring): built on the
                # builder by the bake itself, while the builder's own step
                # waits for it and checks its stamp. A failure here fails
                # the bake, and the clean-up below deletes the builder.
                def check_builder() -> None:
                    # Newly created AWS instances can be absent while the
                    # listing catches up. Only a terminal row stops this wait.
                    waiter.current(builder)

                check_builder()
                alias = _builder_alias(provider, pool, builder)
                why = build.build(alias, supervisor, timeout_s=timeout_s, check_builder=check_builder)
                if why is not None:
                    raise _Failed(f"the supervisor image was not built on builder {builder.name}: {why}")
                sealed = waiter.powered_off(builder)
                try:
                    service.remember_billing_builder(
                        ctx,
                        pool,
                        replace(
                            builder,
                            created_at=sealed.created_at,
                            billing_dimensions={
                                **builder.billing_dimensions,
                                **sealed.billing_dimensions,
                                "supersedes-created-at": builder.created_at.isoformat(),
                            },
                        ),
                    )
                except OSError as exc:
                    leftovers.append(f"builder stop billing evidence could not be journalled: {exc}")
                image = provider.snapshot_server(builder.id, the_plan.description, the_plan.image_labels)
                progress(f"snapshot {image.id} requested; waiting for the provider to write it")
                image = waiter.ready(image)
            except (Exception, KeyboardInterrupt, _Stopped) as exc:  # the builder is deleted below either way
                error = describe(exc)
                stopped = isinstance(exc, (KeyboardInterrupt, _Stopped))
        finally:
            with signals.cleaning():
                if image is not None and not image.ready:
                    try:
                        provider.delete_image(image.id)
                    except Exception as exc:  # noqa: BLE001 -- reported as a leftover
                        leftovers.append(f"unfinished snapshot {image.id} was NOT deleted: {describe(exc)}")
                    image = None
                deleted, failure = _delete_builder(provider, pool, builder, deleting, ctx, own=True)
                if failure is not None:
                    leftovers.append(failure)
        if error is None and signals.stopped is not None:
            # A signal during the clean-up: the builder went, and the bake
            # stops there, pruning nothing.
            error = f"{signals.stopped} during the clean-up; the image is baked, but no old image was pruned"
            stopped = True
        # The clean-up took an image that is not ready, so `image` is ready
        # or None here.
        done = Baked(
            True,
            the_plan,
            builder,
            image,
            builder_outcome=deleted,
            swept=tuple(swept),
            error=error,
            create_may_bill=True,
            stopped=stopped,
        )
        if error is not None or image is None:
            return replace(done, leftovers=tuple(leftovers))
        return replace(done, pruned=_prune(provider, pool, keep, image, leftovers, now), leftovers=tuple(leftovers))


def _prune(
    provider: CloudMutator, pool: Pool, keep: int, new: CloudImage, leftovers: list[str], now: datetime
) -> tuple[Pruned, ...]:
    """Delete the pool's images _prunable() names at `now`: its ready ones
    past the newest `keep`, `new` among them, its failed ones and those
    stuck in writing; append to `leftovers` what could not be listed or
    deleted."""
    try:
        old = _prunable(pool, provider.list_images(Selector.of(FleetValue.IMAGE, pool.name)), keep, new.id, now)
    except Exception as exc:  # noqa: BLE001 -- the image is baked; only the pruning failed
        leftovers.append(f"old images were not pruned: the listing failed: {describe(exc)}")
        return ()
    pruned = []
    for image in old:
        try:
            provider.delete_image(image.id)
        except Exception as exc:  # noqa: BLE001 -- reported as a leftover
            leftovers.append(f"old image {image.id} was not pruned: {describe(exc)}")
            pruned.append(Pruned(image, outcome.failure(exc)))
            continue
        pruned.append(Pruned(image, DONE))
    return tuple(pruned)
