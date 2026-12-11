"""The only module that creates or destroys anything on the box.

Core invariant: every container, network and image this tool brings into
existence — or removes — is created or removed HERE. Nothing else builds a
`docker run`/`network create`/`rm -f` argv. Callers pass DOMAIN values (a
network name, an env dict, a user string) and this module decides what the
docker flags are.

That seam is the point. If a caller hands over pre-built flags, docker argv
construction is still spread across the codebase and "one owner" is a comment
rather than a property — and a structural test asserting it could not fail.

What this module does today:

- **Labels.** §2's requirement that every create carry a labels dict is real
  now, not aspirational: the network and sidecar creators below build theirs
  via `lbl.build()` (`net_labels`/`pg_labels`), and the run/work-container
  creators do the same further down. A creator with no labels parameter would
  fail loudly, the same way a missing one always would have.

- **A reader.** `state.list_runs()` queries the daemon by that same owner
  label and returns a `model.PollStatus` — the labels this module stamps are
  exactly what makes that query scoped rather than a listing of the whole box.

The one thing genuinely still not here is docker-py. Everything goes through
the docker CLI behind `cassini/daemon.py`, the shell-out path — a deliberate choice, not a
stopgap: docker-py's chattiness against a remote daemon over ssh (measured
and recorded in runtime.py) made a raw CLI call the right tool for what this
module does, not a placeholder waiting on a later phase.
"""

from __future__ import annotations

import contextlib
import getpass
import hashlib
import shutil
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple, TypeVar

from cassini import daemon, fsutil, initiator, model, profile, reaper, slots, state, top
from cassini import labels as lbl
from cassini import sync as sync_mod
from cassini.identity import docker_socket as runtime_docker_socket
from cassini.runtime import (
    CompletedProcess,
    DaemonRefused,  # noqa: F401 -- main.py catches it as lifecycle.DaemonRefused
    read_box_file,
    recent_worktrees,
    remove_box_tree,
    source_hashes,
    try_make_launch_lock,
    verified_daemon,  # noqa: F401 -- images.py and launch.py call it as lifecycle.verified_daemon
)
from cassini.ui import WARN, note

# How many full runs the box admits at once, as REQUESTED by a launcher. The box
# itself is the authority — /srv/sa-runs/.slots/.cap, which the supervisor reads
# and obeys — so this only has to match the provisioning closely enough that a
# healthy run makes no noise.
#
# Four places held this number and two disagreed, so every single run printed
# "slot cap disagreement: this run wants 2, the box was provisioned with 5".
# Harmless, and therefore read past a dozen times in one day. Fixing only the
# CLI option left `cassini test` still requesting 2 through launch()'s own
# default — a second copy, found by running it again rather than by a test.
DEFAULT_MAX_PARALLEL = 5

# How much memory ONE full-run stack is assumed to need, in GB, when the repo's
# own profile does not say (profile.Profile.mem_gb).
#
# cassini-78ep: the cap above counts RUNS. A count is a PROXY for capacity and
# it is wrong the moment stack size changes -- measured on an 86 GB box, FOUR
# concurrent runs left 0 GB available, so the fifth was admitted (it was under
# the cap of five) and the kernel's OOM-killer took it 20-40 minutes later,
# leaving an empty results directory and an exit code nobody could read. 86/4 is
# ~21, so 20 is that incident's own arithmetic rounded down: a number that can
# be argued with rather than guessed at.
#
# Deliberately conservative. The harm this defends against is not the killed run
# -- that one is merely expensive -- it is the run that SURVIVES at that load and
# manufactures failures, because a timeout on a starved box reads as a test
# failure and lands in a comparison as a regression indistinguishable from a real
# one. Refusing a launch that would have been fine costs a wait; admitting one
# that poisons a comparison costs someone chasing a defect that does not exist.
DEFAULT_STACK_MEM_GB = 20.0


class InsufficientBoxMemory(sync_mod.RemoteNotReady):
    """The box has less memory free than one full-run stack needs.

    A `RemoteNotReady` by inheritance rather than by resemblance: it is the
    same class of fact that exception already carries -- the box is not in a
    state this launch can proceed from, and no retry of the launch itself
    fixes it -- and every `lifecycle.launch()` call site in main.py already
    catches `sync.RemoteNotReady`, notes the message and exits 2. So a refusal
    here reaches all three launch commands with no change at any of them,
    which is also the property that keeps a fourth entry point (added later,
    by someone who never read this) honest by construction.

    Refuse rather than degrade, which is the principle cassini already applies
    when a manifest belongs to a different run: handing back a launch that
    will be killed 20-40 minutes from now is worse than saying no, in exactly
    the way handing back someone else's numbers is worse than saying nothing.
    """


def measured_available_gb(host_stats: top.HostStats) -> float | None:
    """Memory the box says is AVAILABLE right now in GB, or None when the probe
    returned no memory reading at all.

    `top.parse_host` already computes `mem_used_gb` as total-minus-MemAvailable,
    so total minus used is MemAvailable exactly -- the kernel's own estimate of
    what a new workload could claim without swapping, which already prices in
    every stack currently running on the box.

    None, never 0.0, when there is no reading. `top._UNREACHABLE_HOST` carries
    zeros for every field, and a `/proc/meminfo` that answered nothing parses
    the same way; reporting either as "0 GB available" would turn a failed
    MEASUREMENT into a measured shortage and refuse every launch on a box whose
    probe merely hiccuped. The caller decides what an absent reading means; this
    only refuses to invent one (the same tri-state discipline
    `manifest.executed` keeps for the same reason).
    """
    if host_stats.mem_total_gb <= 0:
        return None
    return round(host_stats.mem_total_gb - host_stats.mem_used_gb, 1)


@dataclass(frozen=True)
class BoxFacts:
    """Everything about a repo that is needed ON THE BOX, and nowhere else.

    Named as a group because the group is the point: these travel together on
    the supervisor's argv, and one of them left behind is a stack built half
    from this repo and half from salesagent's.
    """

    compose_file: str
    service: str
    db: DbFacts | None
    needs_db: bool
    env: dict[str, str]
    # cassini-5lzl: the repo's own NON-SUITE gate steps, as `profile.GateStep`
    # values. They belong in THIS group for the group's stated reason -- they
    # are needed on the box and nowhere else. The supervisor grades them from
    # this run's own log and results directory the moment the command exits,
    # which is the only moment that evidence and a reader coexist; the client
    # never sees it.
    #
    # Defaulted, so every existing BoxFacts(...) construction keeps working and
    # a repo that declares no steps is byte-identical to before.
    gate_steps: tuple[profile.GateStep, ...] = ()
    # cassini-78ep: how many GB one full run of this repo needs, straight off
    # `profile.Profile.mem_gb`. The ODD ONE OUT in this group, and it says so:
    # every other field here is needed ON THE BOX and nowhere else, while this
    # one is consumed on the ORCHESTRATING machine, by start_run()'s admission
    # check, before any supervisor exists to carry it. It rides here anyway
    # rather than as a fourth launch parameter because it is the same KIND of
    # thing -- one repo's own declared fact, read from one profile, threaded
    # through one already-existing seam -- and a parallel channel for it would
    # be a second place a caller can forget (which is the gap
    # tests/test_guards_full_run_carries_box_facts.py exists to close for the
    # rest of this group). Nothing puts it on the supervisor argv, on purpose:
    # the box never needs it.
    #
    # Defaulted, like `gate_steps` above and for the same reason: a repo that
    # declares no mem_gb is admitted against DEFAULT_STACK_MEM_GB instead.
    mem_gb: float | None = None


def _db_args(box: BoxFacts) -> list[str]:
    """The database half of a BoxFacts as supervisor flags.

    `--no-db` is stated positively rather than implied by an absent image: a
    suite that needs no database and a profile that forgot to declare one must
    not look the same on the wire.
    """
    if not box.needs_db:
        return ["--no-db"]
    if box.db is None:
        return []
    return [
        "--db-image",
        box.db.image,
        "--db-user",
        box.db.user,
        "--db-password",
        box.db.password,
        "--db-name",
        box.db.db,
        "--db-tmpfs",
        box.db.tmpfs_size,
    ]


@dataclass(frozen=True)
class DbFacts:
    """One repo's database, as it must arrive ON THE BOX.

    A plain value rather than the Profile itself, because it crosses the wire:
    the supervisor container has no checkout and no config directory, so these
    ride its argv and are rebuilt there. Keeping the crossing explicit is what
    stops a client-only profile from silently building the wrong stack.
    """

    image: str
    user: str
    password: str
    db: str
    tmpfs_size: str


# Docker resource limits. These live here, not in main.py, because only
# flag-building consumes them — and flag-building is this module's job.
# Keeping them in main.py would mean either re-importing them (five
# unused-import errors) or leaving argv construction behind.
#
# cassini-txgi.1: the sidecar's own CREDENTIALS (image, user, password, db
# name, tmpfs size) used to live here too, as PG_USER/PG_PASS/PG_IMAGE/
# PG_TMPFS_SIZE — a second, compiled-into-cassini copy of exactly what
# cassini/profiles/salesagent.toml's [tool.cassini.db] already declared, kept
# in step only by comments that said so ("matches compose",
# "matches docker-compose.e2e.yml's PGDATA tmpfs"). That silent duplication is
# what forced --dns-option single-request-reopen back into this module's own
# argv by hand (see run_slice_supervised's own comment on it): a fact compose
# already carried had to be independently rediscovered here instead of read
# once, from one place. The profile is the one owner now — `_require_db()`
# below is what a caller gets INSTEAD of a silent fallback to those deleted
# constants when a profile never said, or said only that a suite needs a
# database without saying what database.
PIDS_LIMIT = "4096"
PG_MEMORY = "4g"
TEST_MEMORY = "32g"


def _require_db(db: DbFacts | None, *, context: str) -> DbFacts:
    """`db`, or a loud refusal naming what is missing.

    The ONLY place a database call is allowed to discover it has no facts to
    start one with. Before this, `ensure_sidecar()`/`run_slice_supervised()`
    each silently substituted salesagent's own hardcoded image/user/password
    when `db` was None — a repo whose profile forgot to declare
    `[tool.cassini.db]` (or declared `needs_db` without it) got a REAL
    database, just the wrong one, several layers from any code that could
    have said so. cassini-txgi.1's whole point is that this can no longer
    happen quietly: the caller finds out here, by name, with the run recorded
    as a provisioning failure (supervisor.run()'s own `except Exception`
    catches exactly this and writes it into the manifest) rather than a green
    run against another repo's database.
    """
    if db is None:
        raise ValueError(
            f"{context} needs a database, but no DbFacts arrived. "
            "The profile's [tool.cassini.db] table is missing, empty, or the "
            "caller never built one — cassini refuses to guess by starting "
            "another repo's database instead."
        )
    return db


def compose_project(wid: str, workdir: str) -> str:
    """The COMPOSE_PROJECT_NAME cassini exports for a build in this directory.

    Per-ROOT, not per-worktree. A slice (/srv/sa-tests/<wid>) and a full run
    (/srv/sa-runs/<wid>) share a wid by construction — `cassini wid` is a pure
    function of the worktree path — so exporting the bare wid from both made
    their images collide (cassini-b90). The root is what tells them apart, and
    it is the same fact `model.kind_from_workdir` reads for ownership.

    The full-run name is left exactly as it was: it is a contract with the
    tested repo's own scripts (supervisor.run_environment), and that repo is not
    this one. `reaper._WID_IMAGE` still matches the suffixed form, so
    the purge is unaffected.
    """
    return f"{wid}-slice" if model.kind_from_workdir(workdir) is lbl.Kind.TEST else wid


def rebuild_if_stale(
    image: str,
    *,
    stamped: str,
    current: str,
    build: Callable[[], CompletedProcess],
) -> bool:
    """The one place that decides whether `image` is CURRENT with its source
    and, if not, rebuilds it -- cassini-ld28. Returns whether it rebuilt.

    The supervisor image got this right first: stamp a source fingerprint as a
    label, compare it on every use, rebuild on mismatch. The per-worktree test
    image sat right beside it answering the same question with a bare presence
    check -- an image that merely EXISTS under the expected name was treated
    as current forever, so a target repo's Dockerfile/dependency change after
    a worktree's first slice was silently never rebuilt for that worktree's
    whole lifetime. This function is the fix: there is exactly one place in
    this codebase that knows how to answer "is this image current", and both
    of `images.py`'s checks go through it instead of each reinventing the
    decision.

    A caller that cannot repair a mismatch at all (the supervisor image's
    wheel-with-no-build-context case, `supervisor_image_build()`) refuses
    BEFORE calling this -- this function only ever decides "match" or
    "rebuild", never "refuse outright", so it stays the same shape for every
    caller regardless of what a mismatch means to them.

    Reading `stamped`, computing `current`, and the mechanics of `build` stay
    with each caller: the two reach their image over different transports (a
    local daemon vs. one only reachable over ssh) and fingerprint different
    things (this package's own curated file list vs. an arbitrary target
    repo's whole build context) -- only the DECISION is one piece of code,
    not the plumbing underneath it.

    Asks the daemon nothing itself: the digest the caller launches by is
    confirmed AFTER this returns, by `images.confirm_image_digest()`, because
    a read that follows a write is sequenced outside this module
    (cassini-ry7g.2). `rebuilt` is what that confirmation needs to say which
    fact it is refusing against.
    """
    rebuilt = stamped != current
    if rebuilt:
        why = "missing" if not stamped else f"built from {stamped}"
        print(f"[cassini] {image} is {why}; rebuilding at {current}", file=sys.stderr)
        built = build()
        if built.returncode != 0:
            # cassini-kkni/lzgr (AR-05): this used to name only a staleness
            # story regardless of WHY the build actually failed, and dropped
            # `built.stdout`/`built.stderr` even though the build's own
            # check=False already captured both -- so a missing docker context
            # ("no builder found") read exactly like a real staleness rebuild
            # gone wrong, costing a live reporter ~15 minutes tracing a message
            # that pointed away from the cause. `verified_daemon()` (roadmap
            # step 1, cassini-ockg) now runs before every caller reaches this
            # function, so that specific incident -- a missing context misread
            # as staleness -- now refuses earlier, naming intended vs. answered
            # itself; duplicating that check here would be a second opinion on
            # the same fact. What is left is a build that genuinely failed
            # AFTER a verified daemon answered, and the honest thing to show is
            # what the build itself said, not this function's own guess about
            # why -- the raw evidence lets a reader tell "the daemon dropped
            # mid-build" from "the Dockerfile is broken" from "this really is
            # stale" apart, none of which read the same in the build's own
            # stderr.
            evidence = (getattr(built, "stderr", None) or getattr(built, "stdout", None) or "").strip() or (
                "(the build produced no output)"
            )
            raise RuntimeError(
                f"rebuilding {image} failed (rc={built.returncode}). Refusing to launch: the image on "
                f"the box is {stamped or 'unstamped'} and this process is {current}, so running the "
                f"existing image would execute old code and report a confident wrong answer -- but that "
                f"may not be why THIS build failed; the build's own output is the actual cause:\n"
                f"{evidence[-2000:]}"
            )
    return rebuilt


def confirmed_digest(inspected: daemon.ImageInspect, *, image: str, stamped: str, rebuilt: bool) -> str:
    """`image`'s `.Id` (`sha256:<digest>`) from the inspect the VERIFIED daemon
    answered after `rebuild_if_stale()`, or a refusal naming both facts.

    CLOSES THE ARTIFACT LOOP (identity roadmap step 4, cassini-unhj): both
    image checks return this digest, not the mutable NAME the image was built
    under, and launch BY it, so a concurrent rebuild destroying the tag
    seconds later (cassini-atty's own live-watched create/tag->untag/delete->
    60s->create/tag sequence, Incident C in docs/architecture/topology.md)
    cannot yank the image out from under a launch that already resolved it.

    Refuses when the image does not resolve -- a build that "succeeds"
    (BuildKit exits 0) or a fast path that skipped rebuilding because the
    stamp already matched, without the image actually being on the daemon
    that will run it, is cassini-atty's shape one step earlier. Naming BOTH
    facts (what was reported vs what the daemon actually has) beats a raw
    `No such image` surfacing later from deep inside compose, or a
    misleading staleness narrative (cassini-kkni).

    A decision over the answer `images.confirm_image_digest()` read
    (cassini-ry7g.2). That read is a plain `docker image inspect <image>`
    with NO `--format`, deliberately: `tests/test_captured_command_ratchet.py`
    requires every `--format`/`--filter` literal in this package to be backed
    by a REAL daemon reply `tests/capture.py --write-side` recorded, and the
    stamp read already issues this exact unflagged inspect and picks its
    field out of the full JSON in Python -- the same shape, parsing `.Id`
    instead of a label, needs no new flag and therefore no new backing.
    """
    digest = (inspected.document.get("Id") or "").strip() if inspected.document else ""
    if not digest:
        reported = (
            "the rebuild just above reported success (BuildKit exited 0)"
            if rebuilt
            else f"{image} was already stamped {stamped!r}, matching its current source, so no rebuild ran"
        )
        evidence = inspected.detail
        raise RuntimeError(
            f"refusing to launch {image}: {reported}, but the VERIFIED daemon does not actually have "
            f"it -- `docker image inspect {image}` {'failed' if inspected.failed else 'returned no .Id'}"
            f": {evidence[-2000:]}. A build (or a cached match) that is not "
            "backed by a real image on the daemon that will run it is cassini-atty's shape one step "
            "earlier -- refusing here, naming what was reported against what the daemon actually has, "
            "beats a raw `No such image` surfacing later from deep inside compose, or a misleading "
            "staleness narrative (cassini-kkni)."
        )
    return digest


def stamped_fingerprint(inspected: daemon.ImageInspect) -> str:
    """The image's own `cassini.src-fingerprint` label, or "" if unset/absent.

    Read off the FULL `docker image inspect` reply `images.ensure_image()`
    asked for, rather than asking docker for just the label via `--format`
    the way the supervisor image's stamp is read. That keeps the query the
    exact plain presence-check argv the test image has always issued
    (`["image", "inspect", image]`, nothing else) -- the one query
    tests/capture.py recorded and tests/test_write_side_queries.py replays,
    which is a real answer to that recorded query only if this reads it more
    carefully rather than asking it something new.
    """
    if inspected.document is None:
        return ""
    labels = (inspected.document.get("Config") or {}).get("Labels") or {}
    return labels.get(lbl.SRC_FINGERPRINT) or ""


def remote_source_fingerprint(dest: str) -> str:
    """Content hash of `dest` on the box -- what the test image's own build
    context actually contains right now, not merely whether an image with the
    expected name happens to exist.

    Whole-tree, not a curated list like `fingerprint.py`'s DEPLOYED set: that
    list is trustworthy only because THIS repo owns Dockerfile.supervisor and
    can name every file its own COPY set touches. `dest` is an arbitrary
    target repo's checkout; nothing here knows its Dockerfile's COPY list, so
    the only fingerprint that cannot silently miss a real change is one that
    covers everything the build context could read from.

    One remote round trip, unavoidably: `dest` only exists on the box, the
    same constraint the test image's own build already pays for (its build
    context resolves client-side, so it cannot go through `daemon.py`'s
    argv either). A listing of the box's files, not a daemon read. Hashed
    LOCALLY from whatever the listing returns, with `check=False` -- an
    unreachable box or a `dest` that does not exist yet must not raise here;
    it must simply fail to match any real stamp, which routes the check into
    its normal build path and produces a normal failure there instead of a
    confusing one here.
    """
    listing = source_hashes(dest)
    return hashlib.sha256(listing.stdout.encode()).hexdigest()[:16]


def worktree_image_build(
    mutator: daemon.Mutator,
    *,
    image: str,
    dest: str,
    project: str,
    compose_file: str,
    service: str,
    fingerprint: str,
) -> Callable[[], CompletedProcess]:
    """The build `rebuild_if_stale()` runs when a worktree's test image is
    stale, through the `mutator` the caller was handed.

    Built ON THE BOX: the build context is the rsync'd tree, which exists only
    there (`daemon.Mutator.build_on_box()` says why that rules out argv). Its
    compose override puts `cassini.src-fingerprint` on `build.labels` in the
    ONE `docker compose build` that needs, which replaced a bare-`FROM` retag
    and the `--provenance=false --sbom=false` flags that retag required
    (cassini-gl8s, cassini-2b6c).
    """

    def build() -> CompletedProcess:
        note(f"building test image {image} (source changed; deps cached after)…", WARN)
        return mutator.build_on_box(
            dest=dest,
            project=project,
            compose_file=compose_file,
            service=service,
            fingerprint_label=lbl.SRC_FINGERPRINT,
            fingerprint=fingerprint,
        )

    return build


@dataclass(frozen=True)
class SidecarPair:
    """A worktree's postgres sidecar and its network, planned as one unit.

    Worktree-scoped: no run-id, no branch. Both outlive any single run, and
    labels are immutable, so a run-scoped fact stamped here would freeze.
    """

    net: str
    pg: str
    net_labels: dict[str, str]
    spec: daemon.SidecarSpec


def plan_sidecar(wid: str, *, worktree: str, db: DbFacts | None, publish: bool) -> SidecarPair:
    """The sidecar and network `sidecar.ensure_sidecar()` makes. Decides only.

    The repo's own database is REQUIRED (cassini-txgi.1). A caller with no
    facts to start one with is refused here, before anything reaches the
    daemon, not handed salesagent's by default: a suite run against the wrong
    postgres fails as an application bug several layers from the cause —
    agent-stark needs pgvector and its own role, not adcp's.
    """
    facts = _require_db(db, context="ensure_sidecar()")
    net, pg = f"{wid}-net", f"{wid}-pg"
    return SidecarPair(
        net=net,
        pg=pg,
        net_labels=lbl.build(role=lbl.Role.NET, wid=wid, worktree=worktree),
        spec=daemon.SidecarSpec(
            name=pg,
            network=net,
            image=facts.image,
            user=facts.user,
            password=facts.password,
            db=facts.db,
            tmpfs_size=facts.tmpfs_size,
            labels=lbl.build(role=lbl.Role.SIDECAR, wid=wid, worktree=worktree),
            pids_limit=PIDS_LIMIT,
            memory=PG_MEMORY,
            publish=publish,
        ),
    )


def retire_unpublished_sidecar(mutator: daemon.Mutator, running: daemon.ContainerRef) -> None:
    """Remove a warm sidecar a full run cannot reach: it has no published port
    (cassini-j4a4), and docker cannot publish one onto a container that exists."""
    mutator.remove_containers([running], because="warm sidecar has no published port")


def clear_sidecar_name(mutator: daemon.Mutator, pair: SidecarPair) -> None:
    """Free the sidecar's name before a cold create. A container an earlier run
    left behind may hold it; nothing listed it, so this is the named removal of
    a leftover."""
    mutator.remove_leftover_container(pair.pg, because="cold create replaces any corpse")


def create_sidecar_network(mutator: daemon.Mutator, pair: SidecarPair) -> None:
    """Create the worktree's network, which did not exist."""
    mutator.create_network(pair.net, pair.net_labels)


def network_is_pre_migration(owner_label: daemon.NetworkLabel) -> bool:
    """Whether the worktree's network predates cassini's owner label, and so is
    a candidate for replacement once nothing is attached to it."""
    return owner_label.value != lbl.OWNER_VALUE


def replace_pre_migration_network(
    mutator: daemon.Mutator, pair: SidecarPair, owner_label: daemon.NetworkLabel, attached: daemon.Listing
) -> None:
    """Replace a pre-migration network, but only when nothing is attached.

    Slices join it too, not just the paired sidecar, so a blind remove takes it
    out from under running work. Confirmed live: the first version assumed the
    sidecar was the only endpoint and failed a real test run with "network has
    active endpoints".

    check=False throughout, deliberately: relabelling is housekeeping, and
    housekeeping must never fail a test run. If the window is not open now, the
    network stays unlabelled and the next cold start takes it.

    The PROBE'S OWN SUCCESS is part of the answer. A failed probe and "nothing
    is attached" are different values (`attached.rows is None` against an empty
    list), and only the second opens the window: relying on docker's own
    refusal to remove a network with active endpoints, the refusal this probe
    was added to avoid, would be a coincidence, not a safety net.
    """
    if attached.rows is not None and not attached.rows:
        mutator.remove_network(owner_label.network)
        mutator.create_network(pair.net, pair.net_labels, check=False)


def start_sidecar(mutator: daemon.Mutator, pair: SidecarPair) -> None:
    """Start the sidecar cold, and wait until postgres answers.

    Single exec, retry loop inside the container's own shell — one round trip
    instead of up to 30 separate ssh/docker-exec calls.
    """
    created = mutator.run_sidecar(pair.spec)
    mutator.exec_shell(
        created,
        f"for i in $(seq 1 30); do pg_isready -U {pair.spec.user} >/dev/null 2>&1 && break; sleep 1; done",
    )


# Suites whose work needs a database. Everything else runs against the image
# alone — `cassini test unit` touched no sidecar and no network, and losing that
# is what turned the commonest command from seconds into a full stack bring-up
# plus a queue wait (cassini-llw).
_SUITES_NEEDING_A_DATABASE = ("integration", "bdd", "admin", "e2e", "ui")


def slice_needs_sidecar(suite: str) -> bool:
    """Whether this suite's work needs the per-worktree Postgres."""
    return suite in _SUITES_NEEDING_A_DATABASE


def _looks_like_a_test_path(arg: str) -> bool:
    """Whether this argument names tests to run, rather than configuring the run.

    Targets are paths and node ids; options and their values are neither.
    """
    if arg.startswith("-"):
        return False
    return "/" in arg or "::" in arg or arg.endswith(".py")


def slice_command(*, suite: str, pytest_args: list[str]) -> list[str]:
    """What a SLICE runs: pytest, directly.

    This is the DEFAULT — reached via cassini/main.py's slice_argv() whenever
    a profile leaves both `slice_command` and `command` unset (cassini-c9w.3).
    A profile that needs something else declares its own template in one of
    those; this function's body does not change.

    Not tox, and not the app's whole-stack script. A tox env rebuilds a per-env
    venv (slow uv sync) AND appends posargs to its hardcoded `tests/<suite>/`
    path instead of replacing it — so `-k` or an explicit path would not
    actually narrow anything. Direct pytest against the image's baked /opt/venv
    is what makes a slice a slice.

    A target is recognised as a PATH rather than as "any argument without a
    dash". That earlier rule read `-k`'s VALUE as a target and dropped the suite
    path, so `cassini test unit -k some_name` collected 8940 tests from the
    whole tree and died on an unrelated error in tests/bdd — a slice that was
    not a slice. Found by running it, not by reading it. Matching on the shape
    of a path also means this module does not have to track which pytest options
    take values, which is a list that changes without telling anyone.

    NO `-n`, and that is a decision rather than an omission. main.py carried a
    DEFAULT_XDIST_N = "16" that nothing read, under a comment claiming slices were
    capped at 16 workers; measured on the box (cassini-qay.22), a blanket -n is
    the wrong default because xdist costs a fixed ~10-13s of worker spin-up plus
    one full re-collection PER WORKER:

        cassini test unit                (6004 collected)   184.5s -> 55.0s   -n 16 WINS
        cassini test unit <one file>     (41 tests)           5.7s -> 15.6s   serial wins
        cassini test unit -k test_brand  (79 of 6004)        16.5s -> 29.1s   serial wins

    Narrowing is what makes a slice a slice, and three of the four usages in
    `cassini test --help` are narrowed — so the one shape -n 16 helps is the one
    shape that is barely a slice. No rule available here tells the two apart
    either: "the caller named no path" would still hand -n 16 to the -k case,
    which loses. The caller is the only one who knows how big their slice is, and
    they already say so — `-n 16` passes straight through pytest_args to the
    command above, exactly as measured. A default would only be something the
    common case has to override.

    The table above was measured on worker-vm (i9-12900K, 16C/24T, high
    per-core clock) — that box's specific worker-spinup-vs-narrowing tradeoff,
    not a universal one. On worker-a-vm (EPYC 7401P, 40 vCPU, much lower
    per-core clock), a purely serial `cassini test unit` measured 490.73s
    against worker-vm's 230.96s for the identical suite — ~2.1x SLOWER
    despite far more cores, because serial pytest is a single-core-clock
    workload. Handing that same wide slice `-n 16` on worker-a-vm dropped it
    to ~109s wall (80.44s pytest-internal): 4.5x faster than its own serial
    default, and faster than worker-vm's serial default too (cassini-1eu).
    This does NOT change the default here — box-selection logic does not
    belong in cassini (docs/box-provisioning-checklist.md's "Verify end to
    end" section), and the narrow-slice numbers above are still unmeasured
    on worker-a-vm, so the "narrowed usually wins serial" half of this
    docstring may not transfer.
    It means: a caller running a WIDE slice (bare `cassini test unit`, no
    path/-k) against worker-a-vm specifically should pass `-n 16` explicitly
    — the default stays serial because that is still right for worker-vm
    and for narrow slices on any box.

    A pure function so the fast path is a PARAMETER of the one entry point
    rather than a second executor. The review rejected the executor version:
    `docker run` without -d does not die with its client, so a dropped ssh
    would free the slot while pytest kept running.
    """
    named = [a for a in pytest_args if _looks_like_a_test_path(a)]
    rest = [a for a in pytest_args if a not in named]
    return ["pytest", *(named or [f"tests/{suite}"]), *rest]


class SliceExit(NamedTuple):
    """What a slice's own tests container did: its exit code, and whether DOCKER
    says its memory ceiling is what stopped it.

    cassini-s9p9. `run_slice_supervised()` used to return the bare int, which is
    the whole of what the supervisor recorded, and the reported incident is what
    that costs: a `cassini test bdd` slice came back 137 and nothing anywhere
    could say whether the `--memory TEST_MEMORY` ceiling this function applies
    had been hit, whether the box's kernel OOM-killer had fired, or whether
    something else entirely sent the signal. The box's own evidence window
    (dmesg, the container) closes within hours; a tuple field does not.

    `oom_killed` is tri-state for the reason every additive field in
    manifest.py is: True and False are both real answers from docker, and None
    is "nobody said" -- an inspect that could not answer, or a call path that
    never made one. Only True may be rendered as "the ceiling was hit".
    """

    returncode: int
    oom_killed: bool | None
    # cassini-fcfa: whether the REAPER is what killed this slice, at its TTL.
    # Tri-state like `oom_killed`, and see `reaped_at_ttl()` for the rule. None
    # for every exit that was not a SIGKILL, where the question does not arise.
    reaped_at_ttl: bool | None = None
    # The slice's expiry as the reaper derives it, its own State.StartedAt
    # plus its TTL (`slice_expiry()`, cassini-rmo4.2), as an ISO string,
    # carried whenever `reaped_at_ttl` has an answer and the start was read:
    # it is the evidence that answer rests on, and the container it was read
    # from is gone by now. Not `expires_at`, the stamped label's name, which
    # no reader may use (tests/test_guards_no_label_decides_expiry.py).
    expiry: str | None = None
    # cassini-unok: the slice container's own stdout and stderr, exactly as
    # docker logged them, read only when pytest stopped before grading
    # anything (`pytest_stopped_before_grading()`). A slice that ran its tests
    # is explained by its junit report; one that pytest refused has no report
    # worth the name, and this is the only place its reason survives the
    # container. None means docker was not asked, or could not answer.
    stdout: str | None = None
    stderr: str | None = None


# cassini-unok. pytest's own exit codes for "stopped before grading anything":
# INTERRUPTED (2: a collection error), INTERNAL_ERROR (3), USAGE_ERROR (4: an
# unknown option, or a path it cannot find) and NO_TESTS_COLLECTED (5). The
# numbers are pytest's documented `pytest.ExitCode`, stated here rather than
# imported because cassini does not run pytest and must not depend on it.
_PYTEST_STOPPED_BEFORE_GRADING = frozenset({2, 3, 4, 5})

# How much of a refused slice's log `docker logs` hands back. A usage error is
# a few lines, but an interrupted collection over thousands of files can print
# a traceback for every one of them, and only the end of that says why.
SLICE_LOGS_TAIL_LINES = 400


def pytest_stopped_before_grading(returncode: int) -> bool:
    """Whether a slice's exit code is pytest saying it graded nothing at all.

    Distinct from a FAILED slice (exit 1), which graded its tests and has a
    junit report that says which failed, and from a killed one (a signal
    exit), which `SliceExit.oom_killed`/`reaped_at_ttl` explain.
    """
    return returncode in _PYTEST_STOPPED_BEFORE_GRADING


def slice_expiry(started_at: datetime | None) -> datetime | None:
    """When a slice that started at `started_at` expires: the reaper's own
    living rule (`labels.derive_expiry()`, the one `reaper.expiry()` applies
    to a running slice), so the supervisor's verdict and the reaper cannot
    disagree about it (cassini-rmo4.2). None when the start was never read."""
    return lbl.derive_expiry(role=lbl.Role.SLICE, started_at=started_at)


def reaped_at_ttl(
    returncode: int, *, container_left: bool, died_at: datetime, started_at: datetime | None
) -> bool | None:
    """Whether a slice's death was the reaper removing it at its TTL.

    cassini-fcfa. reaper.plan() condemns a RUN-scoped container past its
    expiry even while it runs, and reap_expired() removes it with `docker rm
    -f`: a SIGKILL, so the slice exits 137, and nothing else said why. The
    caller read it as the kernel's OOM-killer, and the remedy for that (fewer
    workers) makes a slice longer and more likely to hit the hour again.

    The supervisor outlives the slice, so it can tell. The verdict is True
    only when all three hold:

      - the exit is a SIGKILL (the only signal `rm -f` sends);
      - no container was left to inspect afterwards. The reaper's `rm -f`
        REMOVES the container, while a kernel OOM kill leaves it in place for
        docker to describe. The clock alone cannot tell those apart;
      - the death came at or after the slice's expiry, derived the way the
        reaper derives it, from the slice's own State.StartedAt
        (`slice_expiry()`, cassini-rmo4.2), and compared by the reaper's own
        predicate (`reaper.expired`), so the two cannot disagree on the
        boundary. The supervisor read that start from Docker while the slice
        ran, because nothing is left to ask afterwards.

    False is an observation: a SIGKILL that happened inside the TTL, or one
    whose container docker could still describe. None means the question
    does not apply (the exit was not a SIGKILL), or it cannot be answered: the
    slice's start was never read, and the reaper never condemns a container
    it cannot time either.
    """
    decoded = model.decode_signal(returncode)
    if decoded is None or decoded[0] != 9:
        return None
    if container_left:
        return False
    expires_at = slice_expiry(started_at)
    if expires_at is None:
        return None
    return reaper.expired(expires_at, died_at)


@dataclass(frozen=True)
class SlicePlan:
    """A slice's tests container, planned: what `slices.run_slice_supervised()`
    runs, and the labels it was stamped with.

    The labels are kept beside the spec, not only inside it (cassini-fcfa),
    for whoever needs to know what the slice was labelled with after its
    container is gone. Its expiry is not among them since cassini-rmo4.2:
    that is derived from the slice's own State.StartedAt (`slice_expiry()`).
    """

    spec: daemon.SliceSpec
    labels: dict[str, str]


def plan_slice(
    *,
    wid: str,
    worktree: str,
    branch: str | None,
    run_id: str,
    workdir: str,
    command: list[str],
    image: str,
    network: str | None,
    db: DbFacts | None,
    env: dict[str, str] | None,
    cidfile: str | None = None,
    forwarded: tuple[str, ...] = (),
) -> SlicePlan:
    """The tests container a slice runs. Decides only; asks the daemon nothing.

    Built at EXEC time, inside the supervisor's slot, so the labels describe
    the work as it starts and not as the Mac assembled an argv. The slice's
    expiry needs no such care since cassini-rmo4.2: it counts from the
    container's own State.StartedAt, which no slot-wait can precede.

    `cidfile` is where the docker CLI writes the container's id once it has
    created it (`daemon.SliceSpec.cidfile`); the caller owns the path.

    `forwarded` names the variables the launch forwarded that this process's
    environment holds (cassini-ud13), passed by name (`daemon.SliceSpec.
    forwarded`). `env` wins over one of the same name, as it does over the
    supervisor's environment for a full run.
    """
    # The box's shared root under this workdir, bind-mounted into the slice.
    root = mount_root(workdir)
    # DERIVED, never declared. The DSN is built from the facts that actually
    # started the sidecar, so it cannot name a database nobody started, and the
    # user/password/host keep ONE owner — a literal DSN in the profile would
    # re-declare credentials [tool.cassini.db] already holds.
    #
    # Only when a sidecar exists. Absent DATABASE_URL is exactly what makes
    # tests/conftest_db.py:66 call pytest.skip(), so `unit` — which needs no
    # database — is silent here by design and skips nothing.
    env = dict(env or {})
    if network:
        # `db` is guaranteed non-None here: `ensure_sidecar()` already raised
        # via `_require_db()` if it were not, so `network` could not have come
        # back truthy. Re-asserted rather than trusted blind, so mypy (and a
        # future reader) sees the same guarantee this comment states.
        facts = _require_db(db, context="run_slice_supervised()")
        env.setdefault(
            "DATABASE_URL",
            f"postgresql://{facts.user}:{facts.password}@postgres:5432/{facts.db}?sslmode=disable",
        )
    # Named once, here, because the slice removes it by name itself
    # (cassini-s9p9) instead of asking the daemon to do it with `--rm`.
    container = model.RunKey(wid, run_id).container_name(lbl.Role.SLICE.value)
    # The TTL comes from the one policy mapping the reaper's own
    # derive_expiry() reads. The stamp decides nothing (cassini-rmo4.2).
    slice_labels = lbl.build(
        role=lbl.Role.SLICE,
        wid=wid,
        worktree=worktree,
        branch=branch,
        run_id=run_id,
        kind=lbl.Kind.TEST,
        ttl=lbl.TTL_BY_ROLE[lbl.Role.SLICE],
    )
    spec = daemon.SliceSpec(
        name=container,
        labels=slice_labels,
        # Safety ceilings, not throttles. The version this path replaced had
        # them and the restore dropped them, so a slice could take the box down
        # for every other worktree.
        pids_limit=PIDS_LIMIT,
        memory=TEST_MEMORY,
        mount_root=root,
        workdir=workdir,
        # The repo's own environment. agent-stark's app reads its DSN from here,
        # and a profile that carries a value but never puts it on the container
        # is the same as not carrying it.
        env=env,
        forwarded=tuple(k for k in forwarded if k not in env and k not in SUPERVISOR_OWN_ENV),
        # compose's own `tests` service carries the DNS fix Mutator.run_slice()
        # adds with a network; this raw `docker run` once did not, and broad
        # slices hit flaky EAI_NONAME resolving `postgres` -- a failure that
        # reads as a test bug, at a rate that depends on load.
        network=network,
        image=image,
        command=[
            *command,
            # The report the trustworthiness check reads, injected HERE rather
            # than on the Mac's argv so any future executor gets it for free --
            # losing it is how the env dict went missing in the first place.
            # Core pytest, no plugin: --json-report is third-party and absent
            # by default outside salesagent's image, where every slice would
            # die on "unrecognized arguments".
            #
            # cassini-ksd2: named for THIS run, so the file the check reads back
            # can only be one this run's own pytest wrote -- see
            # slice_report_name().
            f"--junitxml={workdir}/{slice_report_name(run_id)}",
        ],
        cidfile=cidfile,
    )
    return SlicePlan(spec=spec, labels=slice_labels)


def remove_slice(mutator: daemon.Mutator, ran: daemon.SliceRun | None, name: str) -> None:
    """Remove a slice's tests container, whatever happened to its run.

    EXPLICIT, and guaranteed by the caller's `finally` rather than by the
    `--rm` this replaced: a slice's container must not survive its slice.
    Suppressed because cleanup is a courtesy that must never replace the run's
    own outcome (or its own exception) with a failure to tidy up -- and it is
    not the only backstop: the container carries Role.SLICE labels with an
    expiry, so the reap removes what a killed supervisor could not.

    A run that never returned (interrupted, or refused before it began)
    handed back no reference, yet may have left its container: that one is
    removed by the name it was planned under, as a leftover.
    """
    with contextlib.suppress(Exception):
        if ran is not None:
            mutator.remove_containers([ran.container], because="a slice's container must not outlive its slice")
        else:
            mutator.remove_leftover_container(name, because="a slice whose run never returned")


def slice_exit(
    returncode: int,
    *,
    said: daemon.OomReading,
    started_at: datetime | None,
    died_at: datetime,
    logged: tuple[str | None, str | None],
) -> SliceExit:
    """What a slice came to, from what docker said about its container.

    cassini-fcfa: an empty OOM answer is what a container the reaper already
    removed gives; "true"/"false" mean docker could still describe it, which is
    how `reaped_at_ttl()` tells the reaper's `rm -f` from a kernel kill.
    `started_at` is the slice's State.StartedAt as read while it ran, or None
    (cassini-rmo4.2): the verdict needs nothing the slice was labelled with.
    """
    reaped = reaped_at_ttl(returncode, container_left=said.container_left, died_at=died_at, started_at=started_at)
    expires_at = slice_expiry(started_at)
    return SliceExit(
        returncode=returncode,
        oom_killed=said.oom_killed,
        reaped_at_ttl=reaped,
        expiry=(expires_at.isoformat() if reaped is not None and expires_at is not None else None),
        stdout=logged[0],
        stderr=logged[1],
    )


class Launched(NamedTuple):
    """What `launch()` actually started: the supervisor's container name, and
    the run id stamped onto it.

    The id used to be minted inside `launch()` and dropped on the floor, so the
    one process that certainly knows which run it just started -- the process
    that started it -- had to go and find itself in a poll afterwards. That is
    the identity-free-read shape tests/test_guards_identity_free_reads.py
    exists for, and it is not merely inelegant: `main.latest_of()` deliberately
    prefers a LIVE full run over anything else in the worktree (cassini-zn0),
    so a slice finishing beside an in-flight full run would find the wrong run
    and reconcile the wrong workdir (cassini-c5h1).

    A NamedTuple rather than a second return value or an out-parameter for the
    reason `results.PullResult` gives: the fields are named at every call site,
    so a caller cannot silently read one as the other.
    """

    name: str
    """The supervisor container's name -- what `follow.follow_supervisor(container=)`
    and `bin/salesagent-remote-run`'s stdout contract both want."""

    run_id: str
    """The `cassini.run-id` this run is labelled, manifested and reported
    under, everywhere in this codebase that asks "which run is this about"."""


# stale_from_previous_runs lived here, unwired, describing itself as the
# clean-at-start sweep this module's whole crash-path argument rests on -- and
# it condemned every container of this wid with a different run-id, with no
# liveness check at all, so wiring it as written would have made a subagent's
# slice delete an in-flight baseline run (cassini-fu1). It is now
# reaper.previous_runs: a pure decision, in the module that owns decisions,
# narrowed so a concurrently live sibling is spared, and fed from the same
# canonical ownership lookup kill reads.


SUPERVISOR_IMAGE = "cassini-supervisor"

# cassini-2i57.22: the variable that carries a placed run's machine limit to
# its supervisor (supervisor.main() reads it; absent, the box's cap decides).
# The environment, not a flag, because the supervisor is not this checkout's
# code: SUPERVISOR_IMAGE is built from srccache's clone of origin/main
# (images.assert_image_matches_source()), and that supervisor's argv parser exits 2
# on a flag it does not know, so the run would never start, while a
# variable it does not read is ignored.
MACHINE_MAX_RUNS_ENV = "CASSINI_MACHINE_MAX_RUNS"

# cassini-ud13: the NAMES of the variables a slice's launch forwarded,
# comma-separated, so its supervisor hands them on to the slice's container.
# The environment and not a flag, for MACHINE_MAX_RUNS_ENV's reason above: a
# supervisor built before this existed ignores it rather than refusing the run.
FORWARDED_ENV = "CASSINI_FORWARDED"

# The variables cassini itself sets in a supervisor's container, which a
# launch's forwarded variables may not replace: the supervisor reads them
# (CASSINI_*), its docker CLI does (DOCKER_*, PATH), or its tools do (HOME and
# the caches). Dropped from what a launch forwards, and refused by the
# supervisor in FORWARDED_ENV (cassini-ud13).
SUPERVISOR_OWN_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "UV_CACHE_DIR",
        "XDG_CACHE_HOME",
        "CASSINI_LOCAL",
        "CASSINI_EXPECTED_DAEMON",
        MACHINE_MAX_RUNS_ENV,
        FORWARDED_ENV,
    }
)


_Listed = TypeVar("_Listed", daemon.ContainerRef, daemon.NetworkName)


def _listed(ref: object, kind: type[_Listed]) -> _Listed:
    """A reaper candidate's daemon reference, as the kind its removal takes.

    Every candidate `state.reap_candidates()` and `state.compose_candidates()`
    build carries the reference its listing returned. One built any other way
    names something no listing resolved, and its removal is refused here, by
    name, before any argv exists.
    """
    if not isinstance(ref, kind):
        raise TypeError(f"a reaper candidate carries no {kind.__name__} from a daemon listing: {ref!r}")
    return ref


def report_reap_failure(what: str, exc: BaseException) -> None:
    """The reap's default `on_error`: one line on stderr naming what failed."""
    # The SAME [cassini]-prefixed style the neighbouring per-reap lines below
    # already use, to stderr — so it lands in ~/cassini-reap.log beside them
    # rather than in a channel nothing reads.
    print(f"[cassini] reap FAILED ({what}): {exc}", file=sys.stderr, flush=True)


def expired_by(observed: state.ReapObservation) -> list[reaper.Candidate]:
    """What `reaper.plan()` condemns in one observation. Decides only.

    The plan compares every candidate's derived expiry with the observation's
    own `now`, the clock its stack ages were computed from, so one value
    governs every check of a pass by construction (cassini-u4ku,
    cassini-rmo4.2). A replay test passes the instant saved with its
    recording; a recording holds Docker's absolute timestamps, and is
    otherwise judged by however much real time has passed since.

    The stack listing protects its worktrees: a worktree whose compose stack
    is still running must keep its own sidecar, and the roles reaper.plan can
    see cannot tell it that.
    """
    return reaper.plan(observed.candidates, now=observed.now, occupied_wids={s.wid for s in observed.stacks})


def remove_expired(
    mutator: daemon.Mutator,
    observed: state.ReapObservation,
    *,
    on_error: Callable[[str, BaseException], None] = report_reap_failure,
) -> list[str]:
    """Remove resources past their derived expiry. Returns what went.

    Decides from the observation it is handed (`state.observe_reap()`) and
    asks the daemon nothing but to remove: this module holds a mutator and
    no observer (cassini-ry7g.2). `reap.reap_expired()` is the sequence every
    caller runs: verify, observe, then this.

    reaper.plan() was written and left unwired, waiting on a cron install that
    is a human-owned host deploy — so the TTL this epic designed has never been
    enforced on the box at all. Calling it at run start is the same discipline
    the rest of this module uses (an exit hook cannot fire on SIGKILL, so the
    NEXT run cleans up), and it makes cron an optimisation rather than a
    prerequisite.

    Never raises: cleanup is a courtesy, and failing to reap must not stop
    someone's tests. That policy was always right; what was missing was SAYING
    so. A total failure (the owned listing unreachable, say) and a genuinely
    empty reap both used to return [] with nothing on stderr — a reaper dead
    for weeks and a box with nothing to reap produced identical evidence. Every
    failure point here, the listings' own failures carried in the observation
    included, calls on_error instead of swallowing silently (cassini-qay.9);
    the default prints, and a caller that needs to DISTINGUISH "reaped
    nothing" from "could not reap" — main.py's `reap` command says "reap
    FAILED" rather than "nothing expired" — passes its own.

    The returned list is still ONLY what this removed by its own TTL rule.
    cassini-hi9b: that rule and `previous_runs()` (the launch path's own
    leftover-removal, wired at `start_run`'s clean-at-start) can disagree
    about the SAME exited supervisor — a corpse too young for CORPSE_TTL is
    correctly absent from what this function returns, and just as correctly
    removed, unconditionally, the instant its own worktree launches again.
    So a caller printing "nothing expired" from an empty return here is
    telling the truth about ITS rule and nothing about the other one. This
    function also prints (never returns, never removes) what
    `reaper.launch_time_leftovers` finds, precisely so that gap cannot read
    as "the box is clean" to whoever is watching stderr.
    """
    for name in observed.unaged:
        print(f"[cassini] cannot read the age of {name}: no timestamp — sparing it", file=sys.stderr)
    if observed.candidates_error is not None:
        on_error("listing expired resources", observed.candidates_error)
        return []
    try:
        doomed = expired_by(observed)
    except Exception as exc:
        on_error("listing expired resources", exc)
        return []
    candidates, stacks, live, stack_error = observed.candidates, observed.stacks, observed.live, observed.stack_error
    gone = []
    # The RUN's own containers, which the owner-label filter cannot see. An
    # orphaned stack was observed running 3h43m at 11.1% CPU with nothing
    # owning it, because remove_compose_stack only fires when a NEW run starts
    # in the SAME worktree — so a stack nobody revisits lives forever.
    if stack_error is not None:
        on_error("sweeping orphaned stacks", stack_error)
    else:
        try:
            for stray in reaper.orphaned_stacks(stacks, live_supervisor_wids=live):
                mutator.remove_containers([_listed(stray.ref, daemon.ContainerRef)], because="an orphaned stack")
                gone.append(stray.name)
        except Exception as exc:
            on_error("sweeping orphaned stacks", exc)
    for c in doomed:
        # The verb follows the KIND. `docker rm -f <network>` fails, and with
        # check=False that failure is indistinguishable from a reaper that
        # decided not to act — which is precisely how a listing that returned no
        # networks went unnoticed.
        if c.parsed.role is lbl.Role.NET:
            mutator.remove_network(_listed(c.ref, daemon.NetworkName))
        else:
            mutator.remove_containers([_listed(c.ref, daemon.ContainerRef)], because="past its expiry")
        gone.append(c.name)

    # cassini-hi9b: "nothing expired" is a true answer to plan()'s own
    # question and a false one to the question an operator actually reads it
    # as ("is the box clean"). A supervisor that exited MINUTES ago is
    # correctly spared by the expiry rule (CORPSE_TTL) -- and just as correctly
    # removed, unconditionally and without any TTL check at all, by the very
    # next launch of its own worktree (previous_runs(), wired at start_run's
    # clean-at-start). That removal used to be the only place this fact ever
    # surfaced, silently, as a side effect of launching. Previewing it here
    # costs one more pass over data already fetched for `doomed` above, and
    # removes nothing -- reaper.launch_time_leftovers's own docstring is
    # where the "why not just reap it now" question is answered.
    try:
        for c in reaper.launch_time_leftovers(candidates, occupied_wids={s.wid for s in stacks}):
            if c.name in gone:
                continue  # plan() already condemned it on this pass; do not say it twice
            print(
                f"[cassini] {c.name} is not past its TTL, but the next launch of "
                f"{c.parsed.wid} would remove it immediately (previous_runs, not plan) "
                "-- 'nothing expired' above is not the same claim as 'nothing to clean up'",
                file=sys.stderr,
            )
    except Exception as exc:
        on_error("listing launch-time leftovers", exc)

    return gone


# How long a worktree may go untouched before its build cache stops being worth
# the disk. Measured against the box that prompted this: 81% full, ~245GB
# reclaimable, 56GB free, and one ~1.5GB image per worktree that ever runs.
STALE_AFTER_DAYS = 14

# How much build cache to keep. 40GB against a 290GB disk that reached 81% with
# 152GB of cache on it — enough that a working set of active worktrees stays
# warm, bounded so it cannot grow into the space runs need.
BUILD_CACHE_KEEP_BYTES = 40 * 1024**3

# The two mirror roots now live in model.py — the comment below used to say
# "imported rather than re-spelled" directly above a re-spelling. See
# model.cassini_roots().


def active_wids() -> set[str] | None:
    """Worktrees the box has seen recently, or None if it could not be asked.

    DORMANCE, read from the run directories' own mtimes — the tree is re-synced
    on every run, so a directory nobody has written to in STALE_AFTER_DAYS is a
    worktree nobody is using. This is a question about the PAST, which is what
    the filesystem is allowed to answer.

    None on any failure, and None means "purge nothing". Deciding to delete on a
    reading that did not happen is the disease this epic is named after.

    An EMPTY set is a different, equally real answer: the probe ran, and
    genuinely found nothing recent. Until cassini-5b1z this function folded
    that case into None too (`found or None`), so "confirmed zero active
    worktrees" and "the probe never ran" were indistinguishable to
    `reaper.stale_images()` — both looked like the failure case it exists to
    stay conservative about. That silently disabled purging on the one box
    state (a genuinely idle box) it should have been safest to act on. This
    module has the tri-state vocabulary for exactly this elsewhere —
    manifest.py's additive fields and fingerprint.py's `missing_for()` both
    keep "confirmed empty/zero" and "not known" as distinct values rather
    than folding one into the other — and this function now follows the same
    rule: None is reserved for `out.returncode != 0` alone.

    cassini-ds89: `out.returncode != 0` only means what the docstring above
    claims if `find` is never HANDED a missing root in the first place.
    `find`'s own exit code goes nonzero whenever ANY named path argument is
    missing — even though it still lists every path that DOES exist — so a
    box that has simply never run one of the two `cassini_roots()` kinds yet
    (only run full runs, never a slice, say) used to read as a TOTAL probe
    failure and discard the OTHER, present root's real results. Filtering
    missing roots out of the `find` argv BEFORE it runs (rather than trying
    to read find's exit code more cleverly) is what was picked: it is the
    shell doing a `[ -d ]` test per root, on the box, in the same round trip,
    so `find` only ever sees paths that exist and its returncode goes back to
    meaning what every other caller in this module already trusts it to mean
    — a genuine failure (permission denied, I/O error), not routine absence.
    The alternative — parsing find's stderr to tell "path missing" apart from
    every other reason it might exit nonzero — is locale-dependent and
    fragile in exactly the way this module's own comments elsewhere warn
    against. If EVERY root is missing, `find` is never invoked at all and the
    probe still succeeds with an empty answer: a box that has never run
    anything is a confirmed "nothing active", the same tri-state answer
    `test_a_confirmed_empty_box_is_an_empty_set_not_none` already pins for an
    empty-but-present root.
    """
    # BOTH roots: full runs live under one and slices under the other, and a
    # worktree active in either is active. Missing roots are tolerated by
    # never reaching find's argv (see cassini-ds89 above) — the `-d` test
    # below is what makes that true, not find's own missing-path handling.
    out = recent_worktrees(model.cassini_roots(), days=STALE_AFTER_DAYS)
    if out.returncode != 0:
        return None
    return {line.strip() for line in out.stdout.splitlines() if line.strip()}


def remove_stale_images(
    mutator: daemon.Mutator, listed: daemon.ImageListing, *, active_wids: set[str] | None
) -> list[str]:
    """Remove per-worktree images for dormant worktrees, and old build cache.

    The reaper handles what cassini LABELS. Images are the one resource it
    causes to exist and cannot label — `docker compose build` produces them, so
    they carry compose's labels and a name, nothing of ours — and nothing had
    ever removed one (cassini-03k.42).

    Decides from the image listing and the dormancy reading it is handed
    (`reap.purge_stale_data()` reads both) and asks the daemon nothing but to
    remove: this module holds a mutator and no observer (cassini-ry7g.2).
    Raises when the listing failed, so the caller names it.
    """
    # None, not []: a failed `docker images` returns non-zero with EMPTY
    # stdout — the identical shape as a box with no stale images — and
    # reading that as "nothing stale" made housekeeping silently do
    # nothing and report success (cassini-s3nc, the same
    # empty-stdout-means-clean shape cassini-n782 fixed at the poll
    # boundary). The distinction now lives in image_repositories()'s
    # RETURN TYPE rather than in a returncode check every caller has to
    # remember (cassini-ry7g.1). Raising here — instead of swallowing —
    # lets the purge's caller route it to on_error.
    if listed.refs is None:
        raise RuntimeError(f"nothing purged: docker images failed: {listed.detail}")
    # Removed by the reference the listing gave, so the sweep can only name
    # an image the daemon just listed.
    listed_refs = {ref.name: ref for ref in listed.refs}
    images = [(ref.name, 0) for ref in listed.refs if ref.name != "<none>"]
    gone = []
    for name in reaper.stale_images(images, active_wids=active_wids):
        # check=False: docker refuses an image a container still uses, and
        # that refusal is correct — this is a cache sweep, not an eviction.
        mutator.remove_image(listed_refs[name])
        gone.append(name)
    # Build cache is PURE cache with no ownership question, and it is the
    # larger half: 152.3GB, 111.4GB reclaimable, on a box with 56GB free.
    #
    # BOUNDED BY SIZE, not by age. The first version used
    # `--filter until=336h` and reclaimed exactly nothing — with twenty
    # active worktrees every layer had been touched inside the window, so a
    # time filter spares all of it precisely when the box is busiest and
    # needs the space most. Measured before and after: 81% both times.
    #
    # A reserve keeps the most recently used cache up to a ceiling and drops
    # the rest, which is bounded, predictable, and actually reclaims. The
    # rebuild cost falls on the LEAST recently used layers, which is the
    # cheapest place for it to fall.
    mutator.prune_build_cache(keep_bytes=BUILD_CACHE_KEEP_BYTES)
    return gone


def supervisor_image_build(
    mutator: daemon.Mutator, *, root: str, stamped: str, current: str, source_refresh_failed: bool = False
) -> Callable[[], CompletedProcess]:
    """The build `rebuild_if_stale()` runs when the supervisor image is stale,
    through the `mutator` the caller was handed -- or a refusal, when this
    install cannot rebuild it at all.

    `images.assert_image_matches_source()` makes the supervisor image match
    the source that launched it. It used to REFUSE on mismatch. That was right
    about the danger -- a supervisor that comes up, runs OLD code and reports
    a confident result is exactly what this epic exists to prevent -- and
    wrong about the remedy: it stopped the run and made a person paste a
    docker build command. In practice it fired on edits to files the image
    never executes, three times in one evening, each time on a display change.

    Rebuilding keeps the invariant ABSOLUTE (the image always matches the source
    that launched it) while removing the friction. The alternative on the table
    was narrowing what the fingerprint covers, which trades a real guarantee for
    convenience; this trades only time, and only when something actually changed.
    A rebuild that fails still refuses loudly (`rebuild_if_stale()`): launching
    after a failed build would run whatever stale image is lying around, which
    is the original danger wearing a helpful face.

    A failed source-cache refresh cannot authorize a rebuild: content hashes
    cannot establish whether the cache is older than the image. A matching
    stamp still permits offline reuse, followed by the normal daemon digest
    confirmation. A mismatch also refuses when the install has no build
    context. Both decisions precede any rebuild announcement or daemon write.
    """
    if stamped != current:
        if source_refresh_failed:
            raise RuntimeError(
                f"cassini source cache refresh failed; refusing to rebuild {SUPERVISOR_IMAGE} "
                f"from possibly stale cached source (image={stamped or 'unstamped'}, source={current}). "
                "Check Git, repository access and local cache permissions, "
                "then re-run so the source cache can refresh. "
                "Offline use requires an existing image whose fingerprint matches the cached source."
            )
        # Installed without the build context (a wheel, say). Refuse rather than
        # run a stale image — the original behaviour, for the case that cannot
        # self-heal. As of cassini-iux8, a normal `uv tool install`/`uv build`
        # wheel DOES carry Dockerfile.supervisor (pyproject.toml's
        # [tool.hatch.build.targets.wheel.force-include]) and self-heals; if
        # this still fires, the install itself predates that fix or was built
        # some other way, so the message below names the actual remedy rather
        # than only the missing path (cassini-iux8: this refusal cost a live
        # reporter three launches and two bug reports treating a deterministic
        # install defect as an environmental race, because the old message
        # named only what was absent, not what to do about it).
        #
        # Nested under `stamped != current` rather than one combined `and`
        # condition (cassini-unhj): a MATCHING stamp must never reach this
        # refusal even when Dockerfile.supervisor happens to be genuinely
        # absent -- nothing here needs rebuilding, so nothing here needs a
        # build context. `tests/test_guards_wheel_ships_hard_refusal_files.py`
        # also specifically scans for this exact `if not ...exists(): raise`
        # SHAPE (AST-based, not text), which a compound `and` condition does
        # not match either.
        if not Path(root, "Dockerfile.supervisor").exists():
            raise RuntimeError(
                f"{SUPERVISOR_IMAGE} is stale (image={stamped or 'unstamped'}, source={current}) and "
                f"Dockerfile.supervisor is not available at {root} to rebuild it. This install cannot "
                "self-heal on its own; fix it with ONE of: (1) reinstall cassini from a full source "
                "checkout of its repo, e.g. `uv tool install --force <path-to-cassini-checkout>` (a "
                "wheel built by `uv build`/`uv tool install` from that checkout carries "
                "Dockerfile.supervisor and self-heals on its own from then on); or (2) rebuild the image "
                f"out-of-band from such a checkout with `docker build -f Dockerfile.supervisor -t "
                f"{SUPERVISOR_IMAGE} <path-to-cassini-checkout>` and re-run."
            )

    def build() -> CompletedProcess:
        # A concurrent cache refresh may move the checkout after its hash
        # was read. Freeze a private context and verify that exact copy before
        # handing it to the daemon; never hold the cache lock through a build.
        from cassini.fingerprint import image_fingerprint

        with fsutil.staging_dir("supervisor-source") as hold:
            staged = hold / "tree"
            try:
                shutil.copytree(
                    root, staged, symlinks=True, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__")
                )
                # Do not dereference repository links into private external
                # files, or let Docker consume mutable targets after hashing.
                if any(path.is_symlink() for path in staged.rglob("*")):
                    raise RuntimeError(
                        "cassini supervisor source contains symlinks; refusing an unstable build context"
                    )
                copied = image_fingerprint(root=str(staged))
            except OSError:
                raise RuntimeError(
                    "cassini source could not be staged for the supervisor build; re-run preparation"
                ) from None
            if copied != current:
                raise RuntimeError("cassini source changed while preparing the supervisor build; re-run preparation")
            return mutator.build_image(
                dockerfile=str(staged / "Dockerfile.supervisor"),
                tag=SUPERVISOR_IMAGE,
                context=str(staged),
                build_args={"CASSINI_SRC_FINGERPRINT": current},
            )

    return build


def mount_root(path: str) -> str:
    """The shared root a workdir lives under (/srv/sa-tests/<wid> -> /srv/sa-tests).

    Mounting the parent rather than the run directory itself, so the box's group
    ownership and the sibling worktrees behave exactly as they do for base.

    MATCHED against the known roots, not derived by path surgery: the old
    `"/".join(parts[:-1])` answered "/tmp/foo" for "/tmp/foo/bar", i.e. invented
    a root that is not one, which is the same private-signal disease as parsing
    identity out of a container name (cassini-fudf).
    """
    stripped = path.rstrip("/")
    for root in model.cassini_roots():
        if stripped.startswith(f"{root}/"):
            return root
    parts = stripped.split("/")
    return "/".join(parts[:-1]) if len(parts) > 2 else path


# cassini-djs9's REAL scenario, not just one machine relaunching twice: TWO
# DIFFERENT orchestrating machines (two Macs, or a Mac and `example`) can point
# `REMOTE_TEST_HOST` at the SAME box for the SAME worktree at once. A
# client-local mutex (`slots.wid_lock(slots.orchestrator_lock_base(), ...)`)
# cannot see across machines -- each one locks its own filesystem, so two
# invocations from two different clients race exactly as before. Closing
# THAT race needs a mutex the box itself arbitrates.
_RUN_LAUNCH_LOCK_TIMEOUT_S = 300  # image assert, push_box_copy, reap_expired can all run first
_RUN_LAUNCH_LOCK_STALE_S = 600  # a lock this old can only be a crashed holder that never released
_RUN_LAUNCH_LOCK_POLL_S = 2.0


@contextlib.contextmanager
def _box_run_launch_lock(base: str, wid: str) -> Iterator[None]:
    """An exclusive mutex held ON THE BOX itself, scoped to `wid`'s RUN
    launch — not on this process's own filesystem the way `slots.wid_lock()`
    is (see that function's own docstring for why `base` is never safe to
    hand it directly from here). Reached through `runtime._run_remote()`,
    exactly like every other box-touching operation that must work
    identically from the Mac, from `example`, or from the workload host
    itself: local `bash -c` when this process is on the box `host()` names
    (`runtime.on_host(host())`), `ssh` otherwise.

    `mkdir`, not `flock`. `_run_remote()` is one bounded round trip per call —
    it cannot hold a file descriptor open across this function's own
    multi-statement Python body the way a local `fcntl.flock()` held for a
    `with` block can. `mkdir` needs no held connection: it is atomic on any
    real filesystem (POSIX guarantees exactly one caller's `mkdir` of the
    same path succeeds), so two REMOTE `mkdir` attempts against the same
    path from two different machines still resolve to exactly one winner —
    which is the property this lock actually needs.

    Bounded on both sides, because `mkdir` does not get the kernel's
    crash-recovery guarantee `flock` does: a holder that dies between
    acquiring and releasing leaves a real, inert lock directory behind
    (nothing closes a file descriptor to release it). A lock older than
    `_RUN_LAUNCH_LOCK_STALE_S` — far longer than any real launch's own
    "image assert through docker run -d" window — is therefore treated as
    abandoned and reclaimed, and a lock this function cannot acquire within
    `_RUN_LAUNCH_LOCK_TIMEOUT_S` raises rather than waiting forever.
    """
    lock_dir = f"{base}/{slots.LOCKS_DIR}/{wid}-run-launch.d"
    owner_stamp = f"{lock_dir}/owner"
    started = time.monotonic()
    while True:
        made = try_make_launch_lock(lock_dir)
        outcome = made.stdout.strip().splitlines()[-1:] if made.stdout else []
        if outcome == ["0"]:
            break
        # cassini-v662 (AR-02): routed through the shared runtime.read_box_file()
        # primitive instead of a hand-rolled `cat ... 2>/dev/null` copy.
        # `expand_tilde=False` because `owner_stamp` is already a concrete,
        # already-expanded absolute path (built from `base` above), with no `~`
        # left to expand -- unlike sync.py's box_root, which can be the literal
        # unexpanded `~/cassini`. `or ""` preserves this call site's original
        # contract: `stamp` was always a (possibly empty) str, never `None` --
        # `read_box_file()` returns `None` for "missing/empty", which `float()`
        # below would raise `TypeError` on rather than the `ValueError` this
        # loop already catches.
        stamp = read_box_file(owner_stamp, expand_tilde=False) or ""
        try:
            age = time.time() - float(stamp)
        except ValueError:
            age = 0.0
        if age > _RUN_LAUNCH_LOCK_STALE_S:
            remove_box_tree(lock_dir)
            continue
        if time.monotonic() - started > _RUN_LAUNCH_LOCK_TIMEOUT_S:
            raise TimeoutError(
                f"could not acquire the box-side run-launch lock for {wid} within "
                f"{_RUN_LAUNCH_LOCK_TIMEOUT_S}s -- another orchestrating machine appears to be "
                f"mid-launch of the same worktree"
            )
        time.sleep(_RUN_LAUNCH_LOCK_POLL_S)
    try:
        yield
    finally:
        remove_box_tree(lock_dir)


def prepare_launch(*, base: str, kind: lbl.Kind, box: BoxFacts | None) -> None:
    """What a launch checks on the box before it touches a container, once the
    daemon is verified and the supervisor image is current: the box's own copy
    and preflight, and whether the box has the memory a full run needs.
    Raises on a refusal.

    `launch.start_run()` verifies the daemon and makes the supervisor image
    current (`images.assert_image_matches_source()`) first, so push_box_copy()'s
    rsync --delete and every reap and removal the launch performs inherit one
    verified identity (cassini-ockg).
    """
    # The box's own copy, at the same moment as the image check. Its only
    # consumer is the reaper cron, so a launch is the only thing that ever comes
    # along to notice it has drifted.
    sync_mod.push_box_copy()
    # cassini-qwv9: uv on PATH and `base`'s .slots writable, for THIS identity
    # -- before any docker/rebuild work, not after it fails because of one of
    # these.
    sync_mod.remote_preflight(base)

    # cassini-78ep: admission counted RUNS and never memory, so a box with 0 GB
    # available admitted a fifth full run under a cap of five and let the
    # OOM-killer end it half an hour later. Checked HERE, beside the other
    # box-readiness checks and before any image work: the same "find out before
    # a slot is held" placement remote_preflight() above already occupies.
    #
    # Kind.RUN ONLY. A slice is one container plus, at most, a warm database
    # sidecar -- nowhere near a full compose stack -- and DEFAULT_STACK_MEM_GB
    # is a full stack's figure. Applying it to slices would refuse work that
    # genuinely fits, which is the mirror image of the bug.
    #
    # A KNOWN, ACCEPTED RACE, stated rather than solved: two launches can both
    # read the same available figure seconds apart and both be admitted. The
    # window is probe-to-`docker run -d`; launches are human- and agent-paced
    # rather than a tight loop; same-wid launches already serialize on the two
    # locks below; and losing the race merely reproduces what happens on EVERY
    # launch today. Reserving memory at admission instead would need a box-side
    # ledger of admitted-but-not-yet-started stacks with expiry and
    # crash-recovery semantics -- a new stateful mechanism with failure modes of
    # its own, out of proportion to closing a seconds-wide window.
    if kind is lbl.Kind.RUN:
        declared_gb = box.mem_gb if box is not None else None
        needed_gb = declared_gb or DEFAULT_STACK_MEM_GB
        box_reading = top.host_stats()
        # cassini-tjzo: memory a dead daemon's containers still hold is
        # memory this launch cannot have, and no other surface would say so
        # unasked. Named before admission decides, so a refusal for memory
        # comes after the reason for it. Never stopped here: cassini removes
        # only what it can prove it owns.
        unmanaged = top.unmanaged_text(box_reading)
        if unmanaged:
            note(unmanaged, WARN)
        available_gb = measured_available_gb(box_reading)
        if available_gb is None:
            # Refuse-rather-than-degrade is about a measured SHORTAGE, not a
            # failed measurement. Blocking here would turn one flaky probe (or
            # a box whose /proc answered nothing) into a launch outage, so this
            # says so out loud and admits the run exactly as before this check
            # existed.
            note("the box reported no memory figures, so this launch was admitted unchecked", WARN)
        elif available_gb < needed_gb:
            whose = (
                "declared by this repo's profile"
                if declared_gb
                else "cassini's own default -- this repo's profile declares no mem_gb"
            )
            raise InsufficientBoxMemory(
                f"insufficient memory: {available_gb:.1f} GB available, "
                f"a full-run stack needs approximately {needed_gb:.0f} GB ({whose}). "
                "No run was launched. Wait for a run in flight to finish, or free memory on the box "
                "— admitting this one would either get it OOM-killed or let it manufacture timeouts "
                "that read as test failures."
            )


@contextlib.contextmanager
def launch_locks(*, kind: lbl.Kind, base: str, wid: str) -> Iterator[None]:
    """The locks a launch of `wid` holds from its ownership lookup to its
    `docker run -d`.

    cassini-djs9: two `cassini run` launches of ONE worktree can both pass
    main.py's own is_live() ATTACH guard before either's supervisor exists
    -- that check and this function's own `docker run -d` below are
    seconds-to-minutes apart (image assert, push_box_copy, reap_expired all
    run first), and main.py's guard cannot see across its own gap. Scoped
    to RUN, never TEST: a slice legitimately runs several-at-once beside a
    sibling of the SAME worktree (up to the slot cap), so locking every
    kind here would undo that, not fix a race.

    TWO locks, not one, because there are two different races to close:

      * `slots.wid_lock(slots.orchestrator_lock_base(), ...)` -- a cheap,
        in-process mutex scoped to whichever ONE machine is running this
        Python process right now. Closes the common case (one agent
        session relaunching `cassini run` after cassini-kloa's own
        dead-run-reads-as-idle misread) with no network round trip at all.
        NEVER `slots.wid_lock(base, ...)` -- `base` names a path on the
        BOX, and this function runs on the ORCHESTRATING machine, wherever
        `cassini run` was invoked from. The one time this shipped as
        `wid_lock(base, ...)` it crashed a real remote-orchestrated launch
        with `OSError [Errno 30] Read-only file system: '/srv'` -- see
        slots.wid_lock()'s own docstring for the full account, and why no
        test caught it (every test stubbed `base` as a writable tmp_path,
        so the REAL primitive was never combined with the REAL argument).

      * `_box_run_launch_lock(base, wid)` -- a mutex the BOX ITSELF
        arbitrates, reached the same way every other box-touching
        operation is (`runtime._run_remote()`). The local lock above cannot
        see across machines, so it does NOT close djs9's real scenario on
        its own: TWO DIFFERENT orchestrating machines (two Macs, or a Mac
        and `example`) pointed at the SAME box for the SAME worktree at
        once. Only a lock the box itself witnesses closes that.
    """
    with contextlib.ExitStack() as lock:
        if kind is lbl.Kind.RUN:
            lock.enter_context(slots.wid_lock(slots.orchestrator_lock_base(), f"{wid}-run-launch"))
            lock.enter_context(_box_run_launch_lock(base, wid))
        yield


def running_full_run(mine: model.Attribution, kind: lbl.Kind) -> str | None:
    """The supervisor of a full run of this worktree that is already up, when
    this launch is a full run too, or None. Decides only.

    Another start_run() for this SAME wid+kind won the race and is
    already up -- almost certainly a concurrent `cassini run` that
    passed main.py's own is_live() guard in the exact window this
    lock exists to close. Returning ITS name rather than falling
    through to a second `docker run -d` is what makes the LOSING
    invocation's outcome match what main.py's ATTACH branch already
    intended for it. Read off `mine.supervisors` (this function's
    own single containers_for(wid) query above) via
    model.kind_from_workdir(m.workdir) rather than a second,
    kind-scoped containers_for(wid, kind=RUN) call: a second query
    here would desync tests/data/qay8_write_side.json's frozen
    recording of this exact driver, which no capture.py session in
    this environment can refresh (see that file's own docstring).
    """
    if kind is not lbl.Kind.RUN:
        return None
    existing = next(
        (m for m in mine.supervisors if m.running and m.workdir and model.kind_from_workdir(m.workdir) is lbl.Kind.RUN),
        None,
    )
    return existing.id if existing is not None else None


def remove_previous_runs(
    mutator: daemon.Mutator, candidates: list[reaper.Candidate], mine: model.Attribution, *, wid: str, run_id: str
) -> None:
    """Remove what a previous run of `wid` left behind (`reaper.previous_runs`),
    sparing a concurrently live sibling.

    cassini-fu1: the label-driven half of clean-at-start, which described
    itself for months as the mechanism this module's crash-path argument rests
    on while having NO production caller at all. Wired here, and narrowed —
    the live set comes from the same canonical lookup kill reads, so a
    CONCURRENT sibling run of this worktree (a slice beside a full run: one
    wid, two invocations) is spared rather than destroyed.
    """
    live_run_ids = {m.run_id for m in mine.supervisors if m.running and m.run_id}
    occupied = {wid} if mine.occupies_box else set()
    for c in reaper.previous_runs(
        candidates, wid=wid, run_id=run_id, occupied_wids=occupied, live_run_ids=live_run_ids
    ):
        mutator.remove_containers([_listed(c.ref, daemon.ContainerRef)], because=f"a previous run of {wid} left it")
        print(f"[cassini] removed leftover {c.name} from a previous run", file=sys.stderr)


def supervisor_spec(
    *,
    wid: str,
    worktree: str,
    branch: str | None,
    run_id: str,
    base: str,
    workdir: str,
    suites: tuple[str, ...],
    command: list[str],
    max_parallel: int,
    forward: dict[str, str],
    kind: lbl.Kind,
    box: BoxFacts | None,
    required_services: tuple[str, ...],
    provisioning_services: tuple[str, ...],
    daemon_name: str,
    image: str,
    machine_max_runs: int | None,
    idle_timeout_minutes: int | None,
    project: str | None = None,
    billing_identity: str | None = None,
) -> daemon.SupervisorSpec:
    """The supervisor container a launch starts. Decides only.

    `machine_max_runs` (cassini-2i57.22) reaches the supervisor as
    MACHINE_MAX_RUNS_ENV in its container's environment, set from here
    alone: a value of that name in the caller's `forward` is dropped.

    `idle_timeout_minutes` (cassini-2i57.62) rides the supervisor's labels
    (labels.IDLE_TIMEOUT), for the fleet's controller to read in its look.
    """
    name = model.RunKey(wid, run_id).container_name(lbl.Role.SUPERVISOR.value)
    callers = {k: v for k, v in forward.items() if k not in SUPERVISOR_OWN_ENV}
    # Resolved once per launch: rootful and rootless daemons listen on
    # different paths, and this is the only place the difference reaches argv.
    _sock = runtime_docker_socket()
    billing_user = initiator.of(billing_identity)

    spec = daemon.SupervisorSpec(
        name=name,
        labels=lbl.build(
            role=lbl.Role.SUPERVISOR,
            wid=wid,
            worktree=worktree,
            branch=branch,
            run_id=run_id,
            kind=kind,
            # WHO. Not decorative: on a box several people and several
            # agents share, "whose run is this" is the first question asked
            # about a row nobody recognises, and nothing recorded it
            # (cassini-fy6). The local login name, because it is what the
            # person reading the table calls themselves.
            by=getpass.getuser(),
            project=project,
            initiator=billing_user.identifier if billing_user is not None else None,
            canonical_identity=billing_user.canonical if billing_user is not None else None,
            # WHERE. Slices run under /srv/sa-tests and full runs under
            # /srv/sa-runs, and a reader that rebuilt the path from the wid
            # got the other root's stale manifest (cassini-03k.37).
            workdir=workdir,
            # WHICH SERVICES MATTER, from the repo's own profile. It rides
            # the LABEL rather than the supervisor's argv because the
            # supervisor has no use for it — the DISPLAY does, and a label
            # is how every other per-run fact reaches it. It goes on this
            # container because it is the only one in the run cassini
            # creates: the services it names are made by `docker compose`
            # inside the run and carry none of our labels.
            required_services=required_services,
            # WHICH SERVICES MEAN THE STACK IS COMING UP, from the same
            # profile and riding the same container for the same reasons.
            # A second label rather than a second reading of the one above:
            # the rosters answer different questions and salesagent's own
            # two answers differ (cassini-os0).
            provisioning_services=provisioning_services,
            # HOW LONG ITS MACHINE MAY STAY IDLE AFTER IT, from the same
            # profile (cassini-2i57.62). The supervisor has no use for it
            # either: the fleet's controller, which has no profile, reads
            # it here in its own look of the machine.
            idle_timeout_minutes=idle_timeout_minutes,
            ttl=timedelta(hours=lbl.SUPERVISOR_TTL_HOURS),
        ),
        pids_limit=PIDS_LIMIT,
        socket=_sock,
        base=base,
        workdir=workdir,
        # The WORKDIR's root too, when it lives outside base: see
        # Mutator.run_supervisor().
        workdir_mount=None if workdir.startswith(base) else mount_root(workdir),
        expected_daemon=daemon_name,
        # cassini-2i57.22: the placed machine's limit rides the container's
        # environment beside the caller's variables (the one per-launch
        # channel to it), and only from here: a run pinned outside the fleet
        # carries none, whatever the caller's shell holds.
        #
        # cassini-ud13: the caller's variables ride as bare `-e NAME` words
        # (daemon.SupervisorSpec.forward), none of the names cassini sets
        # itself (SUPERVISOR_OWN_ENV); cassini's own values as `-e NAME=value`
        # (`settings`). A slice's supervisor is also told which names were
        # forwarded (FORWARDED_ENV), to hand them on to the slice's container;
        # a full run's command inherits the supervisor's environment whole.
        forward=callers,
        settings={
            **({MACHINE_MAX_RUNS_ENV: str(machine_max_runs)} if machine_max_runs is not None else {}),
            **({FORWARDED_ENV: ",".join(sorted(callers))} if kind is lbl.Kind.TEST and callers else {}),
        },
        # cassini-unhj: the DIGEST `images.assert_image_matches_source()`
        # confirmed, not the mutable SUPERVISOR_IMAGE tag — see
        # `confirmed_digest()`.
        image=image,
        command=[
            # NOT "cassini-supervisor" here: the image's ENTRYPOINT already is that,
            # and repeating it made argparse's REMAINDER swallow the entire flag
            # list — the container came up and exited 2 with a usage error. Caught
            # by running it; the argv-shape test could not see it, because the bug
            # is in how the ENTRYPOINT and the command COMBINE.
            "--run-id",
            run_id,
            "--wid",
            wid,
            "--base",
            base,
            "--workdir",
            workdir,
            # The slot cap must come from the SAME place the old path reads it
            # (REMOTE_TEST_MAX), or the two paths disagree about how many runs the
            # box allows — one fact, two sources, which is the disease this epic is
            # about. Observed: the supervisor queued on slots 0-1 while the wrapper
            # would have used a different number entirely.
            "--max-parallel",
            str(max_parallel),
            # Labelling facts the supervisor needs to stamp on the containers IT
            # creates. They ride the argv rather than being re-derived on the box:
            # the box has no git checkout to ask, and a second derivation of the
            # same fact is how this system got four definitions of liveness.
            "--worktree",
            worktree,
            *(["--branch", branch] if branch else []),
            # A slice runs in the app's own image against a warm sidecar, and it is
            # the SUPERVISOR that builds that argv — inside the slot, so the expiry
            # counts from when the work starts (cassini-llw). `kind` alone would not
            # say which suite, and the suite decides whether a database is needed.
            *(["--slice-suite", suites[0]] if kind is lbl.Kind.TEST and suites else []),
            # The repo's BOX-SIDE facts. The supervisor runs on a machine with no
            # checkout and no config directory, so it cannot read the profile the
            # client read — these have to travel. A profile that stops at the client
            # builds salesagent's image for every repo (cassini-5r7).
            *(["--compose-file", box.compose_file, "--service", box.service] if box else []),
            *(_db_args(box) if box else []),
            *([a for k, v in sorted((box.env if box else {}).items()) for a in ("--repo-env", f"{k}={v}")]),
            # cassini-5lzl: the repo's own non-suite gate steps. Same reason as
            # every flag above -- the supervisor cannot read the toml the
            # client read, and a step that stops at the client is a step
            # nothing grades, which is the silence this ticket exists to end.
            *([a for s in (box.gate_steps if box else ()) for a in ("--gate-step", profile.gate_step_arg(s))]),
            *[a for suite in suites for a in ("--suite", suite)],
            "--",
            *command,
        ],
    )
    return spec


@dataclass(frozen=True)
class KillRemoval:
    """What one kill attempt removed and spared, from the attribution it was handed.

    The removal half of a kill, and only that. `kill.py` reads the attribution
    first (`state.attributed`), hands it here, and afterwards reads and clears
    the networks and volumes of `earned_projects` and asks whether the worktree
    still reads live (cassini-ry7g.2): this module is given a mutator and
    values, so nothing in it can read the daemon.
    """

    supervisors: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    spared: tuple[str, ...] = ()
    # Projects whose networks and volumes this kill may remove. They carry the
    # project label but NOT working_dir, so they cannot be bounded the way the
    # containers are: they are earned only when a container of the project
    # resolved inside one of this wid's roots and was removed, not spared.
    earned_projects: tuple[str, ...] = ()


def remove_for_kill(
    mutator: daemon.Mutator,
    found: model.Attribution,
    refs: dict[str, daemon.ContainerRef],
    *,
    wid: str,
    force: bool,
) -> KillRemoval:
    """Remove this run's supervisor(s) and its compose stack. Reports what it spared.

    The stack is removed only for members the lookup reached by LABEL or by
    WORKDIR. A member reached only by compose PROJECT is reported and left
    alone: the project name is not cassini's to control (test-stack.sh exports
    `adcp-test-$$`, a PID from the supervisor's own namespace), so authorising
    a removal on it would let killing one worktree destroy another's stack.

    `found.conflicts` -- live RUN_SCOPED siblings (supervisors AND slices,
    cassini-sxfp) of this wid outside the lookup's scope -- are obeyed, not
    removed: their workdirs are spared unless `force`, the "owned it alone"
    guard promoted from an invisible inline `if` to something a caller must
    look at and CAN print. A conflicting SLICE carries no workdir label
    (`run_slice_supervised` never stamps one), so surfacing it widens nothing
    this function removes -- see `state.attributed()`'s comment on the
    `conflicts` block for why.

    Removes only what `refs` names: a member's id is a string anyone could have
    typed, and the `Mutator` takes only a container the daemon listed.
    """
    spared_workdirs = {c.workdir for c in found.conflicts if c.workdir} if not force else set()
    supervisors: list[str] = []
    for m in found.supervisors:
        mutator.remove_containers([refs[m.id]], because=f"the kill of {wid} found this supervisor")
        supervisors.append(m.id)

    removed: list[str] = []
    spared: list[str] = []
    for m in found.stack:
        if not m.removable:
            spared.append(m.id)  # project-only: reported, never destroyed
            continue
        if m.workdir in spared_workdirs:
            spared.append(m.id)
            continue
        mutator.remove_containers([refs[m.id]], because=f"the kill of {wid} reached it by {m.reach.value}")
        removed.append(m.id)

    earned = {m.workdir for m in found.stack if m.removable and m.workdir and m.workdir not in spared_workdirs}
    return KillRemoval(
        supervisors=tuple(supervisors),
        removed=tuple(removed),
        spared=tuple(spared),
        earned_projects=found.projects if earned else (),
    )


def remove_networks(mutator: daemon.Mutator, networks: list[daemon.NetworkName]) -> list[str]:
    """Remove each network the daemon listed, by name, and return the names.

    Named individually rather than pruned: a prune is a blast radius nobody
    can predict. Containers first, always: a network cannot be removed while
    one is attached, so a caller clears the project's containers before this.
    """
    for net in networks:
        mutator.remove_network(net)
    return [net.name for net in networks]


def remove_volumes(mutator: daemon.Mutator, volumes: list[daemon.VolumeName]) -> list[str]:
    """Remove each volume the daemon listed, by name, and return the names.
    Named individually for the reason `remove_networks()` gives."""
    for vol in volumes:
        mutator.remove_volume(vol)
    return [vol.name for vol in volumes]


# Compose's ownership signal — the labels that let us clean the app's stack
# without the app repo cooperating and without a label of ours. Defined in
# model.py (one vocabulary, cassini-fudf); aliased here because this module and
# its tests have always spelled them unqualified.
COMPOSE_PROJECT = model.COMPOSE_PROJECT
COMPOSE_WORKDIR = model.COMPOSE_WORKDIR


def remove_project_containers(
    mutator: daemon.Mutator, ids: list[daemon.ContainerRef], *, project: str, workdir: str
) -> str:
    """Remove a compose project's containers that resolved inside `workdir`,
    and say how many went. `launch.remove_compose_stack()` reads them by BOTH
    terms, project and working_dir: the project name only FINDS candidates,
    the working_dir is what authorises removing them (cassini-fudf)."""
    mutator.remove_containers(ids, because=f"compose project {project} was created in {workdir}")
    return f"{project}: {len(ids)} container(s)"


def slice_report_name(run_id: str) -> str:
    """Where THIS slice leaves the report its own result is judged from.

    Relative to the workdir, which the slice container and the supervisor both
    have mounted, so neither needs to be told where the other put it.

    KEYED ON run_id (cassini-ksd2). This was a fixed `.cassini-slice.xml`, and a
    workdir is reused by every sequential slice of one worktree -- so pytest
    wrote all of them to the same path and `supervisor.run()` graded whatever
    file was sitting there. A slice whose pytest died before writing anything
    was read as its PREDECESSOR's seven executed tests and reported as a pass:
    a false green built on another run's evidence. Nothing unlinked the old
    file, and no unlink could have fixed it either -- two slices of one worktree
    can be in flight at once (see sync.clean_sweep_protects()'s own note about a
    "still-in-flight sibling slice"), so a shared name is a collision even
    without staleness.

    Same identity, same reasoning as `supervisor.supervisor_log_name(run_id)`
    (cassini-x5ap): run_id is what everything else in this codebase already
    threads for "which run is this about", so the file cannot collide with a
    concurrent or prior run's and needs no bookkeeping to stay unique.

    Unlike the supervisor log, NO fixed-name pointer is left behind. That
    symlink exists because `cassini logs <wid>` is a real reader holding no run
    id; this report has no such reader -- both are inside `supervisor.run()` and
    both hold run_id -- so the fixed name is gone rather than demoted. A name
    that does not exist cannot be read stale.

    `sync.clean_sweep_protects()` spares this family from the box mirror's full
    sweep by its whole name, not by an exact one: sync.py's PER_RUN_NAME_RE
    spares a per-run file only when its whole relative name carries a 32-hex
    run id (cassini-3y1j). `tests/test_sync_tree_full_sweep_default.py` pins
    the two spellings together.
    """
    return f".cassini-slice-{run_id}.xml"


def slice_result_is_trustworthy(*, collected: int, executed: int) -> bool:
    """Whether a slice's exit code may be believed.

    The reported defect was a false GREEN, which is the worst kind because a red
    run gets looked at:

        cassini test bdd <path>   ->  24 skipped in 0.09s, exit=0
        saci  test bdd <path>     ->  24 passed  in 39.72s

    Same worktree, same commit. The tests skipped THEMSELVES — conftest_db.py
    calls pytest.skip() when DATABASE_URL is unset — so nothing errored and
    pytest exited 0. Measured on the box, same file, only that variable
    differing: 4 skipped/exit=0 versus 4 passed/exit=0.

    Restoring the variable fixes today. It does not survive a database outage, a
    renamed container or a malformed DSN, each of which silently returns every
    slice to green. So the durable rule is this one: a slice that collected tests
    and executed none is a failure, whatever the reason.

    SEMANTICS, stated rather than discovered: 100% skipped is RED. A genuine
    platform-skipif selection that skips everything will now fail the slice. That
    is the intended line — a run that exercised nothing must not report success —
    and the caller prints it, so whoever meets it first reads a decision instead
    of inferring one.

    Nothing collected is also not a pass. `pytest tests/integration/__init__.py`
    gives "collected 0 items, no tests ran in 0.03s" and exits 0; that is the same
    false green with a smaller number.
    """
    return collected > 0 and executed > 0


def executed_counts(junit_xml: str) -> tuple[int, int]:
    """(collected, executed) from a junit report, or (0, 0) when unreadable.

    `--junitxml` rather than `--json-report`: core pytest, no plugin. Its
    <testsuite> attributes carry tests/skipped/failures/errors, which IS the
    collected-versus-executed question. pytest-json-report happens to be present
    in salesagent's image and is absent by default everywhere else, where every
    slice would die on "unrecognized arguments".

    A missing or unparseable report returns (0, 0) — which
    `slice_result_is_trustworthy` calls NOT trustworthy. That direction is
    deliberate and is the lesson of cassini-qay.21, where a staleness detector
    reads a manifest from a directory nothing writes it to, so its input is always
    absent and the check has never once fired. A check whose input can vanish must
    treat the vanishing as failure, not as consent.
    """
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(junit_xml)
    except Exception:
        return (0, 0)
    suite = root if root.tag == "testsuite" else root.find("testsuite")
    if suite is None:
        return (0, 0)
    try:
        total = int(suite.get("tests") or 0)
        skipped = int(suite.get("skipped") or 0)
    except ValueError:
        return (0, 0)
    return (total, max(total - skipped, 0))


def exit_code_matches_suites(*, exit_code: int, failed: int, errors: int) -> bool:
    """Whether the run's exit code is ABOUT the suites, or about something else.

    One integer was carrying three facts:

        the tests failed
        a tool the suite wanted was missing
        the container was killed (137)

    `subprocess.run(command).returncode` becomes `manifest.exit_code` becomes what
    `cassini status` prints, so a caller sees an integer and cannot tell which it
    is holding. Run sa-602eec0b exited 1 over 0 failures because
    run_all_tests.sh's security audit could not find `uvx`; the sentence saying so
    was printed and discarded, and the integer survived.

    So this does not decide whether the run is GOOD. It decides whether the exit
    code is a statement about the tests at all. When it is not, the caller has to
    name a different cause — the numbers are the attribution.

    Both directions matter and it is one predicate deliberately:

        exit 1 over 0 bad outcomes   a false RED  — this bug
        exit 0 over 5 bad outcomes   a false GREEN — cassini-qay.11's shape

    `errors` is counted alongside `failed` because pytest reports them
    separately, and an error means the harness broke rather than the code being
    wrong. The run that motivated this had 2086 errors and NO `failed` key at
    all, so a reconciler reading only failures would have been blind to precisely
    the run it exists for.
    """
    return (exit_code == 0) == (failed + errors == 0)


def _ttl_text(ttl: timedelta) -> str:
    """A TTL as a reader says it: `1h`, `90m`, `30s`."""
    seconds = int(ttl.total_seconds())
    if seconds and seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds and seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def ttl_reap_death(exit_code: int, *, expires_at: str | None) -> str:
    """The sentence for a slice the reaper removed at its TTL (cassini-fcfa),
    in place of `signal_death()`'s, whose OOM-killer guess is wrong here.

    Names the signal the same way, then the cause the supervisor recorded,
    the expiry it rests on (derived from the slice's own start since
    cassini-rmo4.2), and the remedy. The owner's ruling is that the hour
    stays, so the remedy is a smaller slice, not a longer TTL. The TTL is read
    from the policy mapping the reaper reads, so the sentence cannot outlive a
    change to it."""
    decoded = model.decode_signal(exit_code)
    arithmetic = f" ({decoded[1]} = SIGKILL)" if decoded is not None else ""
    ttl = _ttl_text(lbl.TTL_BY_ROLE[lbl.Role.SLICE])
    when = f" (expired {expires_at})" if expires_at else ""
    return (
        f"exit={exit_code} is a signal death{arithmetic}, and not a memory kill: this slice was reaped "
        f"at its {ttl} TTL{when}. cassini's reaper removes a slice's tests container {ttl} after it "
        f"started, whether or not it is still running, so the suite was cut off mid-run. Split the "
        f"slice into smaller ones that each finish inside {ttl}."
    )
