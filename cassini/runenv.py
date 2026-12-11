"""What a full run starts with: its run variables, chosen key by key (cassini-2i57.10).

Two decisions, each with one owner here:

- **What an `env` table may hold.** The fleet configuration has one on a
  machine or a pool (cassini-9rx5.13) and the profile one per machine type
  (cassini-9rx5.32). Both feed the same run, so both are read by
  `parse_env_table()`, and one bad value is refused in the same words from
  either file. Each caller passes its own error type and says where the table
  is (the review's DRY-02).
- **Which value a run gets.** `choose()` takes every row of the precedence
  (docs/architecture/fleet.md, "Run variables") and returns the run's variables
  together with which row each came from, so `cassini run`'s banner prints
  the same answer the launch forwards. It was decisions in main.py, the
  module nothing may import, beside the banner lines (the review's LR-01).

Pure, and standard library only: `fleet/config.py` and `profile.py` import
it, and neither may import the other.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

# --- an env table ----------------------------------------------------------

# An environment variable name.
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def parse_env_table(table: object, *, error: Callable[[str], Exception], where: str) -> dict[str, str]:
    """`table` as the strings the run's shell will see, or `error(message)`
    raised, the message starting with `where`.

    A name is an environment variable name. A value is a non-empty string or
    a whole number, never a bool: bool is an int subclass, and
    `E2E_WORKERS = true` is a typo, not a 1."""
    if not isinstance(table, dict):
        raise error(f"{where} `env` must be a table of variable names to values, such as env = {{ E2E_WORKERS = 2 }}")
    env: dict[str, str] = {}
    for name, value in table.items():
        if not ENV_NAME.fullmatch(name):
            raise error(
                f"{where} `env` name {name!r} is not an environment variable name "
                "(letters, digits and _, not starting with a digit)"
            )
        whole = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        if not whole and not (isinstance(value, str) and value.strip()):
            raise error(f"{where} `env` {name} must be a non-empty string or a whole number")
        env[name] = str(value)
    return env


# --- the precedence --------------------------------------------------------

# The variables that engage salesagent's per-worker bdd path (run_all_tests.sh
# provisions E2E_WORKERS server stacks; BDD_XDIST_N sizes the in-process bulk).
# A run that does not exercise bdd gets neither from rows 2 to 4.
BDD_PATH_ENV = frozenset({"E2E_WORKERS", "BDD_XDIST_N"})

# salesagent run_all_tests.sh's `_CI_BOX_FLOOR_GB`: the least Docker MemTotal
# its high tier starts at, the tier `box_defaults()` is sized for.
BOX_DEFAULTS_FLOOR_GB = 86


def bdd_engaged(args: Sequence[str]) -> bool:
    """Whether this run will exercise bdd, ported verbatim from the wrapper's
    own `case "${1:-ci}" in quick) ;; ci) [ -z "${2:-}" ] && _engage=1 ;;
    *bdd*) _engage=1 ;; esac` — a bare `ci`/no args (a full run) or an explicit
    suite naming bdd engages the two-pass e2e path; `quick` and an explicit
    suite list without bdd do not. Reads only the FIRST token, exactly as the
    bash `case` statement does (it pattern-matches `$1` alone, never `$@`).
    """
    mode = args[0] if args else "ci"
    if mode == "quick":
        return False
    if mode == "ci":
        return len(args) < 2
    return "bdd" in mode


def box_defaults(args: Sequence[str]) -> dict[str, str]:
    """salesagent's own box fast-profile for a FULL run, ported from
    bin/salesagent-remote-run's `export VAR="${VAR:-default}"` lines (genuinely
    repo-specific tuning policy, not a Profile field — see cassini-59s.1's own
    architect-review note on why it is not in profile.py). Defaults only:
    every row above it wins, as `${VAR:-default}` leaves an already-exported
    value untouched.

    The fallback for a machine nobody sized (cassini-9rx5.13): a single host
    (no fleet configuration, or REMOTE_TEST_HOST pinned), or a fleet machine
    with no `env` table, and only one at the runner's high tier, which
    `choose()` checks (cassini-9rx5.19). E2E_WORKERS is not among them:
    run_all_tests.sh's memory tier decides it from the machine's own `docker
    info`: 8 at worker-a-vm's 196 GB, as before. BDD_XDIST_N stays: the script
    cannot derive it.
    """
    out = {"BDD_DIST": "load", "PYTEST_XDIST_AUTO_NUM_WORKERS": "16", "INTEGRATION_XDIST_N": "auto"}
    if bdd_engaged(args):
        out["BDD_XDIST_N"] = "16"
    return out


class Layer(enum.Enum):
    """The rows of the precedence, highest first (docs/architecture/fleet.md,
    "Run variables")."""

    EXPORTED = 1  # a variable the caller exports
    MACHINE = 2  # the chosen machine's `env` table in the fleet configuration
    TYPE = 3  # the profile's measured entry for the machine's type
    BOX = 4  # cassini's box defaults


class NoBoxDefaults(enum.Enum):
    """Why row 4 gave the run nothing."""

    TABLE = "the machine has an env table"
    UNDER_FLOOR = "the machine's memory is under the floor"
    NO_READING = "the machine gave no memory reading"


@dataclass(frozen=True)
class RunEnv:
    """One full run's variables, and where each came from."""

    # What the run is handed: every row's values, the highest row winning.
    env: dict[str, str]
    # What each row offered, after the bdd rule: a row that offered nothing
    # is absent, and a type entry that offers nothing is present and empty.
    offered: dict[Layer, dict[str, str]]
    # Which row each of `env`'s values came from.
    source: dict[str, Layer]
    # Why row 4 offered nothing, or None when it offered the box defaults.
    no_box_defaults: NoBoxDefaults | None
    # The memory reading row 4 was decided on, when one was read.
    mem_total_gb: float | None

    def overridden(self, layer: Layer) -> dict[Layer, list[str]]:
        """The names `layer` offered whose value a higher row gave the run
        instead, by that row, highest first."""
        by: dict[Layer, list[str]] = {}
        for name in sorted(self.offered.get(layer, {})):
            winner = self.source[name]
            if winner is not layer:
                by.setdefault(winner, []).append(name)
        return {winner: by[winner] for winner in sorted(by, key=lambda row: row.value)}


def choose(
    args: Sequence[str],
    *,
    exported: Mapping[str, str],
    machine_env: Mapping[str, str],
    type_env: Mapping[str, str] | None,
    mem_total_gb: float | None,
) -> RunEnv:
    """A full run's variables, key by key, highest row first.

    1. `exported`: what the caller exports, of the names the run forwards.
    2. `machine_env`: the chosen machine's `env` table from the fleet
       configuration (cassini-9rx5.13), empty when there is none or nothing
       placed the run.
    3. `type_env`: the profile's measured values for the machine's type
       (cassini-9rx5.32); None when the type has no entry, empty for an
       entry that keeps the defaults.
    4. The box defaults, only when the machine has no table and its measured
       MemTotal (`mem_total_gb`) reaches the runner's high tier
       (cassini-9rx5.19). No reading counts as below: the runner reads
       `docker info` itself.

    A table replaces the box defaults rather than layering over them: a 30 GB
    server that inherited a key its table leaves out would be sized for
    worker-a-vm again, while one left out falls to the runner's own tier for
    that machine. It does not replace the type's values, which were measured
    on that hardware, while one pool's table covers every type the pool
    lists. Below the floor the runner's own memory tier decides every
    variable the type's values leave out: BDD_XDIST_N=16 beside the 0
    per-worker stacks it picks under 32 GB makes salesagent refuse the bdd
    suite, and beside the 2 it picks at 32-85 GB it is sized for a 196 GB box.

    A run that does not exercise bdd gets no `BDD_PATH_ENV` variable from
    rows 2 to 4; what the caller exports it always gets.
    """
    engaged = bdd_engaged(args)

    def applies(values: Mapping[str, str]) -> dict[str, str]:
        return {k: v for k, v in values.items() if engaged or k not in BDD_PATH_ENV}

    if machine_env:
        no_box: NoBoxDefaults | None = NoBoxDefaults.TABLE
    elif mem_total_gb is None:
        no_box = NoBoxDefaults.NO_READING
    elif mem_total_gb < BOX_DEFAULTS_FLOOR_GB:
        no_box = NoBoxDefaults.UNDER_FLOOR
    else:
        no_box = None
    offered: dict[Layer, dict[str, str]] = {}
    if exported:
        offered[Layer.EXPORTED] = dict(exported)
    if machine_env:
        offered[Layer.MACHINE] = applies(machine_env)
    if type_env is not None:
        offered[Layer.TYPE] = applies(type_env)
    if no_box is None:
        offered[Layer.BOX] = box_defaults(args)
    env: dict[str, str] = {}
    source: dict[str, Layer] = {}
    for layer in sorted(offered, key=lambda row: row.value, reverse=True):
        for name, value in offered[layer].items():
            env[name] = value
            source[name] = layer
    return RunEnv(env=env, offered=offered, source=source, no_box_defaults=no_box, mem_total_gb=mem_total_gb)
