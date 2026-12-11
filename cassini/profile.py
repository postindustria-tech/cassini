"""What is true of ONE repo, read from that repo instead of compiled into this one.

Nine salesagent facts were written into this tool: the suite vocabulary, the id
prefix `sa-`, the compose file and service that build the test image, the
sidecar's image and credentials, and the marker files that gate `cassini prime`.
A second repo cannot use any of them, and agent-stark — sitting on the wrong
host because it kept its own hand-rolled offload rather than adopt a tool that
only speaks salesagent — is what that costs.

## Where a profile comes from

Four places, first hit wins:

1. ``$CASSINI_PROFILE``            — an explicit path, for CI and one-offs
2. ``<root>/.cassini.toml``        — a PRIVATE repo commits its own
3. ``<root>/pyproject.toml`` ``[tool.cassini]`` — the same, without a new file
4. ``cassini/profiles/*.toml``     — shipped HERE, selected by marker match

(4) is not a fallback; it is the answer to a real contradiction. `salesagent` is
a public repo other people build, and `docs/architecture/topology.md` and `cassini/identity.py`
both say this toolchain's facts deliberately do not go into it — a committed
`.cassini.toml` there would publish `/srv/sa-runs`, the box conventions and the
run-slot model. But keying an out-of-tree profile on the worktree NAME needs one
hand-maintained copy per worktree (about 110 of them today) and none of them
exist ON THE BOX, where cassini also runs — so the wid would differ between Mac
and box, which is the two-sources-of-truth disease in the worst possible place.

Shipping salesagent's profile here publishes nothing, ships with the package so
the box has it, and is one file. The cost, stated plainly: cassini keeps knowing
about salesagent. It already does — this repo ships `bin/salesagent-remote-run`.

## The profile is BI-MODAL

The client half (which suite, which id, which command) is resolved on the Mac.
The box half (build this compose service, start THIS database image) executes
inside the supervisor container, which has no checkout, no config directory and
no way to read the file the client read. Those values RIDE THE SUPERVISOR ARGV,
exactly as ``--worktree`` and ``--slice-suite`` already do for the same reason.

A profile that only reaches the Mac builds the wrong image on the box.

## The contract (cassini-txgi.2)

What a repo OWES this tool, and what happens when it does not pay:

- ``compose_file`` and ``service`` — ALWAYS required, no default. A profile
  that omits either is refused by ``_require()``, naming the field and the
  file, the moment `load()` reads it. Guessing here would mean building
  salesagent's own image under a name this repo never declared
  (cassini-59s.3).
- ``needs_db`` — optional, and empty is a real, complete answer: "none of my
  suites touch a database." A repo this is true of never has to write
  ``[tool.cassini.db]`` at all.
- ``mem_gb`` — optional, and saying nothing is a real, complete answer:
  "I have not measured my stack." A repo that says nothing is admitted
  against ``lifecycle.DEFAULT_STACK_MEM_GB`` instead, cassini's own
  conservative figure. Saying something that is not a positive number IS
  refused, by ``_mem_gb()``, for the reason every other refusal here
  exists: a repo that tried to declare itself is owed an answer.
- ``[tool.cassini.db]`` (``image``/``user``/``password``/``db``/
  ``tmpfs_size``) — required ONLY when ``needs_db`` names at least one
  suite, and then ALL FIVE fields are required together, by ``_require_db()``
  right beside ``_require()``. A profile that says a suite needs a database
  without saying what database used to reach the supervisor as
  ``--db-image ""``, read as `None` there, and silently started
  salesagent's own postgres instead (lifecycle.py's now-deleted PG_USER/
  PG_PASS/PG_IMAGE/PG_TMPFS_SIZE, cassini-txgi.1) — a REAL database, just
  the wrong repo's. Refused here instead, before a slot is even held.
- ``idle_timeout_minutes`` — optional, and saying nothing is a real,
  complete answer: "the fleet's pool decides." How long a fleet machine may
  stay idle after this repo's full run before the fleet deletes it
  (cassini-2i57.62). ``cassini run`` stamps it on the run's supervisor
  (``labels.IDLE_TIMEOUT``), the fleet's controller reads it there in its
  own look, and the run that ended last on a machine sets that machine's
  timeout; a run that set none leaves its pool's ``idle_timeout_minutes``
  (30 by default). At most 60 minutes, the reaper's ``CORPSE_TTL``: the
  supervisor that carries it is removed then, so a longer timeout could not
  hold (cassini-2i57.66 owns lifting that). Anything but a whole number of
  minutes from 1 to 60 is refused by ``_idle_timeout_minutes()``. A Hetzner
  server past it is still kept to the end of its paid hour.
- ``[tool.cassini.machine_types."<type>"]`` — optional, and saying nothing
  is a real, complete answer: "I have measured no machine type." An entry
  must say which measurement it comes from (``measured``) and may set
  ``env``; an entry without the citation, with a key it does not know, or
  with a variable that is not a name and a value is refused by
  ``_machine_types()``. cassini seeds only measured values, and an
  uncited one cannot be told from a guess.
- ``[tool.cassini.bake]`` (``repo``/``branch``/``inputs``/``build``) --
  optional, and saying nothing means "the fleet's image pre-builds nothing
  of mine". A table that is there must hold all four, each in its shape,
  or ``_bake()`` refuses it by key (cassini-2i57.17). ``for_bake()``, not
  ``load()``, picks the profile ``cassini fleet bake`` reads.
- ``forward_env`` -- optional, and saying nothing means "my runs need no
  variable from the caller". The NAMES of variables a launch forwards from
  the caller's shell, or, for a name the shell leaves unset or empty, from
  this profile's secrets file, ``~/.config/cassini/<profile name>.env``
  (cassini-ud13). The file holds one ``NAME=value`` per line, NAME in
  capitals, digits and ``_`` (``#`` comments
  and blank lines skipped, one pair of surrounding quotes stripped, a value
  on one line: a JSON credential such as ``GAM_SERVICE_ACCOUNT_JSON`` goes in
  minified; a name set twice takes the later line). It must be the
  caller's own regular file, mode 600 or stricter, outside the repository,
  or the launch is refused (exit 2, nothing synced or launched). A name the
  file sets that the profile does not forward is ignored, and named; one
  set to no value is only counted. A profile with no ``forward_env`` never
  reads the file. No value is ever printed or put on an argv: the banner
  names each key and where it came from.
- The file itself must PARSE. A `.cassini.toml` (or `pyproject.toml`
  `[tool.cassini]`) that exists but fails to parse is a repo that tried to
  declare itself and is owed a refusal naming the file — not silence that
  reads exactly like "this repo never wrote one," which could fall all the
  way through to `shipped()`'s marker match and hand back salesagent's
  facts if the two repos happen to share even one marker filename.

Every refusal above is a `ProfileError`, raised by name, never a fallback to
another repo's shape — the property cassini-59s.3 established for two
fields, cassini-txgi.2 extends to the whole contract.
"""

from __future__ import annotations

import enum
import json
import os
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import tomllib

from cassini import reaper, runenv

# Shipped profiles live beside this module so they are packaged with it — the
# box needs them and has no checkout to read.
PROFILE_DIR = Path(__file__).resolve().parent / "profiles"

ENV_VAR = "CASSINI_PROFILE"
LOCAL_NAME = ".cassini.toml"
PYPROJECT_TABLE = ("tool", "cassini")


class ProfileError(ValueError):
    """A profile omits a field this tool cannot guess on its behalf.

    Not the same silence as `_read`'s malformed-TOML path: THAT lets a repo
    with no config at all keep working exactly as before, because it never
    claimed to have a profile. THIS is a repo that DID declare one and left a
    required field out of it — inheriting the dataclass default there would
    silently hand it salesagent's compose_file/service, which is the bug this
    exists to end. Raised, not swallowed: the caller sees which repo, which
    file and which field, rather than a build that fails three layers later
    against a compose file that was never this repo's.
    """


class GateVerdict(str, enum.Enum):
    """What a run's own evidence says about ONE declared gate step.

    FOUR values, and the distinction between the last two is the whole point
    of cassini-5lzl. `FAILED` means the step ran and said so. `ABSENT` means
    nothing in this run's evidence says it ran AT ALL -- and collapsing that
    into `FAILED` (or, as before this ticket, into nothing whatsoever) is the
    reported bug: salesagent's audit block has three branches and two of them
    print no "Running security audit" line at all, so "we never saw it" is a
    real, reachable state that a single pattern cannot tell apart from a
    failure. Both are non-clean; only one of them is a claim about the step's
    own result.

    A `str` enum, like `labels.Kind`, so the value written into the manifest
    and the value a reader branches on cannot drift.
    """

    PASSED = "passed"
    FAILED = "failed"
    # Declared, not skipped, and this run's evidence carries neither signal.
    ABSENT = "absent"
    # The profile itself said not to expect this one here. A legitimate
    # declared choice, reported EVERY run, and never a failure.
    SKIPPED = "skipped"


@dataclass(frozen=True)
class GateStep:
    """One thing the repo's own runner does that is NOT a pytest suite.

    salesagent's `./scripts/security-audit.sh` is the motivating case: invoked
    by `run_all_tests.sh` since af74a1769, it writes no `*.json` report ever,
    so no reporting surface in this tool mentioned it pass or fail for over
    two months of "green" runs. A FAILING one surfaced only as the generic
    "NOT the tests — exit=1 over 0 failures" line, which named nothing.

    cassini does NOT invoke the step. `cassini run` execs the repo's own
    `run_command` verbatim and the step is already part of what that command
    does; this declaration only tells cassini how to NOTICE the step's outcome
    and report it distinctly from the suite numbers. That boundary is
    cassini-txgi's, restated: the runner is the specification.

    ## Why TWO patterns rather than one

    An earlier sketch of this field carried a single `log_pattern`. It cannot
    work, and the reason is the bug itself: the audit block's text differs per
    branch, and the ABSENCE of a success line means "never observed", which is
    NOT the same fact as "failed". One pattern forces those together. So a
    step declares its success signal and, optionally, its failure signal, and
    anything else is `ABSENT` -- said as absence of evidence, out loud.

    `fail_pattern` is checked FIRST: a log that carries both (a retry, a
    per-package line) describes a step that did not pass.

    `report` names an evidence FILE the runner drops beside its results, and
    it is the PREFERRED channel: `run_all_tests.sh:226` invokes the audit
    under `2>/dev/null`, so a missing tool's "command not found" is invisible
    and only the echo survives. The file's CONTENT is graded by the same two
    patterns, so there is one grading rule here, not two.

    `skip_reason` is the escape hatch for a profile that genuinely does not
    want a step graded in cassini's context (credentials unavailable on a
    shared box). It is reported on every run and never touches the exit code:
    a stated choice is not a failure. Silence still is.
    """

    name: str
    # Where to look. Empty means "this run's own tee'd supervisor log".
    report: str = ""
    pass_pattern: str = ""
    fail_pattern: str = ""
    skip_reason: str = ""


@dataclass(frozen=True)
class Db:
    """The per-worktree database a suite needs, when it needs one."""

    image: str = ""
    user: str = ""
    password: str = ""
    db: str = ""
    tmpfs_size: str = ""


@dataclass(frozen=True)
class MachineType:
    """The run variables measured on one machine type (cassini-9rx5.32).

    `env` is what a full run placed on a machine of this type starts with,
    over cassini's box defaults and under the fleet configuration's own env
    table and the caller's exports; empty means the defaults are the
    measured ones there. `measured` says where the figures come from (a bead,
    a date, the machine and commit), and the run banner prints it.
    """

    measured: str
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Bake:
    """What `cassini fleet bake` pre-builds into the fleet's image, as the
    repo declares it in `[tool.cassini.bake]` (cassini-2i57.17).

    The bake builds the repo once on a builder, as a run builds it, so the
    image holds the build cache every run on a server booted from it reuses
    (fleet/bake.py, cassini-9rx5.41). Which repo, which commit and which
    build were salesagent literals in fleet/bake.py, the repository and the
    inputs again in scripts/fleet-cron.sh (the review's AR-08):
    docs/architecture/topology.md says a repository's facts live in its
    profile, never in the tool.

    `repo` is where the controller reads the branch and the builder fetches
    the commit, anonymously: the builder holds no credential, so a private
    repository cannot be baked. `branch` is the one whose head a bake
    pre-builds. `inputs` are the files whose content decides how much of a
    run's build the image's cache serves: their digest labels the image,
    and `cassini fleet bake --if-changed` bakes only when it moved. `build`
    is the shell lines that build the repo as a run does, run in order by
    `sh -eu` as the runner in the checkout, under the compose project the
    bake names in COMPOSE_PROJECT_NAME, as a run's build runs under its own.
    """

    repo: str
    branch: str
    inputs: tuple[str, ...]
    build: tuple[str, ...]


@dataclass(frozen=True)
class Profile:
    """One repo's facts. Every field this tool used to hardcode.

    Frozen, because a profile is read once and then travels — to the argv
    builder on the Mac and, in its box-side half, to the supervisor. A mutable
    profile is a fact that can differ between the two ends of that wire.
    """

    name: str = ""
    # WHERE this came from, in words a reader can act on. The search order has
    # four entries and no way to see which one won — so when the wrong image
    # gets built, "which file did it read?" had to be re-derived by hand.
    source: str = ""
    id_prefix: str = "sa-"
    # NO default, unlike every field above and below: those genuinely have a
    # safe fallback (an empty prefix, no markers, an empty command). These two
    # do not — "docker-compose.e2e.yml" / "tests" used to sit here, and a
    # profile that never mentioned either field got them anyway, which is
    # salesagent's shape handed to a repo that never asked for it
    # (cassini-59s.3). `kw_only` so a caller must name them rather than get
    # them positionally from a field list that keeps growing.
    compose_file: str = field(kw_only=True)
    service: str = field(kw_only=True)
    markers: tuple[str, ...] = ()
    suites: dict[str, str] = field(default_factory=dict)
    needs_db: tuple[str, ...] = ()
    command: tuple[str, ...] = ()
    # An OPT-IN override for a NARROWED slice (cassini test <suite>) that
    # takes precedence OVER `command` when set (cassini-c9w.3). `command`
    # already serves as agent-stark's real, live slice template (its image
    # bakes a venv for a login shell, so plain `pytest <args>` cannot run) and
    # nothing here changes that — a repo happy sharing one template for both
    # its full run (cassini-59s.1) and its slices keeps using `command` alone.
    # This field exists for a repo that needs the two to DIVERGE: "run
    # everything" and "run just tests/unit -k foo" are different commands, and
    # one shared template cannot express both once a repo actually needs the
    # difference. Substituted the same way as `command` ({args}, {workdir})
    # plus {suite}, since a slice — unlike a full run — is always scoped to
    # one suite. Declaring none means "I have not said": `command` (if set)
    # or cassini's own direct-pytest default (lifecycle.slice_command())
    # applies exactly as it did before this field existed.
    slice_command: tuple[str, ...] = ()
    # What `cassini run` executes (cassini-59s.1) — a SECOND field, not a second
    # meaning for `command`. `command` already carries two incompatible answers
    # depending on the reader: slice_argv() branches on `if not prof.command`,
    # where EMPTY means "use the fast, byte-for-byte-tested direct-pytest path"
    # (salesagent's own slices, pinned by
    # tests/test_per_repo_facts.py::TestSalesagentsArgvIsUnchanged) and NON-EMPTY
    # means "use `command` as my slice template instead" (agent-stark's path).
    # A full run needs `command`-shaped data to be non-empty for salesagent too
    # (`./run_all_tests.sh`) — setting `command` itself would flip slice_argv's
    # branch for every salesagent slice and break the no-regression gate above.
    # Two genuinely different questions, two fields: a repo happy sharing one
    # template for both (agent-stark, today) sets `command` AND `run_command` to
    # the same value — there is no fallback from one to the other, because a
    # silent fallback recreates exactly the ambiguity this field exists to end.
    # Declaring none means "I have not said": `cassini run` refuses with a
    # named-field error, the same "fail loud, never inherit salesagent's shape"
    # rule `_require` already applies to `compose_file`/`service` (cassini-59s.3).
    # Substituted the same way as `command` ({workdir}); the caller's own args
    # are appended verbatim afterward, never folded into one token (run_argv()).
    run_command: tuple[str, ...] = ()
    # What this repo's TARGETED full-run form -- `cassini run ci <target>
    # [args...]` -- does NOT grade, in the repo's own words, printed once in the
    # launch banner of every targeted run (cassini-u1yn). A targeted run is
    # whatever the repo's runner makes of it, and that can be far narrower than
    # the CI job the caller is trying to reproduce: salesagent's runner hands it
    # to a host runner with no in-network stack, so a targeted BDD run grades
    # a2a/mcp/rest and never e2e_rest, and went green on exactly the leg the
    # caller was asking about. Only the repo knows what its targeted form
    # skips, so it says so here rather than cassini guessing from the target's
    # shape. Declaring none (the default) means "I have not said": nothing is
    # printed, and the banner is exactly what it was before this field existed.
    targeted_run_note: str = ""
    env: dict[str, str] = field(default_factory=dict)
    # Per-suite additions to `env`. A SIBLING of it rather than a nested table,
    # because _from_mapping str()s every value in `env` — a subtable there would
    # arrive as one flag `-e bdd={'BDD_E2E_ENABLED': 'false'}`. Merged with `env`
    # by main.box_facts, which is the one place that knows both the profile and
    # the suite.
    suite_env: dict[str, dict[str, str]] = field(default_factory=dict)
    # NAMES, not values — the opposite shape from `env`/`suite_env` above.
    # `env` bakes a STATIC value this repo's tests always need (a test-only API
    # key, an encryption key) straight into the profile file; this instead lists
    # variable NAMES the caller's own ambient shell may set per-invocation, to be
    # read from `os.environ` at `cassini run` time and forwarded onto the
    # supervisor exactly as main.FORWARD_ENV's hardcoded nine are (cassini-evp3).
    #
    # FORWARD_ENV exists because a repo's own test infra (tox.ini `pass_env`, a
    # compose file's `environment:` list) can wire a knob all the way through and
    # still never see it, because cassini dropped it before the box was ever
    # reached — the caller gets no error, the run exits 0, the data one sweep
    # existed to produce just never shows up. FORWARD_ENV's hardcoded tuple only
    # covers salesagent's own knobs and needs a second, hand-synced edit in
    # bin/salesagent-remote-run for each one (main.py's own comment above that
    # tuple already names this as the disease cassini-i04 fixed, one level in).
    # A second repo's own tuning knob had no way to join that list at all short
    # of editing cassini's source — this field is that way, declared beside the
    # rest of what makes a repo's test infra itself, rather than compiled here.
    #
    # Merged with FORWARD_ENV, never replacing it: salesagent's nine keep
    # forwarding for every repo with no profile at all (`prof` can be None on
    # the `start-run` path), and a repo that lists a name here gets it in
    # ADDITION, not instead. Still an allowlist, on purpose — forwarding all of
    # `os.environ` would carry the caller's entire shell (credentials, an
    # unrelated project's own env) into a supervisor's environment, which
    # `docker inspect` shows anyone with box access. (Its values are on no
    # argv: each rides as a bare `-e NAME`, cassini-ud13.) A name has to be
    # asked for, either by cassini or by the repo that wants it, never
    # volunteered by the caller having merely exported it.
    #
    # A name the caller's shell leaves unset or empty is read from this
    # profile's secrets file, `~/.config/cassini/<name>.env`
    # (`$XDG_CONFIG_HOME/cassini/` when set), one NAME=value per line
    # (cassini-ud13): how a credential reaches a run launched from a shell
    # that never had it. The shell still wins. The file is refused unless it
    # is the caller's own regular file, mode 600, outside the repository;
    # cassini/forwarded.py has the format. `cassini run`, `cassini start-run`
    # and `cassini test` all read it through main._forwarded(), and only when
    # this field names something; a slice forwards these names only, not
    # main.FORWARD_ENV's. A name cassini sets in the supervisor itself
    # (lifecycle.SUPERVISOR_OWN_ENV: PATH, HOME, DOCKER_HOST, ...) is not
    # forwarded.
    forward_env: tuple[str, ...] = ()
    # Which compose services a run genuinely DEPENDS ON, by name. Matched as a
    # prefix, for the same reason model._PROVISIONING_PREFIXES is: the real box
    # runs `server-gw0` … `server-gw7` beside `server`, and an exact-match set
    # would call every fast-bdd-path instance ancillary.
    #
    # The display's question is "what is this RUN doing", and a container
    # healthcheck answers a different one. Only the repo knows which of its
    # services carry the run and which are sidecars that go amber under load,
    # so it says so here rather than in a heuristic compiled into this tool.
    # Declaring none is a real answer and means "I have not said" — a reader
    # must then behave exactly as it did before this field existed
    # (cassini-qay.6).
    required_services: tuple[str, ...] = ()
    # Which compose services mean the stack is COMING UP. Prefix-matched too, and
    # a SEPARATE list from the one above rather than a second use of it.
    #
    # They are different questions with opposite failure modes. Over-declaring
    # `required_services` fires a false alarm; under-declaring THIS one makes a
    # run disappear — cassini reads a workspace whose stack is booting as "idle",
    # which is what a second repo saw because model._PROVISIONING_PREFIXES named
    # only salesagent's services (cassini-os0). salesagent's own two answers
    # differ, which is the proof: `creative-pg` and `postgres` are deliberately
    # not required, and a database coming up is exactly what coming up looks like.
    #
    # Declaring none means "I have not said", and a reader must then fall back to
    # what it did before this field existed.
    provisioning_services: tuple[str, ...] = ()
    db: Db = field(default_factory=Db)
    # `[tool.cassini.sync] include` (cassini-g3sf): gitignored paths this repo
    # still wants mirrored — a pinned release bundle, a fetched fixture corpus,
    # anything a CI prepare step writes into a path the repo's OWN .gitignore
    # deliberately hides from git itself. `--exclude-standard` in
    # repo.git_manifest()'s main pass is correct for build residue but leaves
    # `cassini run`/`cassini test` with no way to reproduce a job whose prepare
    # step wrote a gitignored artifact — the suite collects nothing and exits 0,
    # which reads as a pass. A SEPARATE sub-table, not a top-level field, because
    # this is the one knob about the SYNC step itself rather than about the
    # suite/image/command triad every other field describes; nested under `sync`
    # leaves room for a second sync-only knob later without another top-level
    # name. Declaring none (the default) changes nothing: `git_manifest()`'s
    # `include` parameter defaults to the same empty tuple.
    sync_include: tuple[str, ...] = ()
    # `[[tool.cassini.gate.steps]]` (cassini-5lzl): the non-suite steps this
    # repo's own runner performs, which cassini otherwise cannot see at all --
    # they write no `*.json` report, so `results.summarize()` has nothing to
    # loop over and says nothing, pass or fail. A SUB-TABLE under `gate`, and
    # an ARRAY of them, for the same reason `sync_include` is nested under
    # `sync`: this is about the shape of the repo's GATE rather than about the
    # suite/image/command triad every other field describes, and a repo with a
    # second such step should add a table, not a second top-level name.
    #
    # Declaring none (the default) changes nothing at all: nothing is graded,
    # no line is printed, and the outcome is computed exactly as it was before
    # this field existed -- the same "declaring none means I have not said"
    # rule `required_services`/`sync_include` already make.
    gate_steps: tuple[GateStep, ...] = ()
    # How much memory ONE full run of this repo needs, in GB (cassini-78ep).
    #
    # OPTIONAL, and declaring none is a real, complete answer -- the same
    # `needs_db` convention this module's own contract states above: "I have
    # not said." A reader must then behave exactly as it did before this
    # field existed, except that admission applies cassini's own
    # `lifecycle.DEFAULT_STACK_MEM_GB` instead, which is the one figure
    # cassini can defend on a repo's behalf without being told.
    #
    # DECLARED rather than measured, on purpose. Measuring it would mean
    # attributing resident memory across the ~25 containers of a live stack
    # through a docker daemon that stops answering under exactly the pressure
    # being measured -- the incident that opened cassini-78ep watched
    # `cassini stats` return `reachable=unknown` at the moment the number
    # would have mattered. Only the INCREMENT one more stack adds needs a
    # figure at all: the box's own MemAvailable already prices in every stack
    # currently running.
    #
    # A repo whose stack is genuinely smaller than the default declares a
    # smaller number rather than being refused over-conservatively; a repo
    # whose stack is bigger declares a bigger one and stops being admitted
    # onto a box that could never have held it.
    mem_gb: float | None = None
    # How long a fleet machine may stay idle after this repo's full run, in
    # whole minutes, before the fleet deletes it (cassini-2i57.62). None
    # means "I have not said": the machine's pool decides, by its own
    # idle_timeout_minutes. It rides the run's supervisor as a label
    # (labels.IDLE_TIMEOUT), where the fleet's controller, which has no
    # profile, reads it in its look of the machine.
    idle_timeout_minutes: int | None = None
    # Measured run variables per machine type (cassini-9rx5.32), keyed by a
    # provider server type (`c7a.24xlarge`, `ccx63`) or a permanent machine's
    # name (`worker-a-vm`): the type fleet placement chose the run's machine
    # by (fleet.service.Placement.machine_type). runenv.choose, through
    # main.run(), is the one reader. Declaring none means "I have measured
    # no type": every run starts exactly as it did before this field existed.
    machine_types: dict[str, MachineType] = field(default_factory=dict)
    # `[tool.cassini.bake]` (cassini-2i57.17): what the fleet's image
    # pre-builds of this repo. None means "nothing": a repo whose runs the
    # fleet does not pre-build declares none. fleet/bake.py, through
    # for_bake(), is the one reader.
    bake: Bake | None = None

    def matches(self, root: str) -> bool:
        """Whether this profile describes the repo at `root`.

        By MARKER FILE, which is what `is_salesagent_repo` already did — the
        same three files, moved from a literal in main.py to data here.
        A profile with no markers never matches by fingerprint; it has to be
        chosen deliberately, which is what a committed `.cassini.toml` is.
        """
        return bool(self.markers) and all(os.path.exists(os.path.join(root, m)) for m in self.markers)

    def needs_database(self, suite: str) -> bool:
        return suite in self.needs_db


def gate_step_arg(step: GateStep) -> str:
    """A `GateStep` as its `--gate-step` supervisor argv value.

    The profile is BI-MODAL (see this module's header): the supervisor
    container has no checkout and no config directory, so a step declared only
    on the client is a step the box never grades. These cross the wire exactly
    as `--compose-file`/`--db-image` already do.

    JSON, not the `KEY=VALUE` shape `--repo-env` uses, and the difference is
    forced rather than stylistic: a regex and a free-text skip reason both
    legitimately contain `=` and `;`, which an environment variable's NAME
    cannot. `sort_keys` so one step always serialises to one string -- an argv
    that varies by dict ordering is not comparable between two launches.
    """
    return json.dumps(
        {
            "name": step.name,
            "report": step.report,
            "pass_pattern": step.pass_pattern,
            "fail_pattern": step.fail_pattern,
            "skip": step.skip_reason,
        },
        sort_keys=True,
    )


def gate_step_from_arg(raw: str) -> GateStep:
    """`gate_step_arg`'s inverse, kept beside it so the two spellings of this
    one wire format cannot drift apart."""
    payload = json.loads(raw)
    return GateStep(
        name=str(payload.get("name") or ""),
        report=str(payload.get("report") or ""),
        pass_pattern=str(payload.get("pass_pattern") or ""),
        fail_pattern=str(payload.get("fail_pattern") or ""),
        skip_reason=str(payload.get("skip") or ""),
    )


def _require(raw: dict[str, Any], key: str, *, source: str) -> str:
    """`raw[key]` as a non-empty string, or a `ProfileError` naming the gap.

    Distinct from every other `raw.get(...) or <default>` line below: those
    defaults are genuinely optional (a repo with no `markers` just never
    fingerprint-matches; a repo with no `env` just sets none) and inheriting
    a shipped default costs nothing to guess wrong. `compose_file`/`service`
    are not — the shipped default IS salesagent's own value, so guessing it
    for a repo that never said so builds THAT repo's image under a name it
    never declared.
    """
    value = raw.get(key)
    if not value:
        where = f" in {source}" if source else ""
        raise ProfileError(
            f"profile{where} is missing required field {key!r} "
            f"(no default is used, so it cannot silently inherit salesagent's {key})"
        )
    return str(value)


def _gate_steps(raw: dict[str, Any], *, source: str) -> tuple[GateStep, ...]:
    """`[[tool.cassini.gate.steps]]` as `GateStep`s, or a `ProfileError`
    naming the gap.

    RAISES rather than degrading, on the same reasoning as `_require` above:
    a repo that DECLARED a gate step and left out the one thing that says
    whether it passed has asked cassini to grade something it has no way to
    grade. Skipping it silently would recreate the exact defect this field
    exists to end -- a step that is neither passed, nor failed, nor mentioned.
    A repo that declares no steps at all reaches none of this.
    """
    gate_raw = raw.get("gate") or {}
    steps_raw = gate_raw.get("steps") or ()
    where = f" in {source}" if source else ""
    out: list[GateStep] = []
    for entry in steps_raw:
        if not isinstance(entry, dict):
            raise ProfileError(f"profile{where} has a [[tool.cassini.gate.steps]] entry that is not a table")
        step = GateStep(
            name=str(entry.get("name") or ""),
            report=str(entry.get("report") or ""),
            pass_pattern=str(entry.get("pass_pattern") or ""),
            fail_pattern=str(entry.get("fail_pattern") or ""),
            # `skip` in the file, `skip_reason` on the dataclass: the TOML key
            # is what a profile author types beside `name`, the field name is
            # what a reader of this code needs to see is a REASON and not a
            # boolean. A bare `skip = true` would be a skip that never says
            # why, and an unexplained skip in a report is indistinguishable
            # from the silence this whole ticket is about.
            skip_reason=str(entry.get("skip") or ""),
        )
        if not step.name:
            raise ProfileError(
                f"profile{where} declares a [[tool.cassini.gate.steps]] entry with no 'name' "
                "(the name is what every report line about this step is keyed on)"
            )
        if not step.skip_reason and not step.pass_pattern:
            raise ProfileError(
                f"profile{where} declares gate step {step.name!r} with no 'pass_pattern' and no 'skip' "
                "reason — cassini would have no way to tell whether it passed, and a step it cannot "
                "grade is the silence this field exists to end"
            )
        out.append(step)
    return tuple(out)


def _require_db(needs_db: tuple[str, ...], db: Db, *, source: str) -> None:
    """`db` names every field a declared `needs_db` actually needs, or a
    `ProfileError` naming what is missing.

    cassini-txgi.2: the other half of the contract `_require()` already
    states for `compose_file`/`service`. A profile that says at least one
    suite `needs_db` but never filled in (or only partly filled in)
    `[tool.cassini.db]` used to sail through here with empty strings, ride
    the supervisor argv as `--db-image ""`, and only fail once INSIDE the
    supervisor container -- cassini-txgi.1's `_require_db()` (lifecycle.py,
    a different function of the same name and shape, one wire-side and one
    client-side) is what catches that today, but by then a slot was already
    held and an image already built for a run that could never have
    succeeded. Refusing HERE, before any of that starts, is strictly
    earlier and cheaper, not a duplicate: a profile that will never need a
    database (the common case -- `needs_db` empty) never has to declare
    `[tool.cassini.db]` at all, exactly as before.
    """
    if not needs_db:
        return
    missing = [
        field for field, value in (("image", db.image), ("user", db.user), ("password", db.password),
                                    ("db", db.db), ("tmpfs_size", db.tmpfs_size))
        if not value
    ]  # fmt: skip
    if missing:
        where = f" in {source}" if source else ""
        raise ProfileError(
            f"profile{where} declares needs_db={list(needs_db)!r} but "
            f"[tool.cassini.db] is missing field(s) {', '.join(missing)} "
            "(no default is used, so it cannot silently start salesagent's database "
            "instead of this repo's own)"
        )


def _mem_gb(raw: dict[str, Any], *, source: str) -> float | None:
    """`mem_gb` as a positive number of GB, None when the profile never said,
    or a `ProfileError` when it said something that is not one.

    Never a silent 0.0 for an unreadable value, and never a silent None
    either: both would read downstream as "this repo has not declared its
    memory", which is a DIFFERENT statement from "this repo declared
    something cassini could not understand", and only the second one is a
    profile owed an answer -- the same distinction `_read()` draws between an
    absent file and a malformed one. A zero would be worse still: admission
    compares available memory against this figure, so 0 means "always admit",
    which is precisely the unbounded admission cassini-78ep exists to end.
    """
    value = raw.get("mem_gb")
    if value is None:
        return None
    where = f" in {source}" if source else ""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ProfileError(
            f"profile{where} declares mem_gb={value!r}, which is not a number -- it is how many "
            "GB of memory ONE full run of this repo needs, and admission compares it against "
            "what the box reports available"
        ) from None
    if parsed <= 0:
        raise ProfileError(
            f"profile{where} declares mem_gb={value!r}; a stack needs a POSITIVE number of GB, "
            "and zero or less would mean 'admit this run onto any box no matter how full'"
        )
    return parsed


def _idle_timeout_minutes(raw: dict[str, Any], *, source: str) -> int | None:
    """`idle_timeout_minutes` as a positive whole number, None when the
    profile never said, or a `ProfileError` when it said something that is
    not one (cassini-2i57.62).

    Whole minutes, as the fleet configuration's own idle_timeout_minutes
    is read: `30.5`, `"30"` and `true` are typos, not timeouts. Zero is
    refused too: it would delete a fleet machine the moment its run ended,
    before its follower could pull what the run left. And at most the
    reaper's CORPSE_TTL: the run's supervisor carries the value to the
    fleet, and the reaper removes it that long after the run ends, so a
    longer timeout could not hold (cassini-2i57.66 owns lifting that)."""
    value = raw.get("idle_timeout_minutes")
    if value is None:
        return None
    where = f" in {source}" if source else ""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ProfileError(
            f"profile{where} declares idle_timeout_minutes={value!r}, which is not a positive whole number of "
            "minutes -- it is how long a fleet machine may stay idle after this repo's full run before the "
            "fleet deletes it"
        )
    cap = reaper.CORPSE_TTL // timedelta(minutes=1)
    if value > cap:
        raise ProfileError(
            f"profile{where} declares idle_timeout_minutes={value!r}, more than {cap}: a longer timeout cannot "
            f"hold, because the run's supervisor that carries it to the fleet is reaped {cap} minutes after the "
            "run ends, and the pool's own timeout applies from then (cassini-2i57.66 owns lifting that)"
        )
    return value


_MACHINE_TYPE_KEYS = frozenset({"measured", "env"})


def _machine_types(raw: dict[str, Any], *, source: str) -> dict[str, MachineType]:
    """`[tool.cassini.machine_types."<type>"]` as `MachineType`s, or a
    `ProfileError` naming the file, the type and what is wrong.

    The `env` table is read by runenv.parse_env_table, which reads
    fleet/config.py's `env` tables too (a name is an environment variable
    name; a value is a non-empty string or a whole number, never a bool), so
    one variable reads the same, and is refused in the same words, from
    either file (cassini-2i57.10). `measured` is required because an uncited
    figure is not a measurement.
    """
    where = f" in {source}" if source else ""
    out: dict[str, MachineType] = {}
    for kind, entry in (raw.get("machine_types") or {}).items():
        what = f"profile{where} machine_types entry {kind!r}"
        if not isinstance(entry, dict):
            raise ProfileError(f'{what} is not a table (measured = "...", env = {{ NAME = value }})')
        unknown = sorted(set(entry) - _MACHINE_TYPE_KEYS)
        if unknown:
            raise ProfileError(f"{what} has unknown key(s) {', '.join(unknown)}; allowed: env, measured")
        measured = entry.get("measured")
        if not isinstance(measured, str) or not measured.strip():
            raise ProfileError(f"{what} has no 'measured': say which measurement its values come from")
        env = runenv.parse_env_table(entry.get("env", {}), error=ProfileError, where=what)
        out[str(kind)] = MachineType(measured=measured, env=env)
    return out


_BAKE_KEYS = ("repo", "branch", "inputs", "build")


def _bake(raw: dict[str, Any], *, source: str) -> Bake | None:
    """`[tool.cassini.bake]` as a `Bake`, None when the profile has no such
    table, or a `ProfileError` naming the file and the key.

    Every key is required and has no default, as `_require` holds
    `compose_file`: a bake of a guessed branch or a guessed list of inputs
    is a bake of the wrong thing, billed. `repo` and `branch` are one word
    each, as git and the builder's script take them; `inputs` is a list of
    paths relative to the repository's root, one line each; `build` a list
    of one-line shell commands, which the builder's script runs as lines.
    """
    table = raw.get("bake")
    if table is None:
        return None
    where = f" in {source}" if source else ""
    what = f"profile{where} [tool.cassini.bake]"
    if not isinstance(table, dict):
        raise ProfileError(f"{what} is not a table (repo, branch, inputs, build)")
    unknown = sorted(set(table) - set(_BAKE_KEYS))
    if unknown:
        raise ProfileError(f"{what} has unknown key(s) {', '.join(unknown)}; allowed: {', '.join(_BAKE_KEYS)}")

    def word(key: str, example: str) -> str:
        value = table.get(key)
        if not isinstance(value, str) or not value or value.startswith("-") or any(c.isspace() for c in value):
            raise ProfileError(f"{what} needs {key!r} as one word, such as {example!r}; it has {value!r}")
        return value

    def lines(key: str, what_each: str) -> tuple[str, ...]:
        value = table.get(key)
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(v, str) and v.strip() and "\n" not in v and "\r" not in v for v in value)
        ):
            raise ProfileError(
                f"{what} needs {key!r} as a non-empty list of {what_each}, one line each; it has {value!r}"
            )
        return tuple(value)

    repo = word("repo", "https://github.com/<owner>/<repo>.git")
    branch = word("branch", "main")
    inputs = lines("inputs", "paths from the repository's root")
    bad = [path for path in inputs if path.startswith(("/", "-")) or ".." in path.split("/")]
    if bad:
        raise ProfileError(f"{what} 'inputs' holds {bad!r}, not paths inside the repository")
    return Bake(repo=repo, branch=branch, inputs=inputs, build=lines("build", "shell commands"))


def _from_mapping(raw: dict[str, Any], *, name: str, source: str = "") -> Profile:
    db_raw = raw.get("db") or {}
    sync_raw = raw.get("sync") or {}
    needs_db = tuple(raw.get("needs_db") or ())
    db = Db(
        image=str(db_raw.get("image") or ""),
        user=str(db_raw.get("user") or ""),
        password=str(db_raw.get("password") or ""),
        db=str(db_raw.get("db") or ""),
        tmpfs_size=str(db_raw.get("tmpfs_size") or ""),
    )
    _require_db(needs_db, db, source=source)
    return Profile(
        name=str(raw.get("name") or name),
        source=source,
        id_prefix=str(raw.get("id_prefix") or "sa-"),
        compose_file=_require(raw, "compose_file", source=source),
        service=_require(raw, "service", source=source),
        markers=tuple(raw.get("markers") or ()),
        suites=dict(raw.get("suites") or {}),
        needs_db=needs_db,
        command=tuple(raw.get("command") or ()),
        slice_command=tuple(raw.get("slice_command") or ()),
        run_command=tuple(raw.get("run_command") or ()),
        targeted_run_note=str(raw.get("targeted_run_note") or ""),
        env={str(k): str(v) for k, v in (raw.get("env") or {}).items()},
        suite_env={
            str(suite): {str(k): str(v) for k, v in (vals or {}).items()}
            for suite, vals in (raw.get("suite_env") or {}).items()
        },
        forward_env=tuple(str(v) for v in (raw.get("forward_env") or ())),
        required_services=tuple(str(s) for s in (raw.get("required_services") or ())),
        provisioning_services=tuple(str(s) for s in (raw.get("provisioning_services") or ())),
        sync_include=tuple(str(g) for g in (sync_raw.get("include") or ())),
        gate_steps=_gate_steps(raw, source=source),
        mem_gb=_mem_gb(raw, source=source),
        idle_timeout_minutes=_idle_timeout_minutes(raw, source=source),
        machine_types=_machine_types(raw, source=source),
        bake=_bake(raw, source=source),
        db=db,
    )


def _read(path: str) -> dict[str, Any] | None:
    """A TOML table, or None when the file does not exist.

    cassini-txgi.2: ABSENCE and MALFORMED used to be the same None, and that
    conflation was the bug -- a `.cassini.toml` that exists but fails to
    parse (a typo, an unclosed table) fell through `load()`'s search order
    exactly like a repo that never wrote one at all, all the way to
    `shipped()`'s marker match. A repo that genuinely tried to declare
    itself got told nothing, or worse, silently got salesagent's facts if it
    happened to share a marker file. Absence (OSError: no file there) stays
    quiet -- that IS "no profile here", the legitimate, common case every
    caller already handles. A file that exists and fails to parse is a repo
    that tried and was owed an answer, so this raises instead, naming the
    file. `shipped()` (below) is the one caller allowed to treat that the
    same as absence -- a broken file cassini itself packages must not take
    every OTHER repo's `cassini test` down with it.
    """
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except OSError:
        return None
    except tomllib.TOMLDecodeError as exc:
        raise ProfileError(f"profile at {path} is not valid TOML: {exc}") from exc


def _table(doc: dict[str, Any], path: tuple[str, ...]) -> dict[str, Any] | None:
    node: Any = doc
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node if isinstance(node, dict) else None


def shipped() -> list[Profile]:
    """Every profile packaged with cassini, in a stable order.

    Sorted by filename so two profiles that both match a repo resolve the same
    way on every machine — an ordering that depends on directory iteration is
    the same class of bug as the monitor picking whichever row Docker listed
    first.
    """
    if not PROFILE_DIR.is_dir():
        return []
    out = []
    for f in sorted(PROFILE_DIR.glob("*.toml")):
        # cassini-txgi.2: `_read()` now raises on malformed TOML rather than
        # returning None, so a REPO'S OWN broken `.cassini.toml` is refused by
        # name instead of silently falling through to here. A shipped file
        # that fails to parse is a different failure entirely -- cassini's
        # own packaging bug, not a caller's -- and must not take every OTHER
        # repo's `cassini test` down with it, so it is skipped exactly as
        # absence always was.
        try:
            doc = _read(str(f))
        except ProfileError:
            continue
        if doc is None:
            continue
        raw = _table(doc, PYPROJECT_TABLE) or doc
        out.append(_from_mapping(raw, name=f.stem, source=f"shipped with cassini ({f.name})"))
    return out


def load(root: str) -> Profile | None:
    """This repo's profile, or None when it has none.

    None is a real answer, not a failure: `cassini prime` must stay silent in a
    repo cassini knows nothing about, and a tool that assumed every directory
    was salesagent is exactly what this module ends.
    """
    explicit = os.environ.get(ENV_VAR)
    if explicit:
        doc = _read(explicit)
        if doc is not None:
            raw = _table(doc, PYPROJECT_TABLE) or doc
            return _from_mapping(raw, name=Path(explicit).stem, source=f"$CASSINI_PROFILE ({explicit})")

    local = os.path.join(root, LOCAL_NAME)
    doc = _read(local)
    if doc is not None:
        raw = _table(doc, PYPROJECT_TABLE) or doc
        return _from_mapping(raw, name=os.path.basename(root), source=local)

    doc = _read(os.path.join(root, "pyproject.toml"))
    if doc is not None:
        table = _table(doc, PYPROJECT_TABLE)
        if table is not None:
            return _from_mapping(
                table, name=os.path.basename(root), source=os.path.join(root, "pyproject.toml [tool.cassini]")
            )

    for candidate in shipped():
        if candidate.matches(root):
            return candidate
    return None


def for_bake() -> Profile:
    """The profile `cassini fleet bake` pre-builds (cassini-2i57.17): the one
    `$CASSINI_PROFILE` names when it is set, else the one profile shipped
    with cassini that declares `[tool.cassini.bake]`, salesagent's.

    Not load()'s search: the fleet's controller bakes from a cassini
    install, in no checkout of the repository it bakes, and the image is
    the fleet's, whichever repository a run comes from.

    Raises ProfileError, naming the file, for a profile that declares no
    bake or a malformed one, for a `$CASSINI_PROFILE` that names no file,
    and when no shipped profile, or more than one, declares a bake.
    """
    explicit = os.environ.get(ENV_VAR)
    if explicit:
        doc = _read(explicit)
        if doc is None:
            raise ProfileError(f"${ENV_VAR} names {explicit}, which does not exist")
        raw = _table(doc, PYPROJECT_TABLE) or doc
        found = _from_mapping(raw, name=Path(explicit).stem, source=f"${ENV_VAR} ({explicit})")
        if found.bake is None:
            raise ProfileError(
                f"profile in {found.source} declares no [tool.cassini.bake] table, so nothing says what the "
                "fleet's image pre-builds"
            )
        return found
    declaring = [candidate for candidate in shipped() if candidate.bake is not None]
    if len(declaring) == 1:
        return declaring[0]
    if not declaring:
        raise ProfileError(
            f"no profile shipped with cassini ({PROFILE_DIR}) declares a [tool.cassini.bake] table, so nothing says "
            "what the fleet's image pre-builds"
        )
    raise ProfileError(
        "several profiles shipped with cassini declare [tool.cassini.bake] "
        f"({', '.join(candidate.source for candidate in declaring)}): name the one to bake in ${ENV_VAR}"
    )
