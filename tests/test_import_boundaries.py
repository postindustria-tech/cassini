"""Mechanical enforcement of the §2 module split.

The split is only worth something if violating it fails loudly. Every module
boundary the P1 refactor established is asserted here, so a new call site that
reaches for the wrong tool breaks the gate instead of quietly re-creating the
disease the epic exists to end:

    subprocess      -> runtime.py, sync.py and repo.py alone execute processes

`import docker` (docker-py) used to be the first boundary here. Ruff refuses
it now in every file (TID251, pyproject.toml's banned-api), so it was deleted
from this file (cassini-ry7g.4). `subprocess` cannot move the same way: ruff
keeps one banned-api list for the whole tree, and exempting the six modules
allowed to import it would lift the `daemon._cli` ban there as well. `hcloud`,
`boto3` and `botocore` stay here for the same reason: a per-file TID251 ignore
for `fleet/hetzner.py` and `fleet/aws.py` would lift the `daemon._cli` and
docker-py bans in those two files.

AST, not grep. Two earlier structural guards in this suite matched their own
docstrings — prose explaining why a thing was absent read as the thing being
present — and a check that trips on its own explanation gets deleted rather
than fixed.

The ALLOWLIST is a ratchet. It may shrink; it may not grow. A stale entry (one
whose module no longer violates) FAILS, so the allowlist cannot quietly outlive
the debt it records.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from tests.package_scan import PKG, modules, plant, rel

# module-name -> the ONLY files allowed to import it
BOUNDARIES: dict[str, set[str]] = {
    # Process execution, split by WHAT is executed and WHERE:
    #   runtime.py     commands on the box (ssh / bash -c / docker)
    #   sync.py        rsync — file transport, explicitly left out of runtime's invariant
    #   repo.py        local git against the worktree in front of you; never the box
    #   supervisor.py  THE WORK itself, run locally inside its own container
    #   daemon.py      docker's argv, the only module that speaks it (cassini-ry7g)
    #
    # supervisor.py is not an exception to the rule, it is a fourth instance of
    # it. The others answer "how do I reach a machine"; the supervisor is
    # already ON the machine and is executing the suite it exists to run. It
    # must never grow transport of its own — that would be runtime.py's job
    # re-implemented, which is the disease this lint exists to catch.
    #
    # fleet/probe.py is a sixth, for the same reason as the first: it answers
    # "how do I read a machine", by running cassini's own single-host
    # `top --once` in a child process with REMOTE_TEST_HOST set. The child is
    # what keeps the fleet out of runtime.py's process-global host
    # (docs/architecture/fleet.md, cassini-9rx5).
    "subprocess": {"runtime.py", "sync.py", "repo.py", "supervisor.py", "daemon.py", "fleet/probe.py"},
    # The Hetzner Cloud SDK. One adapter owns the provider, so a second
    # provider or a fake replaces one file (cassini-9rx5). Declared before any
    # module imports it: the daemon-boundary epic (cassini-ry7g) is the cost of
    # writing such a rule after the spread instead of before.
    "hcloud": {"fleet/hetzner.py"},
    # The AWS SDK, both halves: boto3 is the session and client factory, and
    # botocore is where its configuration and exceptions live. Either one
    # imported elsewhere is a second door to EC2 (cassini-9rx5.15).
    "boto3": {"fleet/aws.py"},
    "botocore": {"fleet/aws.py"},
    # The lock and the temp-file dance of a local store belong to the module
    # that owns the store, not to the controller that asks for it: reconcile
    # reached around the NameLedger port to the server-number file's lock and
    # atomic write (the review's LR-06; fleet/ledger.py holds them since
    # cassini-2i57.16). fcntl and tempfile join the map as a per-file ban on
    # reconcile.py: the other importers are named so the ban cannot grow to
    # them unnoticed, and slots.py's copy is piped to the box (cassini-ry7g).
    # tempfile's set shrank to fsutil.py and the files whose temp files are
    # not the atomic-write dance when fsutil.write_atomically became the one
    # dance (cassini-2i57.18); fcntl's stays: each holder locks its own
    # store's file.
    "fcntl": {
        # The source-cache store owns its bounded writer transaction lock
        # (docs/architecture/fleet.md); srccache remains policy-only.
        "repo.py",
        "slots.py",
        "fleet/archive.py",
        "fleet/archive_reader.py",
        "fleet/journal.py",
        "fleet/ledger.py",
        # Local preparation owns its lock, just as each persistent store
        # owns its own (docs/architecture/fleet.md, cassini-36tr).
        "fleet/launching.py",
        "fleet/sshconfig.py",
        # Controller lease coordination owns its own files behind its port.
        "fleet/control_store.py",
        # Read-side listing store owns local refresh/mutation coordination.
        "fleet/listing_store.py",
    },
    "tempfile": {
        "fleet/archive_snapshot.py",
        "fsutil.py",
        "slices.py",
        "slots.py",
        "sync.py",
    },
}

# Known, deliberate exceptions. Each MUST carry why it exists and where it goes.
# Entries may be removed. Adding one is a decision, not a convenience.
ALLOWLIST: dict[tuple[str, str], str] = {
    # EMPTY, and that is the point. It held main.py's three local git calls
    # until cassini-03k.1.9 moved them to repo.py. Every process execution in
    # the package now lives in a module that owns process execution.
    #
    # Adding an entry is a decision: it must say why, and name the bead that
    # removes it again. The ratchet check above fails on a stale one.
}


def _imports(path: Path) -> set[str]:
    """Top-level module names imported by a file, via AST."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def _modules() -> list[Path]:
    """Every module in the package, subpackages included, from the one
    package scan (tests/package_scan.py, cassini-2i57.2).

    Recursive on purpose. A top-level glob never saw `cassini/fleet/`, so
    every rule about it passed without reading a line of it (cassini-9rx5).
    """
    return [p for p in modules() if p.name != "__init__.py"]


def _target(module: str, name: str | None = None) -> str | None:
    """The package-relative file a `cassini...` import resolves to, or None.

    `from cassini.fleet import cli` names `fleet/cli.py`; `from cassini import
    sync` names `sync.py`; `import cassini.fleet.domain` names
    `fleet/domain.py`. A name that is not a module (`from cassini.fleet.domain
    import Kind`) resolves to the module it came from.
    """
    parts = module.split(".")[1:]
    candidates = []
    if name is not None:
        candidates.append([*parts, name])
    candidates.append(parts)
    for cand in candidates:
        if not cand:
            continue
        as_file = PKG.joinpath(*cand[:-1], cand[-1] + ".py")
        if as_file.exists():
            return rel(as_file)
        as_pkg = PKG.joinpath(*cand, "__init__.py")
        if as_pkg.exists():
            return rel(as_pkg)
    return None


def _cassini_targets(mod: Path) -> set[str]:
    """Every package-relative file `mod` imports from inside cassini."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(mod.read_text())):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.level == 0
            and node.module.split(".")[0] == "cassini"
        ):
            for alias in node.names:
                target = _target(node.module, alias.name)
                if target:
                    found.add(target)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "cassini":
                    target = _target(alias.name)
                    if target:
                        found.add(target)
    return found


@pytest.mark.parametrize("restricted,allowed", sorted(BOUNDARIES.items()))
def test_restricted_module_is_imported_only_where_it_belongs(restricted, allowed):
    violations = [
        rel(mod)
        for mod in _modules()
        if restricted in _imports(mod) and rel(mod) not in allowed and (rel(mod), restricted) not in ALLOWLIST
    ]
    assert not violations, (
        f"`{restricted}` may only be imported by {sorted(allowed)}, but {violations} import it.\n"
        f"If that is genuinely correct, the boundary changed — say so in §2 and here, in that order."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry is worse than no entry: it documents debt already repaid,
    and the next reader trusts it."""
    stale = [f"{mod} / {name}" for (mod, name), _ in ALLOWLIST.items() if name not in _imports(PKG / mod)]
    assert not stale, f"ALLOWLIST entries no longer needed — delete them: {stale}"


def test_every_allowlist_entry_explains_itself_and_names_a_destination():
    for key, reason in ALLOWLIST.items():
        assert len(reason) > 60, f"{key} has no real justification"
        assert "cassini-" in reason, f"{key} records no bead saying where the debt goes"


def test_nothing_imports_the_cli_module():
    """main.py is the top of the graph. Anything importing it is a cycle, and a
    module that needs something from main.py has found a thing main.py should
    not own — that is how ui.py came to exist."""
    offenders = []
    for mod in _modules():
        if rel(mod) == "main.py":
            continue
        for node in ast.walk(ast.parse(mod.read_text())):
            if isinstance(node, ast.ImportFrom) and node.module and "main" in node.module.split("."):
                offenders.append(rel(mod))
            elif isinstance(node, ast.Import) and any("cassini.main" in a.name for a in node.names):
                offenders.append(rel(mod))
    assert not offenders, f"these import cassini.main: {sorted(set(offenders))}"


def test_ui_is_a_leaf():
    """ui.py exists solely to break a cycle. If it grows a package import it has
    stopped being the leaf it was created to be."""
    assert not {n for n in _imports(PKG / "ui.py") if n == "cassini"}, (
        "ui.py imports from cassini — it must stay a leaf"
    )


def test_the_import_graph_is_acyclic():
    edges: dict[str, set[str]] = {rel(mod): _cassini_targets(mod) - {rel(mod)} for mod in _modules()}

    seen: set[str] = set()
    stack: set[str] = set()

    def visit(n: str, path: list[str]) -> None:
        if n in stack:
            raise AssertionError(f"import cycle: {' -> '.join([*path, n])}")
        if n in seen:
            return
        stack.add(n)
        for d in sorted(edges.get(n, ())):
            visit(d, [*path, n])
        stack.discard(n)
        seen.add(n)

    for node_name in sorted(edges):
        visit(node_name, [])


def test_only_runtime_derives_the_remote_uid():
    """§4's whole complaint: one invariant, re-asserted at seven call sites,
    and one of them forgot. `saci test`'s raw `docker run` shipped without
    `--user` while run_all_tests.sh had it, and root-owned directories poisoned
    every later sync into that workspace (rsync exit 23, 105 paths).

    So: exactly one module may ask the machine who it is. Anything else builds
    a second answer that can drift from the first.
    """
    offenders = []
    for mod in _modules():
        if rel(mod) == "runtime.py":
            continue
        tree = ast.parse(mod.read_text())
        docstrings = {
            id(n.value)
            for n in ast.walk(tree)
            if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
        }
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                and ("id -u" in node.value or "id -g" in node.value)
            ):
                offenders.append(f"{rel(mod)}: {node.value[:60]}")
    assert not offenders, (
        "these derive a test uid/gid themselves instead of asking runtime host operations:\n  " + "\n  ".join(offenders)
    )


def test_the_user_flag_is_never_a_bare_literal():
    """A hardcoded `--user 1000:1000` is right on one machine and wrong on the
    other. The value must come from identity.py, which resolves it where docker
    actually runs — matching run_all_tests.sh's own `id -u`/`id -g`."""
    offenders = []
    for mod in _modules():
        tree = ast.parse(mod.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                v = node.value.strip()
                if v.startswith("--user") and ":" in v:
                    offenders.append(f"{rel(mod)}: {v}")
                elif v.count(":") == 1 and all(part.isdigit() for part in v.split(":")):
                    offenders.append(f"{rel(mod)}: hardcoded uid:gid {v!r}")
    assert not offenders, "hardcoded identity:\n  " + "\n  ".join(offenders)


# --- The fleet package's layers (docs/architecture/fleet.md, cassini-9rx5) --------

FLEET = "fleet/"
# The only fleet modules code outside the package may import: the package's
# application services, never its adapters (hetzner, aws, probe, archive,
# sshconfig, fake). placement.py is `cassini run`'s placement use case
# (cassini-2i57.11), which grows the fleet with a plain call to reconcile, so
# reconcile.py is no longer one: cassini/main.py handed its grow_for_run to
# the wait as a hook (cassini-9rx5.22) until the use case took the wait over.
# exits.py and render.py are the fleet's exit table and its words
# (cassini-2i57.13), which `cassini run`'s fleet path exits by and says, as
# `cassini fleet` does.
FLEET_FACADES = {
    "fleet/__init__.py",
    "fleet/cli.py",
    "fleet/exits.py",
    "fleet/placement.py",
    "fleet/render.py",
    "fleet/service.py",
}


def _beyond_the_standard_library(mod: Path) -> set[str]:
    return {name for name in _imports(mod) if name not in sys.stdlib_module_names and name != "__future__"}


# What each pure fleet module may import from cassini. policy.py states every
# rule over facts and reads no fleet type; domain.py holds the types and the
# vocabulary, builds policy's facts from them, and delegates the rules to it
# (cassini-2i57.4), so the import points from domain to policy and never back.
# phases.py holds the phase names and derives phase and capacity, and imports
# only the standard library, as policy.py does; domain.py may import it
# (docs/architecture/fleet-state.md, "Layers", cassini-2i57.23).
FLEET_PURE_MAY_IMPORT = {
    "billing.py": set(),
    "domain.py": {"fleet/__init__.py", "fleet/policy.py", "fleet/phases.py"},
    "policy.py": set(),
    "phases.py": set(),
}


@pytest.mark.parametrize("module", sorted(FLEET_PURE_MAY_IMPORT))
def test_fleet_policy_modules_import_only_the_standard_library(module):
    """The domain and the reconcile policy decide. One that can import an
    adapter, a provider SDK, or cassini's single-host runtime can do I/O, and
    then a snapshot stops being the whole truth of a decision. Beyond the
    standard library, domain.py imports policy.py and phases.py alone, and
    policy.py and phases.py nothing."""
    path = PKG / "fleet" / module
    third_party = _beyond_the_standard_library(path) - {"cassini"}
    assert not third_party, f"fleet/{module} imports {sorted(third_party)}"
    stray = _cassini_targets(path) - FLEET_PURE_MAY_IMPORT[module]
    assert not stray, f"fleet/{module} imports {sorted(stray)}"
    if not FLEET_PURE_MAY_IMPORT[module]:
        assert "cassini" not in _imports(path), f"fleet/{module} imports from cassini"


# What fleet/reconcile.py may reach. It acts on the world only through the
# ports (the provider it is handed, or the one the command's FleetContext
# picks for each pool), never an adapter module or a process of its own.
#
# fleet/context.py is the composition root (cassini-2i57.5): it picks each
# pool's provider, the probe, each archive_root's archive (the fake
# world's, or the rsync one), and the server-number ledger (fleet/ledger.py,
# cassini-2i57.16); reconcile takes them from the context and calls
# only the ports they are. inventory.py is the read side; cloudinit.py renders
# a create's cloud-init, reading its credentials through credentials.py,
# whose reader reconcile hands on. Never service.py: that import was the
# cycle behind the placement wait's `grow` hook. fleet/archive.py left when
# the entry name a still-listed server's copy goes to became the Archiver
# port's own (ports.Archiver.entry_name, cassini-2i57.16): retention reads
# the name through the port, so no adapter's layout rule is imported here
# (the review's LR-06).
RECONCILE_MAY_IMPORT = {
    # cassini-2i57.63: application service acts through journal/provider ports.
    "fleet/billing_service.py",
    "fleet/__init__.py",
    "fleet/cloudinit.py",
    "fleet/context.py",
    "fleet/credentials.py",
    "fleet/domain.py",
    "fleet/inventory.py",
    "fleet/policy.py",
    "fleet/ports.py",
    # cassini-9rx5.23: the builder sweep, which lists only, through the
    # provider reconcile hands it.
    "fleet/sweep.py",
    # cassini-2i57.9: the delete gate, the one module that deletes a server.
    "fleet/gate.py",
    # cassini-2i57.23: one look's comparison of recorded and observed
    # phases, which writes nothing (test_fleet_transitions_only_compares).
    "fleet/transitions.py",
    # cassini-2i57.13: what came of each mutation, the vocabulary every
    # transport renders.
    "fleet/outcome.py",
}


def test_fleet_transitions_only_compares():
    """fleet/transitions.py compares one snapshot with the journal's lines
    and reads by id through the reader it is handed: the read side, the
    vocabulary, the policy and the phases, and the ports. No adapter, no
    journal file, and no I/O of its own: reconcile.py journals and records."""
    module = PKG / "fleet" / "transitions.py"
    assert not _beyond_the_standard_library(module) - {"cassini"}, "fleet/transitions.py imports a third party"
    assert not {"subprocess", "socket", "urllib", "http"} & _imports(module), "fleet/transitions.py does I/O"
    allowed = {
        # Pure immutable Decimal evidence, docs/architecture/fleet-costs.md.
        "fleet/billing.py",
        "fleet/__init__.py",
        "fleet/domain.py",
        "fleet/inventory.py",
        "fleet/phases.py",
        "fleet/policy.py",
        "fleet/ports.py",
    }
    stray = _cassini_targets(module) - allowed
    assert not stray, f"fleet/transitions.py imports {sorted(stray)}"


def test_fleet_reconcile_reaches_the_outside_only_through_ports():
    reconcile = PKG / "fleet" / "reconcile.py"
    assert not _beyond_the_standard_library(reconcile) - {"cassini"}, "fleet/reconcile.py imports a third party"
    assert not {"subprocess", "socket", "urllib", "http"} & _imports(reconcile), "fleet/reconcile.py does its own I/O"
    stray = _cassini_targets(reconcile) - RECONCILE_MAY_IMPORT
    assert not stray, f"fleet/reconcile.py imports {sorted(stray)}; act through the ports and the gate instead"


# What fleet/gate.py may reach (cassini-2i57.9): the one module that deletes
# a server. It reads the server again through the read side (inventory.py's
# observe and the domain's assess), decides by the policy, and calls the
# provider it is handed. slots.py for one constant: the reservation's TTL,
# the longest a placed run may take to go live, which a kill's placement
# window is. The gate's type (ports.Condemned) replaced the list of modules
# allowed to mutate the provider; tests/test_guards_fleet_one_delete_gate.py
# holds the rule that only the gate deletes.
GATE_MAY_IMPORT = {
    "fleet/__init__.py",
    "fleet/domain.py",
    "fleet/inventory.py",
    "fleet/outcome.py",
    # cassini-2i57.23: the vocabulary of a result line it journals through
    # its Marks; the page's Layers table lets the application loop import
    # the phases.
    "fleet/phases.py",
    "fleet/policy.py",
    "fleet/ports.py",
    "slots.py",
}


def test_fleet_gate_reaches_the_outside_only_through_ports():
    module = PKG / "fleet" / "gate.py"
    assert not _beyond_the_standard_library(module) - {"cassini"}, "fleet/gate.py imports a third party"
    assert not {"subprocess", "socket", "urllib", "http"} & _imports(module), "fleet/gate.py does its own I/O"
    stray = _cassini_targets(module) - GATE_MAY_IMPORT
    assert not stray, f"fleet/gate.py imports {sorted(stray)}"


def test_fleet_reaper_has_no_workload_or_transport_adapter_dependency():
    module = PKG / "fleet" / "reaping.py"
    assert not _beyond_the_standard_library(module) - {"cassini"}
    assert not {"subprocess", "socket", "urllib", "http", "fcntl"} & _imports(module)
    allowed = {
        "fleet/__init__.py",
        "fleet/context.py",
        "fleet/gate.py",
        "fleet/outcome.py",
        "fleet/phases.py",
        "fleet/policy.py",
        "fleet/transitions.py",
        "fleet/config.py",
        "fleet/domain.py",
    }
    assert not _cassini_targets(module) - allowed


def test_fleet_sweep_reaches_the_outside_only_through_ports():
    """Like reconcile.py: it lists only through the reader it is handed,
    never through an adapter module or a process of its own, and deletes
    nothing: reconcile deletes what it returns through the gate
    (cassini-2i57.9). Its rule is the bake's, from the domain and the policy
    (domain.stale_builder, cassini-2i57.4), not from bake.py."""
    module = PKG / "fleet" / "sweep.py"
    assert not _beyond_the_standard_library(module) - {"cassini"}, "fleet/sweep.py imports a third party"
    assert not {"subprocess", "socket", "urllib", "http"} & _imports(module), "fleet/sweep.py does its own I/O"
    allowed = {"fleet/__init__.py", "fleet/domain.py", "fleet/outcome.py", "fleet/policy.py", "fleet/ports.py"}
    stray = _cassini_targets(module) - allowed
    assert not stray, f"fleet/sweep.py imports {sorted(stray)}"


# What fleet/placement.py may reach (cassini-2i57.11, docs/architecture/
# fleet-state.md, "Layers"): `cassini run`'s placement use case is in the
# application loop, so it reads the fleet through service.py and inventory.py,
# grows it through reconcile.py, takes its context from context.py, and acts
# on a machine's box only through the BoxSlots port it is handed
# (ports.BoxSlots; cassini/main.py hands it cassini/boxslots.py). slots.py
# for its types and the reservation's TTL, as fleet/gate.py takes it. Never an
# adapter, and never cassini's single-host runtime.
PLACEMENT_MAY_IMPORT = {
    "fleet/__init__.py",
    "fleet/context.py",
    "fleet/domain.py",
    "fleet/inventory.py",
    "fleet/outcome.py",
    "fleet/policy.py",
    "fleet/ports.py",
    "fleet/reconcile.py",
    "fleet/service.py",
    "slots.py",
}


def test_fleet_placement_reaches_a_box_only_through_its_port():
    module = PKG / "fleet" / "placement.py"
    assert not _beyond_the_standard_library(module) - {"cassini"}, "fleet/placement.py imports a third party"
    assert not {"subprocess", "socket", "urllib", "http"} & _imports(module), "fleet/placement.py does its own I/O"
    stray = _cassini_targets(module) - PLACEMENT_MAY_IMPORT
    assert not stray, f"fleet/placement.py imports {sorted(stray)}; reach the box through the BoxSlots port instead"


# Inside the fleet, only the rendering layer imports typer (docs/architecture/
# fleet-state.md, "Layers"): a use case that raises typer.Exit unwinds its own
# clean-up from under it, which is how a run's reservation once leaked
# (cassini-2i57.11). bake.py's command moved into cli.py with
# cassini-2i57.13 (the remediation plan's WS11): the rule has no exception.
FLEET_TYPER = {"fleet/cli.py"}


# What fleet/cli.py may import from the fleet (docs/architecture/
# fleet-state.md, "Layers"): the use cases it calls, the composition root it
# builds a command's context with, and the rendering layer, never the
# policy, the vocabulary or a port (cassini-2i57.13): what it prints is
# render.py's, what it serializes wire.py's, and its exit exits.py's.
CLI_MAY_IMPORT = {
    "fleet/dashboard.py",  # Textual rendering over native fleet/cost records
    "fleet/costs.py",
    "fleet/__init__.py",
    "fleet/bake.py",
    "fleet/context.py",
    "fleet/exits.py",
    "fleet/reconcile.py",
    "fleet/reaping.py",
    "fleet/render.py",
    "fleet/service.py",
    "fleet/wire.py",
}


def test_fleet_cli_parses_calls_and_renders_and_decides_nothing():
    stray = _cassini_targets(PKG / "fleet" / "cli.py") - CLI_MAY_IMPORT
    assert not stray, f"fleet/cli.py imports {sorted(stray)}: let render.py or wire.py read the record"


def _fleet_typer_importers(root: Path = PKG) -> set[str]:
    """The fleet modules under `root` that import typer, by any spelling."""
    found = set()
    for mod in modules(root):
        name = rel(mod, root)
        if name.startswith(FLEET) and "typer" in _imports(mod):
            found.add(name)
    return found


def test_typer_is_imported_in_the_fleet_only_by_its_cli():
    importers = _fleet_typer_importers()
    stray = importers - FLEET_TYPER
    assert not stray, f"{sorted(stray)} import typer: return an outcome and let fleet/cli.py or main.py render it"


def test_the_typer_rule_catches_every_spelling_inside_the_fleet_and_nothing_outside(tmp_path):
    """Positive: `import typer`, `from typer import Exit` and `import
    typer.testing` in a fleet module. Negative: the same outside the fleet
    (main.py renders), and a fleet module that names typer only in prose."""
    root = plant(
        tmp_path,
        {
            "fleet/placement.py": "import typer\n",
            "fleet/gate.py": "from typer import Exit\n",
            "fleet/sweep.py": "import typer.testing\n",
            "fleet/service.py": '"""Raises no typer.Exit: main.py maps the outcome."""\n',
            "main.py": "import typer\n",
        },
    )
    assert _fleet_typer_importers(root) == {"fleet/placement.py", "fleet/gate.py", "fleet/sweep.py"}


def test_code_outside_the_fleet_uses_only_its_cli_and_service():
    """Adapters are the fleet's business. A lifecycle.py that imports
    fleet/hetzner.py has re-created ambient provider access, one import at a
    time, which is how Docker access spread before cassini-ry7g."""
    offenders = sorted(
        f"{rel(mod)} -> {target}"
        for mod in _modules()
        if not rel(mod).startswith(FLEET)
        for target in _cassini_targets(mod)
        if target.startswith(FLEET) and target not in FLEET_FACADES
    )
    assert not offenders, "import cassini.fleet.service or cassini.fleet.cli instead:\n  " + "\n  ".join(offenders)


def test_the_module_scan_reaches_subpackages():
    """Every rule in this file is only as wide as `_modules()`. Pin that it
    sees the fleet, so a later narrowing fails here instead of passing every
    fleet rule vacuously."""
    assert "fleet/domain.py" in {rel(mod) for mod in _modules()}
