"""
sa — private salesagent CI-offload CLI.

Runs test slices on the CI box (worker-vm guest, 16 vCPU, tmpfs Postgres) instead of
burning the laptop — the heavy in-the-loop verification commands agents use
(integration/bdd slices that spin a Postgres). SAME command surface no matter
where this runs: from the Mac, from the physical host (example), or from inside
the workload VM itself. Only the LAST of those makes the daemon, tree and
results local — `on_workload_host()` auto-detects it by hostname and the
transport collapses to local exec/the local docker socket. From the Mac AND
from example alike, everything goes over ssh to the VM: since the KVM rebuild
the physical host is just another client (docs/architecture/topology.md).
An agent's instructions should never have to branch on which machine they're
running on.

Subcommands:
  cassini test   <suite|path> [pytest args]   selective offload (unit|integration|bdd)
  cassini sync   [--base ... --no-clean]      mirror the worktree to the box (full sweep by default)
  cassini run    [run_all_tests.sh args]      full offload, profile-driven (prof.run_command);
                                               detaches by default (id only, no wait)
  cassini run    --nodetach ...               block and stream instead of detaching (--detach
                                               is accepted for backward compatibility, no-op)
  cassini status [id]                         reconciles: pulls + summarizes a finished run too
  cassini fetch  [id]                         same reconcile, as an explicit idempotent primitive
  cassini kill   [id]                         kill an in-flight full run and its containers
  cassini fleet  status                       the machines full runs are placed on
  cassini top                                 live box monitor        (-> cassini stats)

Completion is decided ONLY by the daemon and the run's manifest — never by whether
the local streamer/viewer survived (it routinely doesn't under an agent
harness: a closed pipe, TaskStop, a timeout). `status`/`fetch` are safe to
call any number of times and will pull + summarize a finished run whenever
you next check, regardless of what killed the process that launched it.
`cassini run` detaches by default (id only, no wait); `--detach` is accepted for
backward compatibility but is a no-op. `--nodetach` is what blocks and streams
instead, and its own exit code is honest: the box's real code if it actually
finished, else 75 (EX_TEMPFAIL) — never a fabricated 0 just because the local
side gave up first.

`sync` is the single owner of the box mirror for BOTH roots — /srv/sa-tests
(slices, here) and /srv/sa-runs (full runs, via `cassini run`). Both
live outside any user's home. They were group-shared for two CI identities;
the box has one (sacirunner), and under a rootless daemon a container's files
are owned by whoever invoked docker, so there is nothing left to share. `sync` is the only thing that removes
files: rsync's --delete is inert under --files-from, so before this the
mirrors only ever grew and box runs graded `git rm`'d code (salesagent-rc17).

Box-side model (mirrors the full-run wrapper's isolation):
  worktree path -> sha1[:8] -> id `sa-<hash>` (SAME hash as the full-run wrapper,
  so the already-built `sa-<hash>-tests` image is reused). Tree rsync'd to
  /srv/sa-tests/<id> when offloading from the Mac (own namespace, never
  clobbers an in-flight full run) — skipped entirely when already on the box,
  where the real worktree is bind-mounted directly, no mirror needed. unit
  runs the image alone; integration/bdd get a per-worktree bare Postgres
  sidecar (tmpfs, network-aliased `postgres`). The test image bind-mounts the
  fresh tree at /app over its baked /opt/venv, so code is current and deps are
  cached; .tox venvs + uv cache persist in the box dir -> fast repeat runs.
"""

from __future__ import annotations

import contextlib
import enum
import hashlib
import importlib.metadata
import json
import os
import posixpath
import shlex
import sys
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, NoReturn

import typer
from typer.core import TyperCommand

from cassini import (
    boxslots,
    daemon,
    fingerprint,
    forwarded,
    identity,
    labels,
    launchstamp,
    lifecycle,
    manifest,
    model,
    profile,
    reclaim,
    repo,
    results,
    runenv,
    runtime,
    slots,
    state,
    supervisor,
)
from cassini import follow as follow_mod
from cassini import kill as kill_mod
from cassini import launch as launch_mod
from cassini import reap as reap_mod
from cassini import sync as sync_mod
from cassini.fleet import cli as fleet_cli
from cassini.fleet import exits as fleet_exits
from cassini.fleet import placement as fleet_placement
from cassini.fleet import render as fleet_render
from cassini.fleet import service as fleet_service
from cassini.runtime import host, on_workload_host, set_box_cap, set_socket_resolver
from cassini.ui import DIM, END, INFO, PASS, WARN, note

# Registers WHO answers "which docker socket" for every cassini docker call in
# this process (daemon.Observer/Mutator, transitively) — identity.py owns that
# question and cannot be imported by runtime.py itself (see
# runtime.set_socket_resolver's own docstring for why). main.py is the one
# place allowed to import both: it is the top of cassini's import graph,
# nothing imports it back. A reference costs nothing at import time; the
# resolver is not CALLED until a docker command is actually needed.
#
# Failed discovery also supplies diagnostic context without probing again:
# a handshake refusal must explain when its socket address was provisional.
set_socket_resolver(identity.docker_socket, failure=identity.docker_socket_probe_failure)

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    # cassini-ud13: a traceback names no local's value. A launch holds the
    # variables it forwards, a secret among them, in its frames' locals, and
    # Typer's pretty traceback prints every local of every frame by default.
    pretty_exceptions_show_locals=False,
    help="Test offload — `cassini run` places a full run on a fleet machine, `cassini test` runs "
    "a slice on one box, never the laptop. Same commands from the Mac or a box (`cassini prime`). "
    "Repo facts come from a profile (cassini/profiles/*.toml or .cassini.toml).",
)


def _print_version(show: bool) -> None:
    """--version callback: print the installed cassini version and exit.

    Reads the package's own installed metadata (pyproject.toml's [project]
    version, via importlib.metadata) rather than a hardcoded string here,
    so this can never drift from what was actually released/installed.
    """
    if not show:
        return
    typer.echo(f"cassini {importlib.metadata.version('cassini')}")
    raise typer.Exit()


@app.callback()
def _main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_print_version,
        is_eager=True,
        help="Show the cassini version and exit.",
    ),
) -> None:
    """Test offload — full runs on a fleet machine, slices on one box, never the laptop."""


# cassini-9rx5: the fleet's commands live in their own package and register
# here as one subcommand group, so main.py gains one line rather than a policy.
app.add_typer(fleet_cli.app, name="fleet")


# The slice mirror root. Aliased from model.SLICE_ROOT rather than re-spelled:
# one runner identity owns it, and rootless makes container files land as that
# user. (cassini-fudf: this was one of ten names for two paths.)
BASE = model.SLICE_ROOT
# ENCRYPTION_KEY lived here with zero readers — a fossil of the slice env dict
# deleted by 2d04f87. It is declared once now, in profiles/salesagent.toml, which
# is the repo's own facts and the only place that should hold them. Two copies of
# a value the slice needs is the disease the profile exists to end
# (cassini-qay.11).

# DEFAULT_XDIST_N = "16" lived here with zero readers, under a "safety ceilings"
# comment describing a cap on an `-n auto` that no slice has emitted since slices
# went to direct pytest. It capped nothing, and the ceiling it claimed to be one
# of — --pids-limit — is declared and applied in lifecycle.py, next to the argv it
# goes into. Deleted rather than wired, on measurement: see slice_command's
# docstring for the numbers and cassini-qay.22 for the reasoning.


def is_profiled_repo() -> bool:
    """True in a repo cassini knows how to run — used to self-gate `cassini prime`.

    Was `is_salesagent_repo`, which fingerprinted three files named in a literal
    here. Those same three files are now salesagent's PROFILE markers, so this
    asks the same question of data instead of code and answers it for any repo
    that declares itself (cassini-5r7).

    Cheap, offline, no ssh — the primer must stay silent in every other project,
    including this one.
    """
    return profile.load(repo.repo_root()) is not None


def worktree_id(root: str) -> str:
    """The run id for a worktree: a per-repo prefix plus a hash of its path.

    The PREFIX comes from the profile so two repos on one box cannot collide —
    agent-stark's runs are `as-`, salesagent's stay `sa-`. The hash does not,
    and must not: bin/salesagent-remote-run computes the same id in bash
    (`printf '%s' "$root" | shasum | cut -c1-8`) and tests/test_main_pure.py pins
    their agreement. Two implementations of one id is precisely the disease this
    epic is named after; the prefix is data both can read, the algorithm is not.
    """
    p = profile.load(root)
    prefix = p.id_prefix if p else "sa-"
    return prefix + hashlib.sha1(root.encode()).hexdigest()[:8]  # noqa: S324 — non-crypto id


def slice_argv(prof, *, suite: str, pytest_args: list[str], workdir: str) -> list[str]:
    """What a slice RUNS, from the repo's own SLICE template when it has one.

    Three-way precedence, in order:

    1. `prof.slice_command` — a NARROWED template for this repo's slices
       specifically, when it wants that to differ from its full-run command
       (cassini-c9w.3). Only useful once a repo also sets `prof.command` for
       `cassini run` (cassini-59s.1) and the two need to diverge.
    2. `prof.command` — agent-stark's real, existing template. Its image bakes
       a venv for a LOGIN shell and expects to be cd'd into the workdir, so
       `pytest <args>` is not a command it can run; its `command` field
       already serves BOTH its slices and (once cassini-59s.1 wires up
       `cassini run`) its full runs, and nothing here may change that today —
       a repo happy sharing one template for both keeps doing so unless it
       explicitly opts into a separate one via `slice_command`.
    3. cassini's own direct-pytest default (`lifecycle.slice_command()`) —
       salesagent declares neither and gets this, which is what makes its
       slices fast.

    {workdir} is the RUN directory on the box, which is where the tree is
    mirrored — not the Mac's path. The two coincide only when the box is this
    machine. {suite} is the bare suite name — a slice, unlike a full run, is
    always scoped to exactly one, so a template can `cd tests/{suite}` or
    similar without cassini having to know that shape; a template with no
    `{suite}` placeholder (agent-stark's, today) is unaffected by its presence.

    The suite's own arguments are substituted VERBATIM rather than re-quoted:
    `-m 'not slow and not e2e'` is one pytest argument, and splitting it into
    words and rejoining them silently turned it into five.

    A suite's declared string mixes two kinds of tokens that need different
    merge semantics (cassini-hrvs): FLAGS (leading `-`, e.g. `-m "not
    skip_ci"`) are properties of the suite and always merge in; bare
    COLLECTION PATHS (`tests/unit`, `tests/harness`) are only the suite's
    DEFAULT scope, used when the caller supplies none of their own. pytest
    UNIONS every positional path it is given rather than scoping within one,
    so once the caller supplies their own scope — a path, or a `-k`/
    `--pyargs` selector — prepending the suite's own default paths ahead of
    it would always widen the collection back out to the whole suite,
    defeating the caller's narrowing entirely (the reported bug: `cassini
    test unit <file>` ran 6000+ tests instead of the ~14 in that file).
    """
    template = prof.slice_command or prof.command
    if not template:
        # The suite's own declared args reach the direct-pytest path too, not
        # just the templated one below — without this, a profile's [suites]
        # table was dead data for any repo (salesagent included) that never
        # sets a template, silently running a narrower/differently-ordered
        # selection than the real (tox) run uses for that suite.
        declared = shlex.split(prof.suites.get(suite, ""))
        declared_paths = [a for a in declared if _looks_like_a_path(a)]
        declared_flags = [a for a in declared if a not in declared_paths]
        # A caller-supplied path, or a -k/--pyargs selector, IS the scope for
        # this invocation — the suite's own default paths must yield to it,
        # not union with it.
        caller_has_own_scope = (
            any(_looks_like_a_path(a) for a in pytest_args) or "-k" in pytest_args or "--pyargs" in pytest_args
        )
        merged_paths = [] if caller_has_own_scope else declared_paths
        return lifecycle.slice_command(suite=suite, pytest_args=[*merged_paths, *declared_flags, *pytest_args])
    extra = " ".join(x for x in [prof.suites.get(suite, ""), *pytest_args] if x)
    return [part.replace("{suite}", suite).replace("{args}", extra).replace("{workdir}", workdir) for part in template]


def run_argv(prof, *, args: list[str], workdir: str) -> list[str]:
    """What a full run EXECUTES, from the repo's own `run_command` template.

    Deliberately NOT slice_argv's `{args}` token: that one joins everything
    into ONE string, correct only because agent-stark's own template routes
    through `bash -lc "... {args}"`. A full run's command is exec'd with no
    shell at all (supervisor.py's `subprocess.run(command, cwd=workdir)`), so
    `./run_all_tests.sh`'s own "ci"/"unit"/"-k"/"foo" must stay separate argv
    entries — collapsing them into one token hands the script a single
    argument it cannot parse into words at all.

    `prof.run_command`'s own tokens get `{workdir}` substituted (a no-op for a
    relative command like salesagent's; the hook a repo whose command needs an
    absolute path would use, same reasoning as slice_argv's own substitution);
    the caller's args are then appended verbatim, never re-quoted or joined.
    """
    return [part.replace("{workdir}", workdir) for part in prof.run_command] + list(args)


def _targeted_run(args: list[str]) -> bool:
    """Whether this run takes the runner's TARGETED form, `ci <target> [args...]`
    (cassini-u1yn), ported verbatim from run_all_tests.sh's own
    `case "${1:-ci}" in ci) if [ -n "${2:-}" ]; then DELEGATE=1 ...` line.

    Decided by POSITION, never by what the target looks like: ANY non-empty
    second token after `ci` is the targeted form, a declared suite name
    included, because the runner's `ci)` branch tests only that a second
    argument is present. Sniffing the target for `/` or `.py` is what
    `_run_suites`' docstring rules out, and the runner would not agree with it
    anyway. Only consulted when the profile declares a `targeted_run_note`.
    """
    mode = (args[0] if args else "") or "ci"
    return mode == "ci" and len(args) >= 2 and args[1] != ""


def _machine_type_entry(
    prof: profile.Profile, placement: fleet_service.Placement | None
) -> tuple[str, profile.MachineType] | None:
    """The profile's measured entry for the type of machine placement chose
    (cassini-9rx5.32), with that type; None when the type has no entry or
    placement did not place the run: only placement knows the type."""
    kind = placement.machine_type if placement is not None else None
    entry = prof.machine_types.get(kind) if kind else None
    return None if kind is None or entry is None else (kind, entry)


def _note_run_env(
    chosen: runenv.RunEnv,
    *,
    prof: profile.Profile,
    placement: fleet_service.Placement | None,
    typed: tuple[str, profile.MachineType] | None,
    fw: forwarded.Forwarded,
) -> None:
    """The banner's `env :` lines for what `runenv.choose()` gave a full run:
    one per row of the precedence that offered the run something, in the
    table's order (docs/architecture/fleet.md, "Run variables"), each naming which
    of its values a higher row overrides, and why row 4 gave nothing when the
    machine has no table of its own (cassini-2i57.10).

    Row 1 is `fw`, what the launch forwards: the caller's shell, then the
    profile's secrets file (cassini-ud13), each on a line of its own."""
    machine = placement.chosen.machine if placement is not None and placement.chosen is not None else None
    owner = "the machine" if machine is None else f"pool {machine.pool}" if machine.pool else f"machine {machine.name}"
    entry = f"the {prof.name} profile's {typed[0]} entry" if typed is not None else "the profile"
    by = {
        runenv.Layer.EXPORTED: "the caller's export",
        runenv.Layer.MACHINE: "the fleet configuration's env",
        runenv.Layer.TYPE: entry,
    }

    def sized(values: Mapping[str, str]) -> str:
        return " ".join(f"{k}={v}" for k, v in sorted(values.items()))

    def tail(layer: runenv.Layer) -> str:
        said = []
        for winner, names in chosen.overridden(layer).items():
            # Row 1's value came from the shell or from the secrets file:
            # each name is said to be overridden by the one it came from.
            filed = [k for k in names if winner is runenv.Layer.EXPORTED and k in fw.from_file]
            if shell := [k for k in names if k not in filed]:
                said.append(f"; {', '.join(shell)} overridden by {by[winner]}")
            if filed:
                said.append(f"; {', '.join(filed)} overridden by {fw.path}")
        return "".join(said)

    offered = chosen.offered
    if offered.get(runenv.Layer.EXPORTED):
        _note_forwarded(fw, prof)
    if values := offered.get(runenv.Layer.MACHINE):
        said = f"{sized(values)}, from {owner}'s env in the fleet configuration{tail(runenv.Layer.MACHINE)}"
        note(f"    env      : {said}", DIM)
    if typed is not None and (values := offered.get(runenv.Layer.TYPE)) is not None:
        measured = typed[1].measured
        if values:
            note(f"    env      : {sized(values)}, from {entry} (measured: {measured}){tail(runenv.Layer.TYPE)}", DIM)
        else:
            note(f"    env      : {entry} keeps the defaults (measured: {measured})", DIM)
    # Row 4 is decided on one machine's memory: the machine placement chose,
    # by its fleet name, or this process's host and who chose it.
    read = machine.name if machine is not None else host_phrase()
    floor = runenv.BOX_DEFAULTS_FLOOR_GB
    if values := offered.get(runenv.Layer.BOX):
        note(
            f"    env      : {sized(values)}, cassini's box defaults ({read} has {chosen.mem_total_gb:g} GB, "
            f"at or above the {floor} GB they are sized for){tail(runenv.Layer.BOX)}",
            DIM,
        )
    elif chosen.no_box_defaults is not runenv.NoBoxDefaults.TABLE:
        why = (
            f"{read} has {chosen.mem_total_gb:g} GB, under the {floor} GB they are sized for"
            if chosen.mem_total_gb is not None
            else f"{read} gave no memory reading"
        )
        note(f"    env      : no box defaults ({why}); the runner's own memory tier sizes this run", DIM)


def _forwarded(names: Sequence[str], prof: profile.Profile | None, *, root: str, nothing: str) -> forwarded.Forwarded:
    """What a launch forwarding `names` gets: the caller's shell first, then
    the profile's secrets file (cassini-ud13). The ONE reader of both for
    every launch path (`cassini run`, `cassini test`, `cassini start-run`).

    The file is read only when the profile forwards names of its own
    (`forward_env`): a repo that declares none launches exactly as before,
    whatever file sits there. A name cassini sets in the supervisor itself
    (lifecycle.SUPERVISOR_OWN_ENV) is not forwarded, and said so.

    A file it cannot trust, or one inside `root` (the sync would copy it to
    the box), refuses the launch: one line naming the file and why, then
    `nothing` (what was not done), exit 2. A name the file sets and the
    launch does not forward is named in one line, never its value; one set
    to no value is only counted."""
    own, rest = _own_and_forwarded(names)
    if own:
        note(f"not forwarding {', '.join(own)}: cassini sets {'it' if len(own) == 1 else 'them'} itself", WARN)
    try:
        fw = forwarded.read(rest, profile_name=_file_profile(prof), repo_root=root)
    except forwarded.Refused as exc:
        note(f"refusing the secrets file {exc.path}: {exc.why}", WARN)
        note(nothing, DIM)
        raise typer.Exit(2) from None
    said = [", ".join(fw.ignored)] if fw.ignored else []
    if lines := fw.ignored_lines:
        said.append(f"{lines} line{'' if lines == 1 else 's'} setting no value")
    if said:
        note(f"ignored {' and '.join(said)} in {fw.path}: not among the names this launch forwards", DIM)
    return fw


def _run_forwards(prof: profile.Profile | None) -> tuple[str, ...]:
    """The names a full run forwards (`cassini run`, `cassini start-run`):
    cassini's tuning names, FORWARD_ENV, and the profile's own forward_env
    (cassini-evp3)."""
    return (*FORWARD_ENV, *(prof.forward_env if prof is not None else ()))


def _slice_forwards(prof: profile.Profile) -> tuple[str, ...]:
    """The names a slice forwards (`cassini test`): the profile's own
    forward_env only. FORWARD_ENV's names size a full run, and a slice
    never carried them (cassini-ud13)."""
    return prof.forward_env


def _own_and_forwarded(names: Sequence[str]) -> tuple[list[str], list[str]]:
    """`names` split into those cassini sets in the supervisor itself
    (lifecycle.SUPERVISOR_OWN_ENV), which are not forwarded, and the rest."""
    own = [k for k in names if k in lifecycle.SUPERVISOR_OWN_ENV]
    return own, [k for k in names if k not in own]


def _file_profile(prof: profile.Profile | None) -> str | None:
    """The profile whose secrets file a launch reads, or None for no file:
    only a profile that forwards names of its own (forward_env) reads one."""
    return prof.name if prof is not None and prof.forward_env else None


def _note_forwarded(fw: forwarded.Forwarded, prof: profile.Profile | None) -> None:
    """The banner's `env :` lines for what a launch forwards: what the
    caller exported (`_exported`), then the names the profile's secrets file
    gave, never their values (cassini-ud13). Nothing when it forwards nothing."""
    if shell := fw.from_shell:
        note(f"    env      : {_exported(shell, prof)}", DIM)
    if fw.from_file:
        whose = f"the {prof.name} profile's" if prof is not None and prof.name else "the profile's"
        its = "its value" if len(fw.from_file) == 1 else "their values"
        note(f"    env      : {' '.join(fw.from_file)}, from {fw.path}, {whose} secrets file; shown without {its}", DIM)


def _exported(values: Mapping[str, str], prof: profile.Profile | None) -> str:
    """Row 1 of the banner's `env :` lines: what the caller exported of the
    names the run forwards (cassini-2i57.35).

    The value is shown only for cassini's own tuning names (FORWARD_ENV),
    sizes and switches a reader compares against the other rows. A name the
    profile's forward_env adds is the repo's own, and may hold a secret, so
    it is named and its value is not printed. The run is still started with
    it (runenv.choose's `env`)."""
    shown = [f"{k}={values[k]}" for k in sorted(values) if k in FORWARD_ENV]
    named = [k for k in sorted(values) if k not in FORWARD_ENV]
    said = f"{' '.join((*shown, *named))}, exported by the caller"
    if not named:
        return said
    whose = f"the {prof.name} profile" if prof is not None and prof.name else "the profile"
    if len(named) == 1:
        its, it, held = "its value", "it", "it may hold a secret"
    else:
        its, it, held = "their values", "them", "they may hold secrets"
    return f"{said}; {', '.join(named)} shown without {its}: {whose} forwards {it}, and {held}"


def _unplaced_mem_total_gb() -> float | None:
    """MemTotal in GB of the host a run placement did not place goes to
    (REMOTE_TEST_HOST pinned, or no fleet), read through `top.host_stats()`,
    the reading start_run()'s admission takes there; None when it gave none."""
    from cassini import top as top_mod

    total = top_mod.host_stats().mem_total_gb
    return total if total > 0 else None


def _run_suites(args: list[str], known: Mapping[str, str]) -> tuple[str, ...]:
    """The manifest's `--suite`: the one suite this invocation names, or nothing.

    `ci <suite>`/`quick <suite>` put the suite in the SECOND token; a bare mode
    or an explicit suite list puts it in the first. Empty means "no single
    suite to name" (a full `ci` run, or nothing at all), matching
    manifest.suites' own truthiness contract.

    A token counts as a suite only if the REPO DECLARES it one. `ci` shares its
    second position between two grammars — `ci <suite>` and
    `ci <pytest-target> [args...]` — and the target form used to be recorded
    verbatim as a suite name (cassini-cay1). That made `m.suites` a non-empty
    claim naming something no report can ever be called, so
    `results.summarize()`'s `suite not in ran` fired on every targeted run and
    printed STALE over genuinely fresh numbers. An unrecognised token is
    silence, not a guess: `ran is None` then, and no banner prints.

    Deciding by VOCABULARY rather than by the token's SHAPE is what keeps this
    generic. The discarded alternative reused `_looks_like_a_path`, which tests
    for `/`, `::`, `.py` and `.feature` — that teaches a repo-agnostic offload
    tool what Python and Gherkin look like, which is the hardcoding
    `profile.py` exists to undo. A repo whose targets are `.rb` files or Go
    packages gets the same answer here for free.

    `known` is passed IN rather than read from the repo, for the reason
    `resolve()` gives at length: reading it here would make the answer depend
    on the current working directory.
    """
    if not args:
        return ()
    mode = args[0]
    if mode in ("ci", "quick"):
        if len(args) < 2:
            return ()
        token = args[1]
    else:
        token = mode
    return (token,) if token in known else ()


def box_facts(prof, suite: str):
    """The half of a profile the SUPERVISOR needs, or None when there is none.

    Assembled here, at the one place that knows both the profile and the suite,
    so the answer to "does this suite need a database" is decided once by the
    repo that declared it rather than re-derived on the box.
    """
    if prof is None:
        return None
    return lifecycle.BoxFacts(
        compose_file=prof.compose_file,
        service=prof.service,
        db=lifecycle.DbFacts(
            image=prof.db.image,
            user=prof.db.user,
            password=prof.db.password,
            db=prof.db.db,
            tmpfs_size=prof.db.tmpfs_size,
        ),
        needs_db=prof.needs_database(suite),
        # The suite's own additions merged on top of the always-on ones, HERE
        # because this is the only place that holds both. The wire stays flat
        # (--repo-env K=V), so nothing box-side has to learn about suites.
        #
        # DATABASE_URL is deliberately absent from both: it is derived in
        # run_slice_supervised from the DbFacts that actually started the
        # sidecar, so a DSN cannot name a database nobody started.
        env={**prof.env, **prof.suite_env.get(suite, {})},
    )


def box_facts_for_run(prof, suites: tuple[str, ...]):
    """box_facts()'s sibling for a FULL RUN, which — unlike a slice — may
    cover zero, one or several suites at once (cassini-ufe3).

    A full run has no single suite to hand box_facts(), so this is a
    separate function rather than a generalization of it in place:
    box_facts()'s single-suite contract is pinned by cassini test's own
    tests and stays exactly as it is.

    - needs_db is True only when at least one suite this run actually NAMES
      is declared in the profile's own needs_db — vacuously False for an
      empty suites tuple (a bare `cassini run`/`cassini run ci`). This is
      the ONLY rule that is provably safe for every profile shipped with
      cassini today: salesagent's own needs_db is non-empty too, and its
      routine full run (bare, or `ci` with no suite) must NOT provision a
      sidecar it neither needs nor wants — run_all_tests.sh already brings
      up its own. Inferring "needs_db if the profile declares any at all"
      for the empty case would regress that. agent-stark's own convention
      (needs_db = ["all"], a real suite named "all") names its suite
      explicitly rather than relying on the empty case, so this rule is
      sufficient for it too.
    - env merges prof.env with every covered suite's own suite_env, in
      suites order — a later suite in the tuple wins a key collision,
      the same merge box_facts() does for its one suite, extended to N.
    """
    if prof is None:
        return None
    env = dict(prof.env)
    for suite in suites:
        env.update(prof.suite_env.get(suite, {}))
    return lifecycle.BoxFacts(
        compose_file=prof.compose_file,
        service=prof.service,
        db=lifecycle.DbFacts(
            image=prof.db.image,
            user=prof.db.user,
            password=prof.db.password,
            db=prof.db.db,
            tmpfs_size=prof.db.tmpfs_size,
        ),
        needs_db=any(prof.needs_database(s) for s in suites),
        env=env,
        # cassini-5lzl: only a FULL RUN carries these. A slice never invokes
        # the repo's own gate script, so box_facts() (above) deliberately does
        # NOT set them — grading a slice against the whole gate would mark
        # every declared step ABSENT and redden a healthy slice, which is
        # cassini-ihks's shape one field over.
        gate_steps=prof.gate_steps,
        # cassini-78ep: also only a FULL RUN. This is what start_run()'s
        # admission check compares against the box's available memory, and it
        # is a whole compose stack's figure -- box_facts() (above) deliberately
        # does NOT set it, because a slice is one container and admitting it
        # against a full stack's requirement would refuse work that fits.
        mem_gb=prof.mem_gb,
    )


def _profile_service(root: str) -> str:
    """The compose service this repo's slices run in, for the banner.

    The banner said `image {wid}-tests` unconditionally, which is salesagent's
    service name — for any other repo it named an image that is never built.
    """
    p = profile.load(root)
    return p.service if p else "tests"


def _profile_line(root: str) -> str:
    """One line saying which profile answered, and where it came from.

    The search order has four entries — $CASSINI_PROFILE, .cassini.toml,
    pyproject.toml, and one shipped with cassini and matched by marker files —
    and until this there was no way to see which one won. When the wrong image
    gets built that is the first question, and re-deriving the search by hand is
    a poor answer to it.
    """
    p = profile.load(root)
    return f"    profile  : {p.name} — {p.source}" if p else "    profile  : none"


def host_phrase() -> str:
    """The box, and WHERE that box came from, in one phrase (cassini-dche).

        'worker-a-vm' (from REMOTE_TEST_HOST)
        'worker-vm' (default — REMOTE_TEST_HOST unset)

    Exactly `_profile_line()` above, for the box instead of the profile, and
    for the same stated reason: when the wrong thing gets run, "where did this
    come from" is the first question, and re-deriving it by hand is a poor
    answer. An agent that typed the override and reads `unset` learns in one
    line that its environment never reached this process — the reported
    incident, which was otherwise invisible because a defaulted host and a
    requested one printed identically.

    The FACT and the RENDERING are both runtime's now (`host_source()` and
    `host_phrase()`); what stays here is WHICH NAME the host is read through —
    main's own `host`. That is not incidental: every other line in these
    banners interpolates that same name, so a caller (or a test) that
    substitutes it gets a provenance line naming the same box as the address
    beside it. Letting runtime resolve the value itself here would let one
    banner name two different machines.

    The rendering moved out (cassini-ns3d) because main.py is the top of the
    import graph and `cassini stats`/`top` sit below it — they needed this
    exact phrase and could not import it, so they named no box at all. This
    delegation is what keeps them saying the same sentence as these banners
    rather than a second one of their own.

    cassini-9rx5.12 adds the third origin a host can have: cassini chose it
    for this process, by placing a full run or by reading the launch record
    (`_pin_host()`). It travels in REMOTE_TEST_HOST like any pinned host, so
    without this the phrase would name a fleet choice as the caller's own.
    """
    resolved = host()
    return _host_phrase(resolved, _pinned_origin(resolved))


def _host_phrase(resolved: str, origin: str | None) -> str:
    """`resolved`, and who chose it: `origin` when cassini did, else where
    `runtime.host_phrase()` says it came from. The one rendering of both
    (cassini-2i57.6), so the line `resolve_run_host()` composes before a host
    is applied reads exactly as `host_phrase()` does after."""
    if origin is not None:
        return f"'{resolved}' ({origin} — {runtime.HOST_ENV} unset)"
    return runtime.host_phrase(resolved)


# Beside REMOTE_TEST_HOST whenever cassini, not the caller, chose the host for
# this process: "<ssh alias> <origin>". runtime owns the name and its reading
# (`runtime.chosen_host()`), so the transport can tell a host cassini chose
# from the caller's own (cassini-2i57.35); `_pin_host()` writes it.
HOST_ORIGIN_ENV = runtime.HOST_ORIGIN_ENV
PLACED_ORIGIN = "placed by the fleet"
RECORDED_ORIGIN = "where this worktree's last full run launched, recorded on this machine"


def _pin_host(alias: str | None, origin: str | None) -> None:
    """Set this process's host, and say who chose it (cassini-9rx5.12): the
    one write of REMOTE_TEST_HOST in cassini/ (cassini-2i57.6).

    REMOTE_TEST_HOST is the one seam every lower layer reads the host
    through, per call (`runtime.host()`), so setting it once before the first
    read routes the sync, the launch, and every daemon read alike. The origin
    goes in the environment beside it, so the two cannot describe different
    processes. `origin` None leaves the origin unsaid, so the host reads as
    the caller's own; `alias` None unpins both.

    A known gap, not the design, until cassini-ry7g: code that needs a
    particular host receives it as a parameter (docs/architecture/
    principles.md, "Hand out a capability"), and once each capability is
    built from a host, a host written here after it was built steers
    nothing. So the write has one owner, called by the per-run preamble
    (`_per_run()`) and by placement (`_place_on_fleet()`), and
    tests/test_guards_the_host_is_written_in_one_place.py keeps it the only
    one. Beside it the host is already a value: `RunHost.alias`,
    `runtime._run_remote(host=)`, and every verb of cassini/boxslots.py,
    which is how a reservation reaches the machine placement chose before
    anything is pinned (cassini-2i57.10; main's `_asking` once rewrote this
    variable around it).
    """
    if alias is None:
        os.environ.pop(runtime.HOST_ENV, None)
    else:
        os.environ[runtime.HOST_ENV] = alias
    if alias is None or origin is None:
        os.environ.pop(HOST_ORIGIN_ENV, None)
    else:
        os.environ[HOST_ORIGIN_ENV] = f"{alias} {origin}"


def _pinned_origin(resolved: str) -> str | None:
    """Who chose `resolved`, when cassini pinned it for this process; else None.

    Only while REMOTE_TEST_HOST still holds that same alias, and only while a
    fleet configuration exists: a fleet origin claimed with no fleet would
    name a choice nobody made.
    """
    chosen = runtime.chosen_host()
    if chosen is None or chosen[0] != resolved or not fleet_service.configured():
        return None
    return chosen[1]


class RunHost(NamedTuple):
    """The machine a command about one run reads, who chose it, and what is
    said about that (cassini-2i57.6).

    Built once per command by `resolve_run_host()`, the one answer to "which
    machine is this run on". It is the host as a value: `_per_run()` applies
    it through `_pin_host()` today, and once cassini-ry7g.3 builds each
    capability from a host, this is the value it is built from.
    """

    alias: str
    """The ssh alias the command reads."""
    run_id: str | None
    """The full id of the recorded full run whose launch chose `alias`; None
    when no launch record did."""
    origin: str | None
    """Who chose `alias` when this machine's launch record did, in the words
    `host_phrase()` then names it with; None when REMOTE_TEST_HOST or the
    default did, which `runtime.host()` reads already."""
    said: tuple[str, ...]
    """The lines that say who chose `alias`, each once; none without a fleet,
    where nothing about the host changes."""


def resolve_run_host(wid: str, id_: str | None) -> RunHost:
    """Which machine a command about `wid`'s run reads (cassini-9rx5.12,
    cassini-2i57.6).

    With a fleet configured, `cassini run` places a full run on some machine,
    and a later `status`, `follow`, `logs`, `kill`, `containers` or `is-live`
    that read the single-host default would describe a machine that never
    saw the run. The first of these that answers decides:

    1. REMOTE_TEST_HOST: the caller chose, and the choice wins over any record.
    2. The launch record of the run the caller named (`id_`'s run id half),
       completed by `launchstamp.complete()` when it is the eight characters
       the RUN column shows (cassini-c7vj). A prefix two recorded runs share
       raises `model.AmbiguousRunKey` naming both, so no machine is chosen
       for either. A named run with no record reads the default (4), said so:
       an id that is not recorded is never stood in for by another run.
    3. With no run named, the newest recorded full run's (a later slice does
       not move it, cassini-9rx5.14), naming which run that is and the
       worktree's other recorded runs on other machines.
    4. The default.

    Without a fleet configuration only 1 and 4 apply and nothing is said:
    single-host behaviour, unchanged. The record chooses the machine only;
    the command still completes the prefix against that machine's own poll
    (`PerRun.target()`), so a prefix one recorded full run and one live slice
    share is refused there, by main's rule (docs/architecture/
    results-and-identity.md).
    """
    named = requested_run_id(id_)
    fleet = fleet_service.configured()
    if runtime.host_source() == runtime.HOST_ENV or not fleet:
        return RunHost(host(), None, None, (f"fleet  : reading {host_phrase()}",) if fleet else ())
    if named:
        record = launchstamp.complete(wid, named)
        if record is None:
            said = f"fleet  : no full run {named} of {wid} is recorded on this machine; reading {host_phrase()}"
            return RunHost(host(), None, None, (said,))
        origin = f"where run {record.run_id} launched, recorded on this machine"
        return RunHost(record.host, record.run_id, origin, (f"fleet  : reading {_host_phrase(record.host, origin)}",))
    recorded = launchstamp.full_runs(wid)
    if not recorded:
        said = f"fleet  : no full run of {wid} is recorded on this machine; reading {host_phrase()}"
        return RunHost(host(), None, None, (said,))
    newest, older = recorded[0], recorded[1:]
    # The poll of that machine discloses the worktree's other runs ON it
    # (`_note_other_runs()`); only this record knows the ones elsewhere. The
    # few most recent: enough to find a run, not a history of every one.
    elsewhere = [r for r in older if r.host != newest.host]
    shown = 3
    lines = [
        f"fleet  : reading {_host_phrase(newest.host, RECORDED_ORIGIN)}",
        f"fleet  : newest full run of {wid} recorded on this machine: {newest.run_id}",
        *(
            f"fleet  : also recorded: {model.RunKey(wid, r.run_id)} on '{r.host}'; name it to read that machine"
            for r in elsewhere[:shown]
        ),
    ]
    if len(elsewhere) > shown:
        lines.append(f"fleet  : and {len(elsewhere) - shown} older full run(s) of {wid} on other machines")
    return RunHost(newest.host, newest.run_id, RECORDED_ORIGIN, tuple(lines))


def base_phrase() -> str:
    """The RUN ROOT, and where that root came from, in one phrase (cassini-sh0c).

        '/srv/other-runs' (from REMOTE_TEST_BASE)
        '/srv/sa-runs' (default — REMOTE_TEST_BASE unset)

    `host_phrase()`'s exact sibling, for the box's addressing ROOT instead of
    its name, and deliberately the SAME mechanism rather than a parallel one:
    `runtime.provenance_phrase()` renders both, and `model.BASE_ENV` names the
    variable once for both this and `model.run_root()`.

    Lower blast radius than the host case, which is why it was not generalised
    preemptively: a wrong base yields a clean "no run found" rather than someone
    else's plausible numbers. It is still the same defect in kind -- an honoured
    override and one that never reached the process printed identically -- and
    the cost of closing it, once the mechanism exists, is this function.

    Reads `run_base()`, so it answers about the root cassini WILL use, not about
    a value captured earlier. Only the RUN root is overridable: a slice's tree
    goes to `model.SLICE_ROOT`, which `REMOTE_TEST_BASE` cannot reach and which
    `run_root()` actively refuses to alias (cassini-20i0) -- so this phrase must
    never be printed beside a slice address.
    """
    return runtime.provenance_phrase(run_base(), model.BASE_ENV)


def refuse_if_cwd_is_not_this_repo(root: str) -> None:
    """Refuse a launch when git resolved a tree this process is not standing in.

    `repo.cwd_outside()` has the mechanism and the live precedent. What
    matters here is that this is a REFUSAL and not a warning: everything
    downstream — the wid, the mirror directory, the sync, the manifest, the
    numbers that come back — is derived from `root`, so proceeding produces a
    complete, plausible, fully-attributed result about the wrong code. That is
    cassini-dche's actual danger, and it is the one failure mode where
    stopping costs a retype and continuing costs a wrong belief.

    Both paths are named, because either one may be the surprising one: the
    caller may have meant the cwd (a leaked `GIT_DIR`) or may have meant the
    git root (a stale shell). Naming only one leaves them guessing which.
    """
    diverged = repo.cwd_outside(root)
    if diverged is None:
        return
    here, there = diverged
    note(" ✗  REFUSING: git resolved a repo root that is not the directory this process is in.", WARN)
    note(f"    cwd      : {here}", WARN)
    note(f"    git root : {there}", WARN)
    note("    everything this run reports — the mirror, the wid, the results — comes from the", DIM)
    note("    git root, so continuing would run and grade a tree you are not standing in.", DIM)
    note("    unset GIT_DIR/GIT_WORK_TREE, or cd into the tree you mean, then retry.", DIM)
    raise typer.Exit(2)


def _looks_like_a_path(arg: str) -> bool:
    """Whether this token names tests rather than a suite. Same rule as
    lifecycle._looks_like_a_test_path, and for the same reason: a target is a
    path or a node id, and everything else is a word."""
    return "/" in arg or "::" in arg or arg.endswith(".py") or arg.endswith(".feature")


def _names_a_test_path_here(arg: str, root: str) -> bool:
    """Whether `arg` (a path or a node id) names something in the tree at `root`."""
    path = arg.split("::", 1)[0]
    return bool(path) and not path.startswith("-") and os.path.exists(os.path.join(root, path))


def unsplit_test_paths(pytest_args: list[str], command: list[str], root: str) -> list[str] | None:
    """The parts of the first argument that is several test paths joined by
    spaces, or None (cassini-h5tj).

    That argument is an unsplit shell variable: zsh does not word-split an
    unquoted `$FILES`, so `cassini test unit $FILES` hands over ONE argument
    holding every path, and pytest exits 4 looking for a single file by that
    whole name (cassini-unok, 17 paths). cassini is right to pass it through
    as given; the caller is owed a line saying what it looks like.

    Read from the tree, not guessed from shape, so an argument that merely
    contains a space is left alone: every part must name a path that exists
    under `root` (so `test_x[a b]` never qualifies), and the space must not lie
    inside one existing path (`tests/my dir/test_a.py`). A `-k`/`-m` value
    needs no rule of its own: words in an expression are joined by `and`,
    `or` or `not`, and an operator is not a path in the tree. And only an
    argument that reaches pytest as one element of `command` counts: a
    profile template that substitutes {args} into its own shell line splits
    it there, and the warning would describe something that does not happen.
    """
    for arg in pytest_args:
        parts = arg.split()
        if len(parts) < 2 or arg not in command:
            continue
        head = arg.split("::", 1)[0]
        if len(head.split()) > 1 and _names_a_test_path_here(head, root):
            continue
        if all(_names_a_test_path_here(p, root) for p in parts):
            return parts
    return None


def suites_for(root: str) -> dict[str, str]:
    """The suite vocabulary this repo declares.

    Replaces SUITE_ENV, whose keys were the suite names and whose values were
    TOX ENV NAMES — dead data since slices went to direct pytest, and its only
    remaining reader used it as a set. Moving the keys into the profile deletes
    a stale abstraction rather than adding one.
    """
    p = profile.load(root)
    return dict(p.suites) if p else {}


def resolve(suite: str, extra: list[str], known: dict[str, str]) -> tuple[str, list[str]]:
    """Return (suite_keyword, pytest_args). `suite` may be a keyword or a test path.

    `known` is passed IN rather than read from the repo. The first version of
    this change had resolve() call profile.load() itself, which turned a pure
    function into one whose answer depended on the current directory — and made
    its own tests depend on which repo they ran in. The caller knows the root;
    the vocabulary is an argument.
    """
    if suite in known:
        return suite, extra
    if known and not _looks_like_a_path(suite):
        # A repo that declares its vocabulary is entitled to be believed. Without
        # this, an unknown word fell through the path heuristics below and became
        # `unit` — so `cassini test fast` in a repo whose suites are fast/all ran
        # something else entirely and said nothing (cassini-5r7).
        raise typer.BadParameter(f"'{suite}' is not a suite this repo declares. Try: {', '.join(sorted(known))}")
    # A path was given as the first token — autodetect suite, fold path into args.
    args = [suite, *extra]
    if "e2e" in suite or "admin" in suite:
        raise typer.BadParameter(
            f"'{suite}' needs the full Docker stack (server + nginx). "
            f"Use:  ./run_all_tests.sh ci {suite} [args]   (full offload)"
        )
    if "integration" in suite:
        return "integration", args
    if "bdd" in suite:
        return "bdd", args
    return "unit", args


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def test(
    ctx: typer.Context,
    suite: str,
    nodetach: bool = typer.Option(
        False,
        "--nodetach",
        help="Accepted and ignored: a slice is always synchronous. Present so it is not passed to pytest.",
    ),
) -> None:
    """
    Run a test slice on the CI box — same command everywhere. Auto-detect (no
    sync/ssh overhead) fires only INSIDE the workload VM itself; the physical
    box (example) is a client too and needs its own ssh access, same as the Mac.

      cassini test integration tests/integration/test_products.py -k foo -x
      cassini test unit -k test_brand
      cassini test bdd tests/bdd/test_uc004_deliver_media_buy_metrics.py -k roas
      cassini test tests/integration/test_foo.py -x      # suite autodetected from path

    suite: unit | integration | bdd  (or a test path — suite is inferred).
    e2e/admin need the full stack — use ./run_all_tests.sh for those.

    The slice gets the profile's forward_env names, from your shell or the
    profile's secrets file: `cassini env` shows which, and from where.
    """
    # Declared, not forwarded. `cassini run` detaches by default and takes
    # --nodetach; a slice is always synchronous, because watching its output is
    # the point of a slice. Without this the word fell through to pytest and
    # came back as "unrecognized arguments" four layers from the mistake
    # (cassini-03k.34). Accepted rather than rejected: whoever types it wants
    # exactly what already happens.
    del nodetach
    suite, pytest_args = resolve(suite, list(ctx.args), suites_for(repo.repo_root()))
    root = repo.repo_root()
    # Before the wid, the mirror path and everything derived from them
    # (cassini-dche): all of it is a function of `root`, so a root that is not
    # the tree in front of this process is a wrong answer to every question
    # below, arriving as a plausible one.
    refuse_if_cwd_is_not_this_repo(root)
    wid = worktree_id(root)
    local = on_workload_host()
    # Same command either place, but a mirror is pointless when the "box" IS
    # this machine — bind-mount the real worktree directly, no rsync/mirror/
    # sync step at all (nothing to reconcile, source and dest are the same path).
    dest = root if local else f"{BASE}/{wid}"
    # The capabilities this invocation builds, once (cassini-ry7g.3): the
    # in-flight warning's poll, the follow and the reconcile read through the
    # observer, and the launch is handed both.
    observer, mutator = daemon.observer(), daemon.mutator()  # noqa: TID251

    note("═" * 68)
    if local:
        note(f" ▸  LOCAL RUN — {suite} slice, already on the box.", INFO)
        note(f"    worktree : {root}")
    else:
        note(f" ☁  BOX RUN — {suite} slice on {host_phrase()}, NOT this Mac.", INFO)
        note(f"    worktree : {root}")
        note(f"    remote   : {host()}:{dest}   (image {wid}-{_profile_service(root)})")
        # No `base` provenance line here, deliberately (cassini-sh0c). `dest` on
        # this path is under `model.SLICE_ROOT`, which REMOTE_TEST_BASE does not
        # override -- `model.run_root()` REFUSES an override equal to SLICE_ROOT
        # outright (cassini-20i0). A provenance line here would be a
        # true-looking sentence about a variable that cannot affect the address
        # printed above it, which is the same class of false evidence the line
        # exists to prevent on the full-run banner. The full run's banner has
        # one; this one has nothing to say.
    note(_profile_line(root))
    warn_if_a_full_run_is_in_flight(observer, wid)
    note("═" * 68)

    # Loaded before the sync below (not after, as it used to be) so a profile's
    # `[tool.cassini.sync] include` (cassini-g3sf) can reach `sync_tree()` —
    # the None-check stays exactly where the rest of this function needs it.
    prof = profile.load(root)
    if prof is None:
        raise typer.BadParameter(
            f"{root} declares no cassini profile, so there is nothing to say which suites it has, "
            f"which image to build or which database to start. Add .cassini.toml, or a "
            f"[tool.cassini] table in pyproject.toml. Running it as if it were salesagent is how "
            f"a repo gets someone else's stack."
        )
    # What the slice forwards (cassini-ud13): the profile's own `forward_env`
    # names, from the caller's shell, else from the profile's secrets file,
    # through the reader `run` and `start-run` use. Not FORWARD_ENV's nine:
    # they size a full run, and a slice never carried them. Before the sync,
    # so a file it cannot trust refuses the slice with nothing synced.
    fw = _forwarded(_slice_forwards(prof), prof, root=root, nothing="nothing was synced and no slice was launched.")
    _note_forwarded(fw, prof)

    if not local:
        try:
            sync_mod.sync_tree(root, BASE, wid, include=prof.sync_include)
        except lifecycle.DaemonRefused as exc:
            # cassini-yzr3. sync_tree() reaches the daemon through
            # runtime._run_remote()'s verified_daemon() precondition, which
            # cassini-ockg made raise DELIBERATELY here: an `rsync --delete`
            # against a daemon/box this process never confirmed is the
            # destructive half. What was missing is only the caller's handling.
            #
            # Exit 2, the SAME code as the follow/attach refusal below, rather
            # than a louder one for the write-side precondition. cassini-i480's
            # precedent is not about severity: "could not reach the daemon" must
            # stay distinguishable from every other outcome across every command,
            # and a second code here would make one condition map to two,
            # depending on which of cassini's internal calls happened to run
            # first. The ordering also makes the severity argument backwards --
            # this runs BEFORE launch, so nothing has been started; the follow
            # refusal is the one where a run is already in flight.
            note(f"could not reach the daemon: {exc}", WARN)
            note("nothing was synced and no slice was launched.", DIM)
            raise typer.Exit(2) from None
    # pytest, directly. Asking the app's own entry point for a slice made the
    # two commands identical in cost as well as in shape: `cassini test unit`
    # paid a full stack bring-up and the script's import-validation preflight to
    # run a handful of tests, which is why the fast path existed in the first
    # place (cassini-llw).
    #
    # This is NOT the second executor that was correctly removed. The supervisor
    # still holds the slot, owns the expiry and records the exit code; what
    # differs is the command, and the container it runs in is built by the
    # supervisor INSIDE its slot so the expiry counts from when work starts.
    pytest_cmd = slice_argv(prof, suite=suite, pytest_args=pytest_args, workdir=dest)
    # cassini-h5tj: one line, and the slice still runs with the argument as given.
    unsplit = unsplit_test_paths(pytest_args, pytest_cmd, root)
    if unsplit:
        note(
            f"warning: one argument holds {len(unsplit)} test paths separated by spaces ({unsplit[0]} …), "
            "so pytest gets them as ONE path; zsh does not split an unquoted $VAR: write ${=VAR} or use an array.",
            WARN,
        )

    # ONE way in. `test` differs from `run` in the COMMAND it passes and
    # nothing else — same supervisor, same run slot, same labels, same expiry,
    # same manifest. It used to call run_slice directly, which built a bare
    # container that held no slot, so `cassini test` ran regardless of how many
    # full runs were in flight and the box's concurrency policy applied to only
    # half the ways of putting work on it.
    #
    # That was not caught by tests and would not have been: a suite covers the
    # paths someone wrote, not the next one. tests/test_one_way_in.py makes a
    # second path fail to exist rather than fail a test.
    #
    # `prof` is the one loaded above, not a second read of the same file. The
    # duplicate load here re-widened its type to `Profile | None` after the
    # refusal fifteen lines up had already ruled that out — harmless until
    # something needed a field off it (cassini-qay.6), and then it means the
    # None-check no longer covers the value actually used.
    try:
        launched = launch_mod.launch(
            observer,
            mutator,
            kind=labels.Kind.TEST,
            wid=wid,
            worktree=repo.worktree_name(root),
            branch=repo.current_branch(root),
            base=run_base(),
            workdir=dest,
            suites=(suite,),
            command=pytest_cmd,
            box=box_facts(prof, suite),
            # Deliberately NOT part of BoxFacts, which is "everything about a repo
            # that is needed ON THE BOX". This one is needed on the MAC, by the
            # display, and it is stamped as a label at launch rather than parsed by
            # the supervisor. Folding it into BoxFacts would also have missed the
            # full-run path entirely, which passes no box= at all.
            required_services=prof.required_services,
            # And which of them mean it is COMING UP — a separate roster because
            # over-declaring the first makes a false alarm and under-declaring this
            # one makes the run disappear (cassini-os0).
            provisioning_services=prof.provisioning_services,
            project=prof.name or None,
            billing_identity=fleet_service.user_billing_identity(),
            # cassini-ud13: into the supervisor's environment, as a full run's
            # are; the supervisor hands these names on to the slice's container.
            forward=fw.values,
        )
    except lifecycle.DaemonRefused as exc:
        # cassini-yzr3: start_run() calls verified_daemon() as its own first
        # line, so launch() carries the same refusal the follow below already
        # handles -- and had no handling at any of its three call sites. Same
        # exit 2, per this function's own sync handler above.
        note(f"could not reach the daemon: {exc}", WARN)
        note("no slice was launched.", DIM)
        raise typer.Exit(2) from None
    except sync_mod.RemoteNotReady as exc:
        # cassini-qwv9, same site: the box-readiness check start_run() now
        # does right beside verified_daemon() -- same exit 2, same "don't let
        # this read as a crash" reasoning as the DaemonRefused handler above.
        note(f"{exc}", WARN)
        note("no slice was launched.", DIM)
        raise typer.Exit(2) from None
    name, own_run_id = launched.name, launched.run_id
    note(f"{DIM}supervisor {name}{END}")
    try:
        rc = follow_mod.follow_supervisor(observer, wid, container=name)
    except follow_mod.Unobserved as exc:
        # A traceback here would be read as a cassini crash rather than as what
        # it is: the run's result is unknown. Exit 2 — not the suite's code,
        # because there is no suite code to report. A machine its provider
        # reclaimed says so first, as `cassini run`'s follow does (cassini-2i57.30).
        _exit_if_reclaimed(wid)
        note(f"{exc}", WARN)
        note("check the box directly:  cassini status", DIM)
        raise typer.Exit(2) from None
    except lifecycle.DaemonRefused as exc:
        # cassini-4b97: same gap cassini-mni9 already closed for
        # containers()/logs()/follow() -- follow_supervisor() reaches the
        # daemon repeatedly with no exception handling of its own around a
        # genuine handshake refusal. Same honest report, not a traceback.
        _exit_if_reclaimed(wid)
        note(f"could not reach the daemon: {exc}", WARN)
        raise typer.Exit(2) from None
    note(f"{DIM}slice exit={rc}{END}")
    # cassini-c5h1. `run` and `test` differ ONLY in the command they hand
    # launch.launch() -- and that stopped being true at the very last line,
    # where `run` reconciled (which is what pulls artifacts back to the client
    # and prints the summary) and `test` simply exited. A slice therefore
    # synced NOTHING back: the box kept the only copy of the junit report the
    # slice was graded by, and the run was unfetchable the moment its
    # containers were reaped. Same tail, one helper, keyed to this slice's OWN
    # run id.
    raise typer.Exit(reconcile_and_grade(observer, wid, dest, rc, own_run_id=own_run_id))


@app.command()
def sync(
    base: str = typer.Option(BASE, "--base", help="Mirror root on the box."),
    root: str = typer.Option("", "--root", help="Worktree to mirror (default: this repo)."),
    clean: bool = typer.Option(
        True,
        "--clean/--no-clean",
        help=(
            "Sweep residue predating the manifest (default: on — see sync_tree()'s docstring, "
            "cassini-jwj0: the manifest-diff-only path cannot ever detect drift that entered "
            "outside the manifest chain, and measured cost is the same one round trip either "
            "way). --no-clean opts back into the incremental-only path."
        ),
    ),
    prune: bool = typer.Option(True, "--prune/--no-prune", help="Remove files gone locally."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Transfer nothing; just list what the prune would remove."),
) -> None:
    """Mirror this worktree to the box, deleting what no longer exists locally.

    `cassini test` calls this itself; the full-run wrapper (salesagent-remote-run) shells
    out to it so BOTH mirror roots — /root/sa-tests and /root/sa-runs — get the same
    prune. Cleaning one never cleaned the other, which is how a deleted test kept
    failing a full run (salesagent-rc17).
    """
    root = root or repo.repo_root()
    wid = worktree_id(root)
    flags = "".join([" (--no-clean)" if not clean else "", " (--dry-run)" if dry_run else ""])
    note(f"sync {root} → {sync_mod.describe_target(f'{base}/{wid}')}{flags}")
    # cassini-dche's disease scan: this is the third display surface that names
    # a box, and `sync` is the one that PLANTS A TREE there. `describe_target()`
    # already omits the host when the copy is purely local (its own docstring:
    # "output that states something the code did not do"), so the provenance is
    # gated on the same fact rather than announcing a box that is not involved.
    if not on_workload_host():
        note(f"    host     : {host_phrase()}", DIM)
    # A repo with no profile at all (`prof` can be None, same as the `start-run`
    # path profile.py's own docstring notes) has no `sync_include` to give —
    # `()` reproduces exactly what this command did before that field existed.
    prof = profile.load(root)
    try:
        sync_mod.sync_tree(
            root, base, wid, prune=prune, clean=clean, dry_run=dry_run, include=prof.sync_include if prof else ()
        )
    except lifecycle.DaemonRefused as exc:
        # cassini-yzr3. The THIRD sync_tree() caller -- the bead named the two
        # inside test()/run() and this one was found by the codebase scan. Same
        # disease, same handling: a command whose whole job is the sync must not
        # report its own precondition as a traceback.
        note(f"could not reach the daemon: {exc}", WARN)
        note("nothing was synced; the box's copy is unchanged.", DIM)
        raise typer.Exit(2) from None


# The run root, defined ONCE — in model.py, where the attribution rule can see
# it. The comment here used to read "mirrors salesagent-remote-run's own
# default", which is the founding disease of this epic stated in its own words.
# The wrapper asks for it now (`cassini run-base`), so there is nothing to
# mirror. REMOTE_TEST_BASE still overrides it (salesagent's contract) — but the
# override is applied in model.run_root(), so an overridden root is ATTRIBUTABLE
# rather than invisible to every ownership lookup (cassini-fudf).
RUN_BASE = model.RUN_ROOT  # shared (group `ci`)


def run_base() -> str:
    return model.run_root()


# Sort floor for a run with no start time — it loses to any run that has one.
_NEVER = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _remote_manifest_payload(remote_path: str) -> dict | None:
    """The JSON payload at `remote_path` on the box, or None when there is
    nothing usable there -- no file, an unreachable box, or bytes that are not
    a JSON object.

    Factored out because there are now TWO manifest-shaped files a reader
    fetches off a box (`manifest.json` itself and the preserved record of a
    displaced run, cassini-98i4), and the transport/decode/parse-or-None chain
    is identical for both. A second hand-written copy of it is how
    `remote_manifest_unchecked()` drifted from `manifest.Manifest` once before
    (cassini-jwcu).

    Never raises: an unreachable box is an ordinary answer here, and every
    caller is already on a path that has something honest to say about a
    record it could not read.
    """
    try:
        raw = sync_mod.read_remote(remote_path)
    except Exception:
        return None
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def remote_displaced_manifest(dest: str, displaced_run_id: str):
    """The PRESERVED record of `displaced_run_id`, taken aside at the moment a
    later run of this worktree overwrote it (manifest.write()'s own
    preservation step, cassini-98i4 leg A) -- or None when there is none.

    This is the only reader of that family, and it exists because the
    alternative answer is nothing at all: the workdir is keyed by worktree,
    `manifest.json` is one mutable slot inside it, and the displaced run's own
    exit code, suites and failure excerpt stop existing the instant the next
    run finishes. The preserved copy carries them, plus the two stamps saying
    who overwrote it and when.

    Keyed through `manifest.displaced_name()` rather than a spelling of the
    name here: one function decides that convention, and the sweep protection
    in sync.py reads the same one (a second copy is how the slice report came
    to be deleted out from under a live slice, cassini-5j42/ksd2).
    """
    payload = _remote_manifest_payload(f"{dest}/{manifest.displaced_name(displaced_run_id)}")
    return None if payload is None else manifest.from_dict(payload)


def remote_run_started(dest: str) -> manifest.RunStarted | None:
    """The run-started marker at `dest` on the box (cassini-cuhw), or None.

    UNCHECKED in exactly the sense remote_manifest_unchecked() is: there is no
    run id parameter, because this reads a single per-workdir slot and has no
    identity of its own to have ignored. Every caller compares the marker's
    `run_id` with the run it is answering about. A marker is never a record of
    how a run ended; it says only that the run it names started, and when.
    """
    payload = _remote_manifest_payload(f"{dest}/{manifest.RUN_STARTED_NAME}")
    return None if payload is None else manifest.run_started_from_dict(payload)


def remote_manifest_unchecked(dest: str):
    """The run's own statement of what it did, read directly off the box, or
    None -- with no opinion at all about WHICH run it belongs to.

    Replaces run_meta(), which parsed sa-run.meta — a file nothing writes any
    more. The manifest is written by the supervisor at completion and keyed by
    run-id, so a report and the invocation that produced it can be matched even
    after every container involved is gone.

    UNCHECKED, and that is the entire contract -- there is no expected_run_id
    parameter here at all, not defaulted to None, simply absent (cassini-8aob:
    mirrors manifest.read_unchecked()'s own split from manifest.read_verified()).
    A caller who needs to know this belongs to a specific run calls
    remote_manifest_verified() instead; this function exists only for callers
    that have no run identity to check yet (reconcile()'s header cosmetics,
    read before it is even known whether a live run resolved at all).

    Shaped by manifest.Manifest itself (manifest.from_dict(), the same parser
    read_unchecked() uses for a local path) rather than a hand-written parallel
    field list -- that duplication is exactly how this function drifted from
    manifest.Manifest before (cassini-dc24's own comment, once already caught
    having to be extended a second time for provisioning_error; cassini-jwcu).
    `worktree`/`branch` are attached on top, not carried by manifest.Manifest
    at all: legacy box-side fields from run_meta()'s old sa-run.meta format
    that predate the manifest.json this function actually reads, kept here
    only because reconcile()'s header cosmetics below still read them when a
    manifest.json happens to carry them.
    """
    d = _remote_manifest_payload(f"{dest}/{manifest.MANIFEST_NAME}")
    if d is None:
        return None
    m = manifest.from_dict(d)
    if m is None:
        return None
    attrs = {f.name: getattr(m, f.name) for f in fields(m)}
    attrs["worktree"] = d.get("worktree")
    attrs["branch"] = d.get("branch")
    return type("RemoteManifest", (), attrs)()


def remote_manifest_verified(dest: str, *, expected_run_id: str):
    """remote_manifest_unchecked(dest), PROVEN to belong to expected_run_id,
    or an exception naming exactly why not.

    Raises manifest.ManifestRunMismatch on a manifest that parses fine but
    belongs to a DIFFERENT run — reconcile() (this function's only caller)
    has always named both ids in its own diagnostic, and a bare None could
    not do that. Raises manifest.ManifestMissing when there is nothing usable
    at `dest` at all -- a DIFFERENT fact from a mismatch, and cassini-8aob's
    whole point is that the two must never again collapse into the same
    return value a caller cannot tell apart (this module's own
    remote_manifest_unchecked()/manifest.read_unchecked() is where a bare
    None still belongs -- an HONESTLY unchecked read, not one hiding a
    swallowed mismatch).

    Falsy-safe like manifest.read_verified(): a manifest whose own run_id is
    empty (written before that field existed) skips the comparison rather
    than being treated as a mismatch. expected_run_id itself must be truthy
    -- there is nothing this function can prove against an empty string, and
    a caller with nothing to check should call remote_manifest_unchecked()
    instead.
    """
    if not expected_run_id:
        raise ValueError(
            "remote_manifest_verified() requires a real expected_run_id; "
            "call remote_manifest_unchecked() when there is none"
        )
    got = remote_manifest_unchecked(dest)
    if got is None:
        raise manifest.ManifestMissing(dest)
    if got.run_id and got.run_id != expected_run_id:
        raise manifest.ManifestRunMismatch(got.run_id, expected_run_id)
    return got


def _normalized_stale_operands(stamp_dir: str, run_started: datetime) -> tuple[datetime, datetime] | None:
    """(report time, run-start time), both normalized to aware UTC and floored
    to the minute the DDMMYY_HHMM dirname can carry — or None when
    `stamp_dir`'s own name carries no stamp at all.

    Factored out of stale_report_note() so ITS verdict and
    stale_report_forensics()'s record of the same comparison (cassini-z2gd)
    read from one computation, never two independent ones that could quietly
    disagree on what "compared" means — the same duplicate-oracle failure
    cassini-zho8 closed elsewhere in this module. `run_started` must already
    be known aware (`.tzinfo is not None`); the naive case is its own
    forensically distinct fact and is not folded in here.
    """
    written = results.stamp_time(stamp_dir)
    if written is None:
        return None
    # Both operands normalized to ONE zone at the comparison site, not
    # trusted to already agree because each side is UTC today (cassini-s7tw's
    # Core Invariant) — a no-op for the common case, and the only thing that
    # keeps a validly-but-differently-offset `run_started` (a daemon host
    # whose own clock is CEST, correctly labelled `+02:00`) from ever being
    # compared on its raw numerals instead of the real instant it names.
    written_utc = written.astimezone(timezone.utc)
    # written carries only minute precision (the DDMMYY_HHMM stamp has no
    # seconds); floor run_started to match before comparing, or a run that
    # started and produced its own report within the same minute reports its
    # own fresh totals as stale (cassini-da5).
    started_utc = run_started.astimezone(timezone.utc).replace(second=0, microsecond=0)
    return written_utc, started_utc


def stale_report_note(
    stamp_dir: str | None,
    run_started: datetime | None,
) -> str | None:
    """A line warning that these totals are not from the run just reported.

    status prints a header about ONE run and then per-suite totals from whatever
    report JSON is in the directory. A slice writes no test-results/innet_*
    directory at all, so the table underneath belongs to some earlier run in the
    same tree: exit=5 above, 6199 passed below, nothing connecting or separating
    them (cassini-03k.38).

    A warning rather than a suppression — after a slice, the previous full run's
    totals are often exactly what someone wants. They must simply not read as
    this run's.

    None whenever anything is unknown. Calling a report stale on a guess is the
    same failure in the other direction.

    Unchanged in behavior by cassini-z2gd: that ticket found this decision
    itself unimpeachable (the live boxes it could reach were correctly
    configured) but the SILENCE either side of it leaves nothing for a future
    recurrence to be diagnosed from — see stale_report_forensics() below,
    which records the raw facts behind this same verdict without altering it.
    """
    if stamp_dir is None or run_started is None:
        return None
    if run_started.tzinfo is None:
        # A naive value carries no zone to normalize FROM. This is the
        # "timestamps compared naively" cassini-s7tw is named for: a caller
        # that ever hands this a local wall-clock reading (CEST, say) with no
        # tzinfo at all is one `.replace(tzinfo=utc)` away from silently
        # comparing those numerals as if they were already UTC — a run that
        # truly started at 15:09 CEST (13:09 UTC) would then compare as
        # having started two hours later than it did. Refusing to guess which
        # zone a naive value meant is the same honesty `written is None`
        # already gets below.
        return None
    operands = _normalized_stale_operands(stamp_dir, run_started)
    if operands is None:
        return None
    written_utc, started_utc = operands
    if written_utc >= started_utc:
        return None
    return f"totals below are from {written_utc:%H:%M}, before this run started — it produced no report of its own"


def stale_report_forensics(
    stamp_dir: str | None,
    run_started: datetime | None,
) -> str | None:
    """The raw facts behind a stale_report_note() verdict, meant to survive
    past the terminal that first printed it (cassini-z2gd).

    stale_report_note() answers one question — should a human be told the
    totals below aren't this run's — and correctly says nothing else: a
    missing stamp, a missing run_started, and a naive run_started all read as
    the same silent None it gives an ordinary fresh report, by design. That
    silence is exactly what turned a live false-STALE report into a dead end:
    two boxes, checked days after the fact over ssh, could not confirm or
    rule out either candidate cause, because nothing survived from the run
    that first saw it happen.

    So this is a SECOND thing the comparison states, not infers, the same way
    manifest.py's own additive fields each capture one more fact a run can
    assert about itself without disturbing the fields already there: both raw
    timestamp strings as they actually arrived (including the timezone offset
    `run_started` carried, or its absence), the computed delta, and which of
    stale_report_note()'s two forensically interesting paths produced them —
    "normal" (a genuine stale verdict) or "naive-timestamp-refusal" (the
    cassini-s7tw hardening declining to guess a zone). None in every OTHER
    case (nothing decided, nothing worth recording here) — the same
    silence-when-unknown discipline stale_report_note() itself keeps.
    """
    if stamp_dir is None or run_started is None:
        return None
    report_raw = os.path.basename(stamp_dir)
    if run_started.tzinfo is None:
        return (
            f"comparison path: naive-timestamp-refusal -- run_started={run_started.isoformat()!r} "
            f"arrived with no timezone offset; report={report_raw!r} was never compared against it"
        )
    operands = _normalized_stale_operands(stamp_dir, run_started)
    if operands is None:
        return None
    written_utc, started_utc = operands
    if written_utc >= started_utc:
        return None
    delta = started_utc - written_utc
    return (
        f"comparison path: normal -- report={report_raw!r} (parsed {written_utc.isoformat()}) "
        f"run_started={run_started.isoformat()!r} (parsed {started_utc.isoformat()}) delta={delta}"
    )


def resolve_wid(id_: str | None) -> str | None:
    """The wid inside a caller-supplied id, or the id unchanged.

    `cassini stats`/`top`'s RUN column shows `wid:run_id` (cassini-qf6) so a
    caller has ONE string that both identifies a specific run AND is
    directly usable here — every LOOKUP (latest_of, kill_supervisor) keys
    on the wid alone, so the run_id half, if present, is discarded rather
    than threaded through here; run-scoped narrowing already has its own
    explicit `run_id=` parameter (kill_supervisor, containers_for) for the
    callers that need it. A bare wid, or None, passes through unchanged —
    the argument-free `cassini status` default (this worktree, whichever
    run) never had a run_id to split off.

    That the LOOKUP stays wid-scoped does not mean the run_id is worthless
    to a caller: `requested_run_id()` below recovers it so `status`/`fetch`/
    `follow` can say, out loud, when the run they found is not the one a
    caller named (cassini-d7v6 symptom B) — reporting, not lookup, so it
    lives beside this rather than inside it.

    Parsed by `model.RunKey` (cassini-c7vj), the one type that both renders
    the RUN column and reads it back; this used to split the string by hand.
    """
    return model.RunKey.parse(id_).wid if id_ else id_


def requested_run_id(id_: str | None) -> str | None:
    """The run_id half of a caller-supplied `wid:run_id` composite, or None.

    The mirror image of `resolve_wid()`: that one keeps the wid a lookup
    needs, this keeps the run_id a REPORT needs, so a caller who named a
    specific run (the exact string `cassini stats`/`top`'s RUN column shows,
    cassini-qf6) can be told, rather than left to assume, when the run
    actually found under that wid is a different one (cassini-d7v6 symptom
    B: a poller polled a killed run's wid, a replacement run answered under
    it, and nothing said so).

    As the caller TYPED it: the RUN column shows a prefix of the run id
    (`model.RunKey.shown`), so this may be one. A caller that compares or
    scopes by it must first complete it against the poll (`resolve_target`'s
    `asked`, `_completed_run_id`), or it compares a prefix with a full id and
    reports "SUBJECT CHANGED" about the very run the caller named
    (cassini-c7vj).
    """
    return model.RunKey.parse(id_).run_id if id_ else None


def latest_of(runs: dict, wid: str):
    """This worktree's most recent run out of an already-fetched map, or None.

    PURE, so it can be tested against a hand-built poll reply and so `latest_run`
    is the only thing here that talks to the box. The version before this left
    TWO functions in this file with no callers at all — one of them with a
    passing test over it — which is the disease this epic is about, committed by
    the person fixing it. Found by sweeping for consumers rather than by any
    test going red.

    Ordered by the SUPERVISOR's clock, not RunState.started_at: that one follows
    the work container and is None for every FINISHED run, i.e. for every run
    this is ever asked about.

    Accepts either a bare wid or the `wid:run_id` composite cassini stats/top's
    RUN column shows (cassini-qf6) -- the run_id half is stripped before
    matching, since RunState.wid is never itself a composite.

    A LIVE full run outranks everything else in the worktree (cassini-zn0).
    `cassini wid` is a pure function of the worktree PATH, so a `cassini test`
    slice and a `cassini run` launched from one worktree carry the SAME
    cassini.wid while writing under different roots on the box. The clock alone
    then hands this worktree's identity to whichever started last, and a
    subagent's slice displaced a full run that had been in flight for 23
    minutes: `status` followed `run.workdir` to /srv/sa-tests, read the other
    root's manifest, and the baseline's exit code and suite totals were never
    reported at all.

    A slice is SYNCHRONOUS and already owns the terminal that launched it; a
    full run is detached, and this is the only way to see it. So when both are
    live, the one that needs reporting is the one nobody is watching.

    Deliberately narrower than "prefer Kind.RUN", which would be a new false
    green of exactly the kind this module keeps closing: a worktree holding a
    FINISHED run and a LIVE slice would report the finished run's exit code
    while the slice is what is actually happening (cassini-03k.16's shape).
    The preference applies only among RUNNING full runs, so it adds a tie-break
    to a case that had none and changes no other outcome.
    """
    wid = model.RunKey.parse(wid).wid
    # `supervisor is not None` OR genuinely orphaned work. The supervisor test
    # alone hid the one case the reader most needs to see: state._group gives a
    # work container it cannot confidently attribute its own `wid:orphan-<cid>`
    # row, and that row has no supervisor by construction -- so `cassini status`
    # filtered away the very ambiguity the grouping had just been careful to
    # declare, while `cassini top` showed it (top.py:383). One surface holding a
    # fact another lacks is the C2 violation this epic exists to end, and
    # narrowing _group's arbitration WITHOUT this would have introduced it while
    # fixing cassini-1fv.
    #
    # Still not "every row": furniture alone is an idle WORKSPACE, not a run,
    # and admitting it here would report a warm sidecar as this worktree's
    # latest run.
    mine = [r for r in runs.values() if r.wid == wid and (r.supervisor is not None or r.orphaned)]
    if not mine:
        return None

    def when(run):
        sup = run.supervisor
        return (sup.started_at if sup else None) or _NEVER

    # Orphaned work is RUNNING work, so it belongs in the live tier beside a
    # live full run. Left out of it, an orphan sorts on _NEVER and loses to any
    # FINISHED run of the same worktree -- which would show a stale exit code
    # while unowned work was still executing on the box, the exact inversion
    # cassini-1fv reported from the other direction.
    #
    # `r.orphaned and r.is_running`, not bare `r.orphaned` (cassini-gens):
    # true only under `orphaned`'s ORIGINAL meaning above. cassini-kloa
    # widened `orphaned` to also cover a FAILED run whose containers are
    # exited but still present -- real, but not running -- and that shape
    # must not win the live tier over a genuinely more recent FINISHED run of
    # the same worktree; it belongs in the `mine` fallback below like any
    # other dead run, sorted on its own (stopped) clock.
    live_runs = [r for r in mine if r.is_running and (r.kind is labels.Kind.RUN or r.orphaned)]
    return max(live_runs or mine, key=when)


def latest_run(observer: daemon.Observer, wid: str):
    """This worktree's most recent run, as the box describes it, or None.

    ONE poll answering both questions status needs — where the run ran, and when
    it started — because they are two facts about the same run and fetching them
    separately is how they come to disagree.

    RAISES when the box cannot be polled. It used to swallow that into `None`,
    which told four callers "this worktree has no run" -- indistinguishable from
    a poll that succeeded and found nothing, and the C1 fabrication this epic
    forbids. The sharpest consequence was warn_if_a_full_run_is_in_flight()
    silently NOT warning, in a function whose own docstring says the reported
    incident's worst property was silence.

    Callers that must not fail on it use `latest_run_or_unknown` and SAY they
    could not check, rather than quietly reporting nothing.
    """
    return latest_of(state.list_runs(observer).runs, wid)


def latest_run_or_unknown(observer: daemon.Observer, wid: str):
    """(run, polled) -- the run, and whether the box actually answered.

    For callers that must not raise but must not lie either. `polled=False`
    means the run is None because nothing could be read, not because nothing
    is there.
    """
    try:
        return latest_run(observer, wid), True
    except Exception:
        return None, False


def run_by_id(runs: dict, wid: str, run_id: str):
    """The run this worktree ran under `run_id`, or None. Pure, like latest_of.

    latest_of answers "which run is most recent"; this answers "which run did
    the caller NAME", and they are different questions that had exactly one
    implementation between them. Every RunState in the poll already carries both
    `wid` and `run_id` (read from container labels), so this is a filter over
    data already fetched -- not a second poll and not a second record.

    Returning None is load-bearing: it must surface as "that run is not here",
    never as a fall back to latest_of. Substituting the newest run for the named
    one is the whole of cassini-j7dn.

    `run_id` may be the prefix the RUN column shows (cassini-c7vj): this
    compared it with `==`, so the string `cassini top` told a caller to paste
    never named the run it was drawn from. `model.RunKey.resolve` matches by
    prefix and raises `model.AmbiguousRunKey` when the prefix names two runs.
    """
    return model.RunKey(wid, run_id).resolve(runs)


def addressable_runs(runs: dict, wid: str) -> list:
    """Every run of this worktree the box can still name, newest-looking first.

    Used to DISCLOSE alternatives on a bare wid. Selection is deliberately not
    changed by this -- cassini-zn0's live-run tie-break in latest_of is tested
    behaviour -- but a second run of the same worktree must stop being invisible.
    """
    return [r for r in runs.values() if r.wid == wid and getattr(r, "run_id", None)]


def _dest_for(run, wid: str) -> str:
    """Where a run's artifacts live.

    The fallback used to be `f"{run_base()}/{wid}"` unconditionally, which
    hardcodes the FULL-RUN root: with no run in the poll, a slice's workdir was
    not merely deprioritised, it was unreachable -- so a pruned slice could never
    be fetched even though its manifest was sitting on disk. Falling back to the
    run root is still right when nothing is known (a full run is what `cassini
    run` makes), but a run we DID find always names its own workdir.
    """
    return (run.workdir if run is not None else None) or f"{run_base()}/{wid}"


def _root_holding(wid: str, run_id: str) -> tuple[str, str] | None:
    """(workdir, full run id) of the root whose record names `run_id`, or None
    -- asked of the box's roots rather than of the poll (cassini-c5h1).

    The poll is the LIVE view: it holds a run only while some container of it
    survives, and a finished slice's containers are reaped within minutes. The
    MANIFEST outlives them on purpose ("keyed by run-id, so a report and the
    invocation that produced it can be matched even after every container
    involved is gone" -- remote_manifest_unchecked's own contract), so when the
    poll cannot name a run the caller asked for by name, the roots still can.

    Without this, `_dest_for(None, wid)` fell back to the FULL-RUN root and a
    reaped slice's record -- sitting untouched at `model.SLICE_ROOT/<wid>` --
    was unreachable: `cassini fetch <slice run id>` answered "no run found for
    this id" for a run that had finished perfectly well.

    Costs at most one extra remote read, on the named-run miss path only: the
    run root is the address `_dest_for` would have returned anyway, so only the
    slice root is genuinely additional. Answers None -- and lets the existing
    latest_of()/SUBJECT CHANGED path run -- whenever no root's manifest claims
    the id, so a run whose record really is gone is still reported as replaced
    rather than invented (cassini-d7v6's contract, unchanged).

    cassini-cuhw: a run whose supervisor was killed mid-command wrote no
    manifest at all, only its run-started marker, so the marker's run id is a
    second claim this lookup accepts. Still an identity match, never "the root
    that has a marker": a marker naming a different run claims nothing.

    cassini-c7vj: `run_id` may be the prefix the RUN column shows, so a record
    is matched through `model.RunKey.names` and the record's own FULL id comes
    back with the root -- reconcile() verifies the record against that id, and a
    prefix would fail the check against the very record that matched it. An
    exact match cannot be ambiguous and returns at once, so a full id costs
    what it always did; a prefix keeps reading the remaining roots, and two
    roots holding two different runs under one prefix are refused with both
    named (`model.AmbiguousRunKey`) rather than answered with the first.
    """
    key = model.RunKey(wid, run_id)
    claims: dict[str, str] = {}
    for root in model.cassini_roots():
        candidate = f"{root}/{wid}"
        found = remote_manifest_unchecked(candidate)
        recorded = getattr(found, "run_id", None) if found is not None else None
        if recorded and key.names(wid, recorded):
            if recorded == run_id:
                return candidate, recorded
            claims.setdefault(recorded, candidate)
            continue
        marker = remote_run_started(candidate)
        if marker is not None and marker.wid == wid and key.names(wid, marker.run_id):
            if marker.run_id == run_id:
                return candidate, marker.run_id
            claims.setdefault(marker.run_id, candidate)
    if len(claims) > 1:
        raise model.AmbiguousRunKey(key, list(claims))
    return next(((dest, rid) for rid, dest in claims.items()), None)


def _refused(exc: model.AmbiguousRunKey) -> typer.Exit:
    """Refuse a run id prefix that names more than one run, naming them all.

    Exit 2, the code a command-line tool gives for an argument it cannot act
    on. Refusing is the write path's rule and the honest read: `kill` must not
    pick one of two runs to stop, and `status` must not report on one of two
    runs as if it were the one asked about (cassini-c7vj).
    """
    note(f"refused: {exc}", WARN)
    return typer.Exit(2)


def _completed_run_id(id_: str | None, wid: str, runs: Mapping) -> str | None:
    """The caller's run id, completed against an already-fetched poll.

    For the commands that scope a Docker query by run id (`kill`,
    `containers`): lifecycle's label filter matches a run id exactly, so the
    prefix the RUN column shows must become the full id of the run it names
    before it gets there. Unchanged when the poll holds no run it names, so
    a full id the poll missed is passed on exactly as before. Raises
    `model.AmbiguousRunKey` as `RunKey.resolve` does.
    """
    wanted = requested_run_id(id_)
    return model.RunKey(wid, wanted).completed(runs).run_id if wanted else None


class Target(NamedTuple):
    """The run a caller asked about, where its record lives, the poll that
    answered, and the run id the caller ASKED for, completed (cassini-c7vj).

    `asked` is the caller's run id with the prefix the RUN column shows
    completed to the full id of the run it names, when the poll or a root's
    record names one; the caller's text unchanged when nothing does (a run
    that is genuinely gone, which reconcile() then reports as replaced); None
    for a bare wid. Every comparison and every record check downstream uses
    this, never the typed text, because a prefix compared with `==` against
    a full id is the false "SUBJECT CHANGED" this field exists to end.
    """

    run: model.RunState | None
    dest: str
    polled: model.PollStatus | None
    asked: str | None


def resolve_target(
    observer: daemon.Observer, id_: str | None, wid: str, *, recorded_run_id: str | None = None
) -> Target:
    """(run, dest, polled, asked) for the run a caller actually asked about.

    Returns the PollStatus alongside, so a caller needing a second fact about the
    same reading does not fetch a second reading to get it. `polled` is None only
    when the box could not be asked at all.

    ONE resolution for status/fetch, which had byte-identical copies of it. When
    the caller names a run via the `wid:run_id` composite, that name decides the
    lookup -- not just the report (which is all cassini-d7v6 made it do; its own
    docstring says lookup stays wid-scoped, and main.py's SUBJECT CHANGED warning
    is gated on the composite being supplied at all).

    Purely ADDITIVE: it changes the answer only when the named run is actually
    addressable. Every other path is byte-for-byte what it was.

    Raises `model.AmbiguousRunKey` when the caller's run id prefix names more
    than one run; the command refuses with the candidates (`_refused`).
    """
    wanted = requested_run_id(id_)
    try:
        polled = state.list_runs(observer)
    except Exception:
        # Unreachable box. reconcile() prints the honest "could not reach the
        # daemon" line; there is nothing to disclose and nothing to address.
        return Target(None, _dest_for(None, wid), None, wanted or recorded_run_id)

    # Once the containers are gone, the launch record still names the full
    # run whose machine we chose. Keep that identity for manifest verification
    # instead of asking reconcile to grade an unidentified directory.
    if wanted is None and latest_of(polled.runs, wid) is None:
        wanted = recorded_run_id

    if wanted:
        named = run_by_id(polled.runs, wid, wanted)
        if named is not None:
            return Target(named, _dest_for(named, wid), polled, named.run_id)
        reaped = _root_holding(wid, wanted)
        if reaped is not None:
            dest, full = reaped
            return Target(None, dest, polled, full)

    # Bare wid, OR a named run the box can no longer show us. Both fall through
    # to the existing path deliberately.
    #
    # The unaddressable case is cassini-d7v6's contract and is NOT changed here:
    # it reports the newest run and flags SUBJECT CHANGED loudly (main.py's
    # reconcile), which is tested behaviour. Tightening that to "report nothing"
    # was on the table -- and workdir being `<root>/<wid>` means an overwritten
    # record leaves genuinely nothing to fetch -- but refusing to answer at all
    # takes away the one signal a poller has that its run was replaced. That is a
    # separate decision about an existing guarantee, not something to smuggle in
    # under an addressability fix.
    run = latest_of(polled.runs, wid)
    return Target(run, _dest_for(run, wid), polled, wanted)


class PerRun(NamedTuple):
    """What every command that takes a run id starts from (cassini-2i57.6).

    Built by `_per_run()` alone, once the run's host is resolved and applied,
    so its reader can only read that host. The command reads the worktree
    id, the host and the reader off it, and asks for the run through it:
    `target()` for the commands that report on a run, `completed_run_id()`
    for the ones that scope a Docker query by run id. Either way a prefix
    that names two runs is refused the one way (`_refused`, exit 2).
    """

    id_: str | None
    """The canonical wid:run_id for a bare recorded id, else the caller's wid/composite/None."""
    wid: str
    host: RunHost
    observer: daemon.Observer
    """This invocation's one reader (cassini-ry7g.3), built after the host was applied."""

    @property
    def run_id(self) -> str | None:
        """The named run, else the recorded run whose host this command reads."""
        return requested_run_id(self.id_) or self.host.run_id

    def target(self) -> Target:
        """`resolve_target()` over this command's one reader."""
        try:
            if self.host.run_id is None:
                return resolve_target(self.observer, self.id_, self.wid)
            return resolve_target(self.observer, self.id_, self.wid, recorded_run_id=self.host.run_id)
        except model.AmbiguousRunKey as exc:
            raise _refused(exc) from None

    def completed_run_id(self) -> str | None:
        """The caller's run id completed against one poll of this host
        (`_completed_run_id()`), or None for a bare wid, which asks nothing
        more of the box. Not tolerant: an unreadable box raises here as the
        poll does."""
        if requested_run_id(self.id_) is None:
            return None
        try:
            return _completed_run_id(self.id_, self.wid, state.list_runs(self.observer).runs)
        except model.AmbiguousRunKey as exc:
            raise _refused(exc) from None


def _preparation_for(id_: str | None) -> fleet_service.PreparationResult | None:
    """Resolve a completed preparation without substituting a different request."""
    if not id_:
        wid = worktree_id(repo.repo_root())
        prepared = fleet_service.preparation_result(wid=wid)
        launches = launchstamp.full_runs(wid)
        if prepared is not None and launches and prepared.started_at < launches[0].launched_at:
            return None
        return prepared
    key = model.RunKey.parse(id_)
    asked = key.run_id or id_
    prepared = fleet_service.preparation_result(asked, wid=key.wid if key.run_id else None)
    if key.run_id:
        record = launchstamp.complete(key.wid, asked)
        recorded = model.RunKey(key.wid, record.run_id) if record is not None else None
    else:
        recorded = launchstamp.find(asked)
    if prepared is None:
        if key.run_id or recorded is not None:
            return None
        prepared = fleet_service.preparation_result(wid=id_)
        records = launchstamp.full_runs(id_)
        if prepared is not None and records and prepared.started_at < records[0].launched_at:
            return None
        return prepared
    if recorded is not None and recorded.run_id != prepared.run_id:
        if recorded.run_id == asked:
            return None
        if prepared.run_id != asked:
            raise model.AmbiguousRunKey(
                model.RunKey("recorded or prepared worktrees", asked),
                [str(recorded), str(model.RunKey(prepared.wid, prepared.run_id))],
            )
    if recorded is not None and recorded.run_id == prepared.run_id:
        return None  # The supervisor's own launch record is authoritative.
    return prepared


def _per_run(id_: str | None) -> PerRun:
    """The one preamble of every command that takes a run id (cassini-2i57.6).

    In order: the worktree id the caller named (`resolve_wid()`), else this
    worktree's; the machine its run is on (`resolve_run_host()`), a prefix two
    recorded runs share refused before any machine is read; that machine
    applied (`_pin_host()`), and who chose it said once; and only then this
    invocation's one reader, so nothing reads a host before the run's host is
    chosen. The six commands used to route themselves, a prefix was routed
    uncompleted, and the next command had only to forget the call.
    tests/test_guards_per_run_commands_read_the_launched_host.py holds every
    command that takes a run id to calling this and to resolving nothing of
    its own.
    """
    try:
        prepared = _preparation_for(id_)
        if prepared is not None and prepared.actual_run_id is not None:
            id_ = str(model.RunKey(prepared.wid, prepared.actual_run_id))
        if id_ and ":" not in id_:
            recorded = launchstamp.find(id_)
            if recorded is not None:
                id_ = str(recorded)
        wid = resolve_wid(id_) or worktree_id(repo.repo_root())
        run_host = resolve_run_host(wid, id_)
        if (
            prepared is not None
            and prepared.actual_run_id is not None
            and prepared.host
            and runtime.host_source() != runtime.HOST_ENV
            and fleet_service.configured()
            and launchstamp.complete(prepared.wid, prepared.actual_run_id) is None
        ):
            origin = f"where preparation {prepared.run_id} handed off, recorded on this machine"
            run_host = RunHost(
                prepared.host,
                prepared.actual_run_id,
                origin,
                (f"fleet  : reading {_host_phrase(prepared.host, origin)}",),
            )
    except model.AmbiguousRunKey as exc:
        raise _refused(exc) from None
    if run_host.origin is not None:
        _pin_host(run_host.alias, run_host.origin)
    for line in run_host.said:
        note(line, DIM)
    return PerRun(id_, wid, run_host, daemon.observer())  # noqa: TID251


def _note_other_runs(wid: str, run, id_: str | None, polled) -> None:
    """Say when this worktree holds a run the answer is NOT about.

    A bare wid picks by latest_of and then reports as if that were the only run
    of the worktree. Both records genuinely exist -- a full run and a slice write
    under different roots and neither overwrites the other -- so the caller was
    not shown a stale answer, they were shown a DIFFERENT run's answer with
    nothing saying so (cassini-j7dn).

    Disclosure, not re-selection. Which run a bare wid picks is deliberate
    (cassini-zn0: a live full run outranks a live slice) and is tested; changing
    it here would trade one silent choice for another. What changes is that the
    alternative stops being invisible and the caller is told how to name it.

    Silent when the caller already named a run, and silent when there is only
    one -- an ordinary `cassini status` on an ordinary worktree is unchanged.

    Takes the poll it reads rather than fetching its own. The first version
    called state.list_runs() here, which made a bare-wid `status` poll the box
    TWICE per invocation where it had always polled once -- and resolve_target
    had the answer in hand already. Nothing in the fast batch could see it
    (everything there is mocked), which is how it passed three gates. This
    project has already lost a monitor to round-trip chattiness ("single source
    of truth is not single query"), and re-introducing a smaller version of it
    inside a fix whose whole premise is that one poll answers one question was
    not a tradeoff, it was a defect.
    """
    if requested_run_id(id_) or run is None:
        return
    if polled is None:
        return
    for other in [r for r in addressable_runs(polled.runs, wid) if r.run_id != run.run_id]:
        note(
            f"also   : this worktree also has {other.run_id} under {other.workdir} — "
            f"reporting on {run.run_id}; ask about the other with {model.RunKey(wid, other.run_id)}",
            WARN,
        )


def _warn_if_this_is_not_the_host_it_launched_on(wid: str, run_id: str | None = None) -> None:
    """Say so when this reading is of a box this worktree never launched on.

    Provenance (`host_phrase()`) answers "where did this host come from" at
    the moment of the reading. This answers the other half, which no single
    reading can: "is that the same box the work actually went to". A `cassini
    run` on one box followed by a `cassini status` whose environment resolved
    a different one produces, without this, a completely ordinary-looking
    report about a box that has never heard of the run — cassini-dche's own
    shape, and cassini-ihks's from the other end.

    `run_id`, when the caller named a run this machine recorded as a full run,
    is the launch to compare with (cassini-9rx5.35): an older run of the
    worktree read on its own machine is the right box, whatever launched
    since. Otherwise the last launch of either kind, a slice included. A
    prefix the box could not complete (the run is gone from the poll and no
    root's record names it) is completed against the launch record
    (`launchstamp.complete()`, cassini-2i57.6): looked up as typed, it found no
    record and warned about the machine the named run did launch on.

    Silent unless they genuinely differ, and silent when this machine has no
    record at all. A warning that fires on every healthy read is one nobody
    reads when it finally means something — the same restraint
    `warn_if_a_full_run_is_in_flight()` below already exercises, and the same
    reason `start_run_cmd`'s slot-cap default was raised rather than left to
    warn on every run.
    """
    try:
        named = launchstamp.complete(wid, run_id) if run_id else None
    except model.AmbiguousRunKey:
        # Two recorded runs begin with it, so neither is the launch to compare with.
        named = None
    if named is not None:
        if named.host != host():
            note(
                f"⚠ HOST CHANGED: run {named.run_id} launched against '{named.host}', but this reading is "
                f"of {host_phrase()} — that run will not appear here.",
                WARN,
            )
        return
    launched = launchstamp.last_host(wid)
    if launched is None or launched == host():
        return
    note(
        f"⚠ HOST CHANGED: this worktree last launched against '{launched}', but this reading is "
        f"of {host_phrase()} — a run launched on the other box will not appear here.",
        WARN,
    )


def warn_if_a_full_run_is_in_flight(observer: daemon.Observer, wid: str) -> None:
    """Say so when a slice is starting beside a detached full run (cassini-zn0).

    A slice and a full run from one worktree share a cassini.wid, because the
    id is a pure function of the worktree PATH. `latest_of` now keeps the full
    run from being displaced in the bookkeeping, so this is no longer a
    corruption — but it is still a surprise, and the reported incident's worst
    property was silence: the collision produced NO output at the moment it
    happened, and only surfaced half an hour later as an unreadable status.

    A WARNING and not a refusal. The box is provisioned for five concurrent
    runs and a subagent slicing while an orchestrator holds a baseline is
    ordinary work, not an error; what was missing was anyone saying it out
    loud. It also names what still overlaps.

    Built on latest_run, not a second liveness query: one definition of "this
    worktree's run" is the whole point of the fix this belongs to. It never
    raises — a slice must not fail to start because a warning could not be
    computed.
    """
    run, polled = latest_run_or_unknown(observer, wid)
    if not polled:
        # Silence here is the failure mode this warning exists to prevent, so an
        # unreadable box says so instead of reading as "nothing in flight".
        note("    note     : could not check whether a full run is in flight (box unreachable).", WARN)
        return
    if run is None or run.kind is not labels.Kind.RUN or not run.is_running:
        return
    # The run's shown key, which `cassini status`/`kill` resolve (cassini-c7vj).
    note(
        f"    note     : a full `cassini run` is in flight for this worktree ({model.RunKey(wid, run.run_id).shown}).",
        WARN,
    )
    note("               it keeps its own results; this slice does not disturb them.", DIM)
    note(f"               `cassini kill {wid}` stops only the reported run;", DIM)
    note(f"               `cassini kill {wid} --all` stops BOTH.", DIM)


def _note_source_disagreement(
    observer: daemon.Observer, wid: str, *, live: bool, manifest_, this_run_id: str | None, archived: bool = False
) -> None:
    """Say so when cassini's two answers about one worktree contradict each other.

    `cassini status` and `cassini run`'s in-flight guard read genuinely
    different sources, and they could disagree in complete silence; cassini-8h1q
    is what closed that. The mechanism is visible on ONE line of `reconcile()`:

        live = run.is_running if run is not None else state.is_live(observer, wid)

    The primary branch asks about ONE run; the fallback asks about the WHOLE
    worktree. `cassini run`'s guard (`state.is_live(..., kind=RUN)`) only ever
    asks the second. So which question `cassini status` answered depends on
    whether its poll happened to resolve a run, and only one of the two is the
    question the next command will ask.

    DETECTION, not unification -- merging the two code paths is deliberately out
    of this ticket's scope. What must not survive is the silence.

    Two directions, and each is reported by naming the COMMAND that will
    contradict this one: the operator's next action depends on knowing which
    command disagrees, not on which internal function does.

      NOT LIVE, worktree live   this run finished, but a run of this worktree is
                                still up -- so `cassini run` is about to refuse
                                while `cassini status` says the tree is clear.
                                The operationally sharp case, and the one costing
                                a query (only on this branch, where it can find
                                something; the live branch answers for free).

      LIVE, own manifest exists  a manifest is written only at COMPLETION, so one
                                bearing the very run_id the poll calls running is
                                a direct contradiction about that single run.

    Silent for every ordinary state, by construction: a finished run on a quiet
    worktree, a live run with no manifest yet, and a live run beside a PREVIOUS
    run's manifest (reconcile()'s own documented normal case -- `dest` is
    worktree-scoped, so it holds whatever finished last there). A warning that
    fired on those would be one nobody reads when it finally means something.

    The cross-check reaches the daemon and can fail. It degrades to saying
    nothing rather than crashing a status read or claiming an agreement it could
    not verify: absence of evidence is not evidence of absence, the rule this
    module applies at every other poll boundary.
    """
    # An immutable archive has no current daemon reading to cross-check.
    if archived:
        return
    if not live:
        try:
            worktree_live = state.is_live(observer, wid)
        except Exception:
            # Could not get the second opinion. Not a disagreement, and not an
            # agreement either -- `state  : unknown` above already owns the
            # "could not reach the daemon" report for this command.
            return
        if worktree_live:
            note(
                f"⚠ SOURCES DISAGREE: this run reads as finished, but the daemon still reports a "
                f"run in flight for {wid}. `cassini status` answers about ONE run; `cassini run`'s "
                f"in-flight guard asks about the whole worktree — so `cassini run` will refuse to "
                f"launch here. Inspect with `cassini stats`, and `cassini kill {wid}` what is "
                f"actually still up.",
                WARN,
            )
        return
    if manifest_ is not None and this_run_id and manifest_.run_id == this_run_id:
        note(
            f"⚠ SOURCES DISAGREE: the daemon reports run {this_run_id} as RUNNING, but a completion "
            f"manifest for that same run already exists on the box (exit={manifest_.exit_code}). A "
            f"manifest is only written when a run ends, so one of the two readings is stale — treat "
            f"the exit code below as unproven until `cassini stats` agrees.",
            WARN,
        )


def _note_poll_health(observer: daemon.Observer, wid: str, run, polled=None) -> None:
    """The POLL's own verdict, printed beside the run's.

    Reachability and census completeness are facts about the READING, not about
    any run, so they have no home on RunState and reached no text surface at
    all: the completeness check ran on every poll and reported only to stderr,
    which `--once | jq` discards and an alt-screen TUI paints over. A consumer
    could act on a reading the parser already knew was inconsistent -- exactly
    the "wrong read silently trusted" pattern this epic closes (cassini-9kw).

    Cheap: the poll already happened. This asks the object, not the box.

    It did NOT used to. This said "the poll already happened" while calling
    state.list_runs() itself, so the sentence was aspirational and `status` paid
    for two round trips where it reported one reading -- and, worse, the two
    could disagree, which is precisely the split this function exists to report
    on. `polled` is now threaded from resolve_target's single poll; the fallback
    remains only for callers that have no reading to hand.

    cassini-lzgr/AR-05: the entire body used to sit inside one
    `contextlib.suppress(Exception)`, and this function's ENTIRE job is
    printing the three warnings below -- any raise anywhere in the body
    (including a bug in this function's own local logic, not just the
    fallback poll) silently removed all three, and `status` went on to print
    an otherwise normal, confident report with nothing telling the reader an
    honesty check never ran. The only call here that can fail for an
    ENVIRONMENTAL reason is the fallback `state.list_runs()`; everything
    after it reads an object already in hand and must never be silenced the
    same way.
    """
    if run is None:
        return
    if polled is not None:
        status = polled
    else:
        try:
            status = state.list_runs(observer)
        except Exception:
            note("poll   : could not check poll health (box unreachable)", WARN)
            return
    # Declared ambiguity, said HERE and not only on the dashboard. When
    # state._group cannot confidently attribute a work container it gives it
    # its own `wid:orphan-<cid>` row rather than guessing an owner -- an
    # honest answer that `cassini top` shows (top.py:383) and that
    # `cassini status` used to filter away entirely, because latest_of keeps
    # exactly one row and an orphan is not the one it keeps. A run the
    # grouping was careful to flag as unowned must not become invisible in
    # the command the primer tells agents to poll.
    #
    # `r.orphaned and r.is_running`, not bare `r.orphaned` (cassini-gens):
    # cassini-kloa widened `orphaned` to ALSO cover a FAILED run whose own
    # containers are exited but still on the box -- true, but no longer
    # running. The warning below says "work is RUNNING with no supervisor
    # owning it", which is only correct for the original, narrower shape
    # (work actually running, no live supervisor); printing it for a dead
    # run's leftover containers would say something false about a run
    # that is not running at all.
    orphans = [k for k, r in status.runs.items() if r.wid == wid and r.orphaned and r.is_running]
    if orphans:
        note("warning: work is running with no supervisor owning it", WARN)
        note(f"         unattributed: {', '.join(sorted(orphans))}", DIM)
    if status.poll_complete is model.Reading.NO:
        note(
            f"poll   : INCOMPLETE — parsed {len(status.runs)} runs from a box whose census counted "
            f"{status.container_census} containers; a run among the missing is invisible here",
            WARN,
        )
    elif status.poll_complete is model.Reading.UNKNOWN:
        note("poll   : completeness unknown — this reading carried no container census", DIM)
    if status.reachable is model.Reading.NO:
        note("daemon : UNREACHABLE — this reading is not a statement about the box", WARN)


class ReconcileState(str, enum.Enum):
    """What phase reconcile() found the run in -- SEPARATE from `exit_code`
    (cassini-l9mi), never fused into one string. Lowercase throughout, so a
    consumer never needs a second casing rule for the terminal state."""

    RUNNING = "running"
    FINISHED = "finished"
    UNKNOWN = "unknown"
    # cassini-98i4: this run's box directory was reused by a LATER launch of
    # the same worktree, which overwrote the single per-worktree manifest slot
    # -- and the displaced run's own record was preserved as that happened
    # (manifest.write()'s own preservation step), so there is a real account to
    # give: who displaced it, when, and what it had itself concluded.
    #
    # Its own value rather than folded into UNKNOWN, which is where this used
    # to land: UNKNOWN means "this reading is not a statement about the box",
    # and every caller correctly treats it as "ask again later". A displaced
    # run will never be anything else no matter how often it is asked, and the
    # answer is not absence of information -- it is a different, knowable
    # event. Additive: the three values above keep their spellings and their
    # meanings, and a consumer written against them still works.
    #
    # Deliberately NOT reached by `status`'s exit-code narrowing (which stays
    # scoped to FINISHED): the recovered exit code is what the run SAID, never
    # something this process attributed against suite reports, so it must not
    # become a process exit code that a caller reads as a graded verdict.
    DISPLACED = "displaced"
    # cassini-9rx5.22: the fleet server the run went to was taken back by its
    # provider (a spot interruption, fleet_service.reclaimed), with the run on
    # it. A known, final event, not "ask again later", and not a test
    # failure: nothing was graded, and `outcome` stays None. Additive, like
    # DISPLACED, and outside `status`'s exit-code narrowing for the same reason.
    RECLAIMED = "reclaimed"


class Outcome(str, enum.Enum):
    """What the finished run's own numbers say happened -- built from the
    SAME exit_code_matches_suites()/executed-count logic reconcile() already
    computed for its prose `cause` lines (cassini-n2kh), never re-derived.

    `PROVISIONING_FAILED` is the one value n2kh's own report is about: a run
    that never executed a test at all must not read the same as `FAILED`,
    which both used to surface as a bare `exit=1` with nothing distinguishing
    them beyond a discarded prose sentence."""

    PASSED = "passed"
    FAILED = "failed"
    PROVISIONING_FAILED = "provisioning_failed"
    # The exit code cannot be trusted as a test verdict: it disagrees with
    # suite totals or names a kill signal, even if some suites already failed.
    # Distinct from FAILED and PROVISIONING_FAILED: real tests did run.
    INDETERMINATE = "indeterminate"
    # cassini-5lzl. Everything that DID run is green, and something the repo's
    # own gate contains is not accounted for -- a suite its runner declared
    # that produced no report, or a non-suite gate step (a security audit)
    # whose outcome this run's evidence never states.
    #
    # Its own value rather than folded into any of the four above, because
    # each of those says something this cannot: PASSED is the false green the
    # ticket exists to end, FAILED claims a test failed when none did,
    # PROVISIONING_FAILED claims nothing ran when most of it did, and
    # INDETERMINATE claims the exit code and the suite numbers DISAGREE -- but
    # here they agree perfectly, and are both answering a smaller question
    # than the caller asked.
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    """The one structured record reconcile() builds (cassini-zoq2) -- the
    machine-readable counterpart to everything it used to only say in prose.
    Every note() line reconcile() prints is a RENDERING of this record's own
    fields, never an independently computed string, so prose and `--json`
    (status/fetch) can never drift apart -- that drift is exactly what
    cassini-l9mi reported (state and exit code fused into one inconsistently
    cased string, unparseable without two rules).

    `outcome` is None exactly when there is no verdict to give yet (RUNNING)
    or at all (UNKNOWN) -- never a guessed PASSED/FAILED standing in for "not
    known".

    `cause`/`reports` (cassini-sk6l's reconcile()/status()/fetch() prose
    half, folded in here): the same diagnostic detail reconcile()'s own
    `cause`/`reports` note() lines already say, carried as typed fields so a
    caller reading --json gets more than the one line a human would have
    read on stderr.

    `stale_forensics` (cassini-z2gd, additive like the fields manifest.py
    grows one at a time): stale_report_forensics()'s own raw account of the
    stale_report_note() comparison — both raw timestamps compared, the
    delta, which comparison path ran — so a future recurrence of that
    ticket's false-STALE symptom has something to diagnose from besides
    another round of live ssh archaeology. None whenever there was nothing
    forensically interesting to record, same tri-state discipline as every
    other Optional field here; every existing ReconcileReport(...) call site
    keeps working unchanged because this one defaults."""

    wid: str
    run_id: str | None
    state: ReconcileState
    exit_code: int | None
    outcome: Outcome | None
    cause: str | None
    reports: str | None
    stale_forensics: str | None = None

    def as_dict(self) -> dict:
        return {
            "wid": self.wid,
            "run_id": self.run_id,
            "state": self.state.value,
            "exit_code": self.exit_code,
            "outcome": self.outcome.value if self.outcome is not None else None,
            "cause": self.cause,
            "reports": self.reports,
            "stale_forensics": self.stale_forensics,
        }


def record_kind_of(m, dest: str) -> labels.Kind | None:
    """Which KIND of invocation wrote the record `m` -- a full run or a
    `cassini test` slice -- or None when nothing here can justify an answer.

    THE STATED FACT WINS. `manifest.kind` (cassini-ihks) is supervisor.run()'s
    own statement about itself, written by the process that knew, and it is
    consulted first and alone whenever it is present.

    The `dest` fallback exists for records written BEFORE that field did, and
    it is an inference, so it is deliberately the weaker half: a full run's
    workdir and a slice's live under structurally DIFFERENT box roots
    (`model.run_root()` vs `model.SLICE_ROOT`), which is already this
    codebase's own live-side answer to the same question -- the one
    `model.kind_from_workdir()` gives a container attributed by workdir. It is
    here rather than left to return None because the client upgrades
    independently of the box's supervisor image, so "the record is silent"
    describes a window measured in days, and the incident this ticket exists
    for sits inside it.

    None when the record says nothing AND `dest` is under neither root: no
    third guess is made. Every caller must treat None as "unknown", never as
    "therefore a full run" -- assuming a kind is the bug.
    """
    stated = getattr(m, "kind", None)
    if stated:
        try:
            return labels.Kind(stated)
        except ValueError:
            # manifest._parse_kind() already refuses an unrecognised value, so
            # this can only be reached by a caller passing a hand-built record.
            # Unknown is the honest answer; a guess is not.
            return None
    return model.kind_from_workdir(dest)


def exit_code_for_report(report: ReconcileReport, rc: int) -> int:
    """The exit code `cassini run` (non-detached) actually raises.

    `rc` is the box's own raw exit code -- reused UNCHANGED unless
    reconcile()'s own diagnosis says it is not a statement about the tests at
    all. cassini-n2kh's own report: a provisioning failure and a genuine test
    failure both surfaced as `exit=1`, so a caller keying on the process exit
    code alone (CI, a wrapper script, an agent) could not tell them apart —
    reconcile() already knew the difference, it just never fed back into the
    one signal such a caller reads.

    Remaps exactly three shapes to exit=2 -- reusing this project's own
    existing convention for "not a real test verdict" (test()'s own Unobserved
    branch, run()'s own "could not tell whether a run is already in flight"
    branch both already raise 2 for the same reason) rather than inventing a
    new number:

      * PROVISIONING_FAILED, whatever `rc` was (cassini-n2kh).
      * UNKNOWN with `rc == 0` (cassini-armt) -- a run that finished with
        nothing attributable graded nothing, and 0 is the one code a caller
        reads as "the suite passed".
      * INCOMPLETE with `rc == 0` (cassini-5lzl) -- a run that graded only
        PART of the repo's own gate, for the same reason: whatever ran passed,
        and 0 would state something larger than what was checked.

    FAILED/PASSED/INDETERMINATE, and UNKNOWN/INCOMPLETE with a nonzero `rc`,
    all keep the box's own code -- this narrows the cases that previously
    lied, it does not reinterpret every exit code reconcile() can produce a
    cause for.

    RECLAIMED (cassini-2i57.30) is not a verdict at all, whatever `rc` was,
    and exits 75, fleet/exits.py's RETRY, as a follow that lost a reclaimed
    machine already does (`_exit_if_reclaimed`).
    """
    if report.state is ReconcileState.RECLAIMED:
        # cassini-2i57.30: its machine's reclaim watcher killed the run's
        # supervisor inside the provider's notice, so `rc` is the kill's 137,
        # no statement about the tests. fleet/exits.py's RETRY: run it again.
        return fleet_exits.RETRY
    if report.outcome is Outcome.PROVISIONING_FAILED:
        return 2
    if report.outcome is Outcome.INCOMPLETE and rc == 0:
        # cassini-5lzl, and the same narrowing rule the two remaps around it
        # follow. A run that performed less than the repo's own gate came back
        # 0 -- the one code every caller (CI, a wrapper script, an agent)
        # reads as "the suite passed" -- while a suite the runner declared was
        # never graded, or a declared gate step's outcome was never observed.
        # That is the reported bug in its most consequential form: an agent
        # reporting "full gate green" is reporting less than it believes, with
        # nothing in the exit code to say so.
        #
        # 2, this project's existing "not a real test verdict" code, rather
        # than 1: the tests that DID run are not what went wrong, and reading
        # this as a test failure would send a reader looking in the wrong
        # place. A nonzero `rc` is left untouched -- it already tells its
        # caller "not a pass" and carries information of its own.
        return 2
    if report.outcome is Outcome.UNKNOWN and rc == 0:
        # cassini-armt's own backstop, and the narrowest form of it. A full
        # run whose reports could not be attributed AT ALL graded nothing, and
        # a run that graded nothing must never hand a caller the one code that
        # means "the suite passed" -- which is exactly what the reported run
        # did on one of its three launches.
        #
        # Keyed on Outcome.UNKNOWN precisely because reconcile() sets it in
        # ONE place: the `not totals` branch, i.e. finished, and nothing
        # attributable. Every other UNKNOWN path through reconcile() (daemon
        # unreachable, no manifest, run-id mismatch) returns `outcome=None`
        # instead, so none of them reach this line.
        #
        # `rc == 0` keeps this to the one case that lied. A nonzero code from
        # an unattributable run already tells its caller "not a pass" and
        # carries information of its own, so it survives untouched -- the same
        # narrowing rule the PROVISIONING_FAILED remap above follows.
        #
        # This does NOT reclassify the outcome, and deliberately so: "could
        # not determine" remains the honest prose, because reports that are
        # merely unreadable are genuinely different from a run that produced
        # none. Only the exit code stops lying (2 = "not a real test verdict",
        # this project's existing convention).
        return 2
    return rc


def reconcile_and_grade(
    observer: daemon.Observer, wid: str, dest: str, rc: int, *, own_run_id: str | None = None
) -> int:
    """The tail `cassini run` and `cassini test` share: find the run, reconcile
    it, and turn the box's raw exit code into the one this process raises.

    ONE helper because `run` and `test` are documented (launch.launch(),
    cassini-59s.1) as differing ONLY in the command they hand the launcher --
    and this is where that stopped being true. `run` ended with
    resolve-the-run -> reconcile() -> exit_code_for_report(); `test` ended with
    `typer.Exit(rc)`, and since reconcile() is the only thing in this module
    that pulls artifacts client-side, a slice handed its caller nothing at all
    (cassini-c5h1). A second hand-copied tail would drift again the next time
    only one of them got fixed, exactly as `status`/`fetch` did (cassini-ngwr).

    `own_run_id` is the identity the CALLER launched under
    (`lifecycle.Launched.run_id`), and it is why this takes a parameter rather
    than always asking `latest_run_or_unknown`. `latest_of()` deliberately
    prefers a LIVE full run over anything else in the worktree (cassini-zn0),
    so a slice finishing beside an in-flight full run -- the ordinary case,
    since the primer tells agents to slice while a baseline runs -- would
    otherwise reconcile and pull the FULL run's workdir under the slice's own
    banner. Passing it also scopes reconcile()'s manifest check to this run
    (`requested_run_id`), so a record belonging to a different invocation is
    refused rather than reported as this one's.

    None is a real answer, and `run`'s ATTACH path is why: it attached to a run
    someone else launched and holds no id of its own, so recency is the only
    question it can ask. That path keeps the reading it always had.
    """
    if own_run_id:
        # Tolerant like latest_run_or_unknown, and for the same reason: a box
        # that cannot be polled must not turn a finished run into a traceback.
        # reconcile() below prints the honest "could not reach the daemon"
        # line, and `requested_run_id` still names the run for the manifest
        # check even when the poll itself came back with nothing.
        try:
            run_state = run_by_id(state.list_runs(observer).runs, wid, own_run_id)
        except Exception:
            run_state = None
    else:
        run_state, _polled = latest_run_or_unknown(observer, wid)
    report = reconcile(
        observer,
        wid,
        dest,
        started=(run_state.supervisor.started_at if run_state and run_state.supervisor else None),
        run=run_state,
        requested_run_id=own_run_id,
    )
    # cassini-n2kh: `rc` alone cannot tell a provisioning failure from a real
    # test failure -- both were exit=1. reconcile()'s own diagnosis, now
    # structured, already knows the difference; exit_code_for_report() is the
    # one place that feeds it back into the ONE signal a caller reading only
    # the process exit code (CI, a wrapper, an agent) has.
    return exit_code_for_report(report, rc)


def _surviving_log_excerpt(dest: str, name: str) -> str | None:
    """The TAIL of `dest/name` on the box, or None when there is nothing to
    read.

    EVIDENCE, and every caller must present it as evidence. The design for
    cassini-3jj6 explicitly rejects the neighbouring idea -- parsing this text
    for a pytest summary and reporting the numbers as the run's totals -- and
    the rejection is the whole point: that log's format belongs to the TARGET
    repo's own runner, not to cassini, so scraped totals would be
    unverifiable and would flow downstream as if something had graded them.
    A labelled excerpt says exactly as much as it knows.

    Never raises: this is reached only on paths that are already reporting
    that they could not attribute a run, and a box that cannot be read there
    is one more absence, not a new failure.
    """
    try:
        raw = _read_persisted_log(dest, name)
    except Exception:
        return None
    tail = "\n".join(raw.decode("utf-8", "replace").splitlines()[-supervisor.FAILURE_EXCERPT_LINES :]).strip()
    if not tail:
        return None
    return supervisor.truncate_keeping_end(tail, supervisor.FAILURE_EXCERPT_CHARS)


def _mismatch_account(wid: str, dest: str, exc: manifest.ManifestRunMismatch) -> ReconcileReport:
    """What `cassini status <id>` can honestly say when the box's manifest
    belongs to a DIFFERENT run than the one being asked about.

    The refusal that produces this is right and stays (cassini-63e): the other
    run's exit code and suite totals are not this run's and are never
    reported. What used to be missing is everything AFTER the refusal -- the
    message named the other run and stopped, leaving a caller with no account
    of what happened to theirs. Three genuinely different situations reach
    here, and each has a different best true answer:

    1. The displaced run's own record was PRESERVED as it was overwritten
       (manifest.write()'s preservation step, cassini-98i4 leg A). Then this
       is a DISPLACEMENT, with a displacer, a time, and the run's own last
       verdict -- all read off the preserved record rather than inferred.
    2. No preserved record, but the run's OWN log survives at `dest`. That is
       the reboot shape (cassini-3jj6): the supervisor was killed before it
       wrote anything, so the slot still holds a PREDECESSOR's manifest.
       UNKNOWN is still the honest state -- nothing here is a graded verdict
       -- but the path and tail of the run's own log turn "nothing survives"
       into "here is where its output is".
    3. Neither. Still UNKNOWN, and still better than the original message: the
       MECHANISM is nameable (a later launch reused this worktree's box
       directory) even when nothing of this run survives to describe.

    The state and the cause are built together, here, so the prose line
    reconcile() prints and the `--json` record can never describe different
    situations (cassini-l9mi/zoq2's Core Invariant).
    """
    lost_id = exc.expected_run_id
    mismatch = (
        f"the box's manifest belongs to a different run ({exc.found_run_id}), not this one ({lost_id}); "
        f"its exit code and suite totals are not this run's and are not being reported"
    )

    preserved = remote_displaced_manifest(dest, lost_id)
    if preserved is not None:
        verdict = [f"exit={preserved.exit_code}"]
        if preserved.suites:
            verdict.append(f"suites={', '.join(preserved.suites)}")
        if preserved.executed is not None:
            verdict.append(f"executed={preserved.executed}")
        if preserved.provisioning_error:
            verdict.append(f"recorded exception: {preserved.provisioning_error}")
        cause = (
            f"{mismatch}. This run was DISPLACED: a later launch of this worktree "
            f"(run {preserved.displaced_by or exc.found_run_id}) reused its box directory and "
            f"overwrote its manifest at {preserved.displaced_at or 'an unrecorded time'}. Its own "
            f"record was preserved first, and said: {'; '.join(verdict)}."
        )
        if preserved.failure_excerpt:
            cause = f"{cause} Its own last output:\n{preserved.failure_excerpt}"
        return ReconcileReport(
            wid=wid,
            run_id=lost_id,
            state=ReconcileState.DISPLACED,
            # The run's OWN recorded code, recovered -- never a code this
            # process derived. `outcome` stays None deliberately: nothing
            # attributed this run's suite reports (they are on the box under a
            # directory a later run has since reused), so there is no graded
            # verdict to name, and PASSED off a bare recovered 0 would be the
            # false green this package exists to prevent.
            exit_code=preserved.exit_code,
            outcome=None,
            cause=cause,
            reports=None,
        )

    excerpt = _surviving_log_excerpt(dest, supervisor.supervisor_log_name(lost_id))
    if excerpt is not None:
        cause = (
            f"{mismatch}. This run's supervisor died without writing a manifest of its own -- a host "
            f"reboot or a kill does exactly this -- so the record above is a PREDECESSOR's, left "
            f"standing. This run's own log survives at "
            f"{dest}/{supervisor.supervisor_log_name(lost_id)}. LOG EXCERPT (its last lines, evidence "
            f"only -- these are not graded totals and no suite was attributed):\n{excerpt}"
        )
    else:
        cause = (
            f"{mismatch}. This worktree's box directory was reused by a later launch "
            f"(run {exc.found_run_id}), and no record of this run survives there -- neither a "
            f"preserved manifest nor its own supervisor log."
        )
    return ReconcileReport(
        wid=wid,
        run_id=lost_id,
        state=ReconcileState.UNKNOWN,
        # No exit code, on both branches. A number read out of log text would
        # be a scraped claim wearing a graded verdict's field.
        exit_code=None,
        outcome=None,
        cause=cause,
        reports=None,
    )


def _unrecorded_start_account(wid: str, dest: str, *, m, asked_run_id: str | None) -> ReconcileReport | None:
    """What `cassini status` can say about a run that STARTED and left no
    record (cassini-cuhw), or None when the run-started marker says nothing
    about the run being asked about.

    Reached only on the not-live path. The marker speaks when, and only when:

    - it names the run asked about (`asked_run_id`), or, for a bare `cassini
      status <wid>` with no identity in hand, it names a run at all -- the
      newest run to START in this workdir, by the marker's own run id;
    - no record carries that run id: `m` (manifest.json) belongs to another
      run or is absent, and no preserved displaced copy exists for it. A run
      whose record was displaced did write one, so it did not die (two runs of
      one workdir can finish out of order).

    Every test is a run-id comparison, never the marker's existence or age
    (bd memory cassini-shared-directory-no-ownership-marker). A manifest whose
    own run id is empty (written before that field existed) cannot be compared,
    so no claim is made.

    UNKNOWN, with no exit code and no outcome: nothing graded this run, and
    "its supervisor is gone" is the daemon's answer, which a degraded poll can
    get wrong (`_note_poll_health()` says so on the same output when it does).
    """
    marker = remote_run_started(dest)
    if marker is None or marker.wid != wid:
        return None
    subject = asked_run_id or marker.run_id
    if marker.run_id != subject:
        return None
    recorded = getattr(m, "run_id", None) if m is not None else None
    if m is not None and (not recorded or recorded == subject):
        return None
    if remote_displaced_manifest(dest, subject) is not None:
        return None

    cause = (
        f"run {subject} started at {marker.started_at} (its own run-started marker says so), and the "
        f"daemon reports no supervisor running for it, yet no record of how it ended exists: its "
        f"supervisor died before it wrote one. A supervisor killed mid-run does exactly this (the "
        f"reaper removing it at its TTL, an OOM, a host reboot). Its suite reports are lost to "
        f"cassini: only that record would have named which of them are this run's own, so none is "
        f"reported and no exit code is known."
    )
    if m is not None:
        cause = (
            f"{cause} The record on the box belongs to an earlier run ({recorded}); its exit code and "
            f"suite totals are not this run's and are not being reported."
        )
    if marker.kind == labels.Kind.TEST.value:
        report = lifecycle.slice_report_name(subject)
        cause = (
            f"{cause} A slice grades through its own junit report, which pytest writes only when the "
            f"session finishes; if its tests container got that far, the report is at {dest}/{report}."
        )
    else:
        log_name = supervisor.supervisor_log_name(subject)
        excerpt = _surviving_log_excerpt(dest, log_name)
        where = (
            f"Its own log survives at {dest}/{log_name}. LOG EXCERPT (its last lines, evidence only -- "
            f"these are not graded totals and no suite was attributed):\n{excerpt}"
            if excerpt is not None
            else f"Its own log would be at {dest}/{log_name}, and nothing is there."
        )
        cause = f"{cause} Anything its runner wrote under {dest}/test-results/ is not attributed to it. {where}"
    return ReconcileReport(
        wid=wid,
        run_id=subject,
        state=ReconcileState.UNKNOWN,
        exit_code=None,
        outcome=None,
        cause=cause,
        reports=None,
    )


def reconcile(
    observer: daemon.Observer,
    wid: str,
    dest: str,
    started=None,
    run=None,
    requested_run_id: str | None = None,
    polled=None,
    archived: fleet_service.ArchivedRun | None = None,
) -> ReconcileReport:
    """The idempotent primitive both `status` and `fetch` are built from.

    Authoritative on the box's own state — the daemon, then the run's own
    manifest, never a local file — not on whether any local process
    (streamer, viewer) survived. `.sa-run.exit` and `.sa-run.sh` are no
    longer written or read at all (see the comment just below); a stale one
    used to report an earlier run's result as the current one (cassini-03k.16).
    Safe to call any number of times: pull is a plain incremental rsync,
    summarizing just re-reads whatever JSON is on disk after the pull.

    Returns a `ReconcileReport` (cassini-zoq2) -- the structured counterpart
    to everything below that also prints as prose via `note()`. Every
    note()-derived fact below is sourced FROM the same values that end up on
    the returned record, never computed twice.
    """
    # The daemon, then the run's own manifest. Nothing on disk decides anything:
    # the file probe that used to live here was wrong in both directions — a
    # stale .sa-run.exit reported an earlier run's result as the current one
    # (cassini-03k.16), and a supervisor run wrote neither file so a genuinely
    # executing run read as ABSENT. Those files are no longer written at all.
    #
    # Deliberately UNFILTERED (no expected_run_id here) — this `m` also feeds
    # the header cosmetics below while `run` may still be LIVE, and a live
    # run's own manifest has not been written yet, so its dest necessarily
    # holds (at most) a PREVIOUS completed run's manifest. Filtering here
    # would make `m` always None while live, silently blanking the
    # worktree/branch header. The identity check below (not-live path only,
    # cassini-63e's actual bug site) does its own expected_run_id-scoped read.
    m = archived.record if archived is not None else remote_manifest_unchecked(dest)
    # WHICH kind of invocation wrote this record -- derived ONCE, here, and read
    # by everything below that needs it (the base-provenance line, the pull's
    # slice-report leg, the `reports:`/`cause:` rendering). It used to be
    # computed just before the rendering; cassini-c5h1 needs the same answer
    # earlier, and two calls to one pure function over one pair of inputs is
    # exactly the duplicate-oracle shape this module keeps closing.
    record_kind = record_kind_of(m, f"{archived.run_root}/{wid}" if archived is not None else dest)
    header = wid
    if m and (getattr(m, "worktree", None) or getattr(m, "branch", None)):
        header = f"{wid} · {getattr(m, 'worktree', None) or '?'} · {getattr(m, 'branch', None) or '?'}"
    note(header)
    note(f"archive: {archived.source or dest}" if archived is not None else f"remote : {host()}:{dest}")
    # cassini-dche. The address line above is copy-pasteable and stays exactly
    # as it was; the provenance goes on its own line beside it, because
    # cassini-ihks's own Problem 3 was an env-less `cassini status` reporting
    # confidently about the default box while the run being asked after had
    # been launched somewhere else entirely.
    note(f"host   : {host_phrase()}", DIM)
    # cassini-sh0c, the other half of the same address. `dest` above is
    # `<root>/<wid>`, and the root is overridable by REMOTE_TEST_BASE with no
    # provenance anywhere -- the identical shape the host had before
    # cassini-dche. Its own line, beside the host's, for the same reason: the
    # address line stays copy-pasteable.
    #
    # SILENT for a slice (cassini-c5h1), on exactly cassini-sh0c's own reasoning
    # for leaving it off `cassini test`'s banner: a slice's `dest` is under
    # `model.SLICE_ROOT`, which REMOTE_TEST_BASE does not override --
    # `model.run_root()` REFUSES an override equal to SLICE_ROOT outright
    # (cassini-20i0) -- so naming that variable here would be a true-looking
    # sentence about a value that cannot affect the address printed above it.
    # Unknown kind still prints: absence of evidence about the record is not
    # evidence the address came from somewhere else.
    if record_kind is not labels.Kind.TEST:
        note(f"base   : {base_phrase()}", DIM)
    if archived is None:
        _warn_if_this_is_not_the_host_it_launched_on(wid, requested_run_id)

    # The concrete run this poll actually resolved to — printed unconditionally
    # (live or finished, wid-only or wid:run_id caller) so two DIFFERENT runs of
    # one worktree never read identically. Before this, `status`/`fetch` never
    # named the run they were describing at all: a poller that launched run A,
    # had A killed, and had replacement run B answer under the same wid saw
    # byte-identical output for both, with no line anywhere to diff (cassini-d7v6
    # symptom B). `run.run_id` is the same identity `cassini stats`/`top`'s RUN
    # column already shows (cassini-qf6) — reported, not re-derived.
    #
    # getattr, not direct access: unlike `phase` (never None on a real RunState,
    # so a typo'd getattr default would masquerade as a real answer -- the
    # reason this module otherwise avoids getattr on run.* elsewhere), run_id is
    # ALREADY `str | None` on RunState -- a caller passing an older/partial run
    # double that omits it is indistinguishable, in every way that matters here,
    # from a real run whose id happens to be unknown: both mean "nothing to
    # print or compare."
    this_run_id = getattr(run, "run_id", None) if run is not None else None
    if this_run_id:
        note(f"run    : {this_run_id}")
        if requested_run_id and requested_run_id != this_run_id:
            # The caller named a SPECIFIC run (the wid:run_id composite that
            # column shows) and the box's current answer is a different one --
            # exactly the silent swap cassini-d7v6 reported. Still report what
            # IS live/finished below (it is real information), but say LOUDLY,
            # first, that it is not the run that was asked about.
            note(
                f"⚠ SUBJECT CHANGED: you asked about run {requested_run_id}, but the run "
                f"currently reported for {wid} is {this_run_id} — the run you asked about "
                "may have finished or been replaced.",
                WARN,
            )

    try:
        # The caller already polled (status and fetch both call latest_run), so
        # re-asking is a second full list_runs round trip for a fact we hold.
        live = False if archived is not None else run.is_running if run is not None else state.is_live(observer, wid)
    except Exception:
        # A monitor that crashes when the daemon is unreachable is worse than
        # one that says it does not know. The line is unchanged, but it is now
        # the LAST resort rather than the only signal: an unreachable daemon is
        # a fact PollStatus carries, and this branch survives for the transport
        # failures that never reach a parse at all.
        note(f"state  : {ReconcileState.UNKNOWN.value} — could not reach the daemon", WARN)
        return ReconcileReport(
            wid=wid,
            run_id=this_run_id or requested_run_id,
            state=ReconcileState.UNKNOWN,
            exit_code=None,
            outcome=None,
            cause="could not reach the daemon",
            reports=None,
        )
    if archived is None:
        _note_poll_health(observer, wid, run, polled)
    _note_source_disagreement(
        observer, wid, live=live, manifest_=m, this_run_id=this_run_id, archived=archived is not None
    )

    if live:
        # WHAT the run is doing, not merely that it is alive. `RUNNING` alone was
        # what this said for thirty minutes while the server under test had been
        # dead since its first second (run sa-602eec0b), and it is the command
        # people reach for when a run looks wrong.
        #
        # Health is DISPLAYED below but never DECIDES anything here. Compose's
        # probes are too aggressive to gate on — containers report unhealthy
        # while starting up or under load, which is not what is being tested —
        # so a run keeps running regardless of what unhealthy_required says.
        # Showing it is safe specifically because unhealthy_required is already
        # filtered to the REPO's declared roster (cassini-qay.6): an ancillary
        # sidecar failing an aggressive probe never appears here, only a
        # service the run itself depends on -- the one case cassini-2g5 found
        # cassini status saying nothing about, while `docker logs` on the
        # affected container had the real PermissionError the whole time.
        note(f"state  : {ReconcileState.RUNNING.value}", PASS)
        if started is not None:
            # `cassini run` reuses the run id per worktree, so `cassini status
            # <id>` alone cannot distinguish one invocation from another
            # (cassini-2g5) -- already threaded through by both callers below,
            # no new plumbing needed.
            note(f"started: {started.isoformat()}", DIM)
        if run is not None:
            # Direct attribute access, NOT getattr with a default. A
            # `getattr(run, "phase", None)` returns None both when the phase is
            # genuinely None and when the attribute name is misspelled — the same
            # "an unobserved value is indistinguishable from a real one" defect
            # this module keeps finding elsewhere. RunState always has both.
            if run.phase is not None:
                note(f"doing  : {getattr(run.phase, 'value', run.phase)}", DIM)
            if run.orphaned:
                note("warning: work is running with no supervisor owning it", WARN)
            if run.suites_may_be_truncated:
                # cassini-5lzl: the banner channel's `| tail -N` is a fixed
                # budget, so a run naming as many suites as it is sized for may
                # already have lost its oldest announcements -- and a suite
                # whose announcement fell off reads as never-started. Said
                # HERE, once per `cassini status`, rather than from the poll
                # itself: the TUI polls every couple of seconds and a warning
                # on every frame is one nobody reads.
                note(
                    f"warning: this run has named {len(run.suites)} suites, at or above the banner "
                    f"channel's budget of {model.SUITES_OBSERVED_MAX} — the suite table above may be "
                    "missing the earliest ones rather than them not having started",
                    WARN,
                )
            # The difference between a healthy long run and a wedged one, which
            # elapsed time alone cannot express (cassini-1g7) — computed by the
            # model already, but reachable only from the dashboard until now
            # (cassini-qay.16). Same threshold `top --once` colours by,
            # imported so status and the dashboard cannot disagree.
            from cassini.model import Phase
            from cassini.top import TOO_QUIET, format_elapsed, provisioning_containers_text, unhealthy_required_text

            # `provisioning` used to be opaque: no output at all while a run
            # waited forever for containers that would never become healthy
            # (cassini-2g5). Both facts below are already computed by RunState
            # and already shown on the live dashboard (top._phase_cell) — this
            # only makes `cassini status`/`fetch`, which never reach that cell,
            # say the same thing. Display only, per the Core Invariant: health
            # never gates whether a run may continue, only whether it is named.
            unhealthy = unhealthy_required_text(run)
            if unhealthy is not None:
                note(f"health : {unhealthy}", WARN)
            if run.phase is Phase.PROVISIONING:
                provisioning = provisioning_containers_text(run)
                if provisioning is not None:
                    # Time-boxed by AGE (how long the run has existed), not by
                    # quiet_for (silence duration) — the two answer different
                    # questions, and labelling a silence measurement "waiting
                    # time" is the same "unobserved value standing in for one
                    # cassini can't see" defect this module keeps finding.
                    age = run.age
                    stuck = age is not None and age > TOO_QUIET
                    suffix = f" (running {format_elapsed(age)})" if stuck else ""
                    note(f"{provisioning}{suffix}", WARN if stuck else DIM)

            quiet = run.quiet_for
            if quiet is not None:
                note(f"quiet  : {format_elapsed(quiet)}", WARN if quiet > TOO_QUIET else DIM)
        note(f"follow with: cassini follow {wid}", DIM)
        note(f"stop with:   cassini kill {wid}", WARN)
        return ReconcileReport(
            wid=wid,
            run_id=this_run_id,
            state=ReconcileState.RUNNING,
            exit_code=None,
            outcome=None,
            cause=None,
            reports=None,
        )

    # The identity every check below is scoped to; the long comment at its
    # first use (the verified re-read further down) says why it is this
    # expression. Computed here because the no-record account just below
    # needs it too, and two copies of one expression are two oracles.
    expected_id = (run.run_id if run is not None and run.run_id else None) or requested_run_id
    # cassini-c5h1. A slice writes no test-results directory at all -- it is
    # graded through `lifecycle.slice_report_name(run_id)`, and no leg of the
    # pull ever reached for it, so `cassini test` left the only copy on the
    # box. Named for THIS run (expected_id), never a fixed name: the workdir is
    # shared by every sequential slice of one worktree, which is the whole of
    # cassini-ksd2. Here, above the first pull that needs it (cassini-2i57.30).
    slice_report = lifecycle.slice_report_name(expected_id) if record_kind is labels.Kind.TEST and expected_id else None

    # cassini-2i57.30. A run its machine's reclaim watcher ended has no record
    # of its own either, and the watcher's record says why. Read only for a
    # run with no record of its own, the shape a kill leaves: a run that wrote
    # its own manifest finished, and pays no round trip for a reclaim.
    if m is None or (expected_id and getattr(m, "run_id", None) != expected_id):
        ended_by_reclaim = _reclaimed_by_its_machine(wid, dest, expected_id, slice_report, record_kind)
        if ended_by_reclaim is not None:
            return ended_by_reclaim

    # cassini-cuhw. A run whose supervisor was killed mid-command left no
    # record, only its run-started marker. Said here, before both "no run
    # found" and the predecessor's record below, because either of those
    # would otherwise be the answer about a run that plainly started.
    unrecorded = _unrecorded_start_account(wid, dest, m=m, asked_run_id=expected_id) if archived is None else None
    if unrecorded is not None:
        if not this_run_id:
            # The same `run :` line every other path prints, so two runs of
            # one worktree never read identically (cassini-d7v6).
            note(f"run    : {unrecorded.run_id}")
        note(f"state  : {unrecorded.state.value} — {unrecorded.cause}", WARN)
        return unrecorded

    if m is None:
        missing_cause = (
            f"no result record could be read for run {expected_id} on {host()}; its completion is unknown"
            if expected_id and launchstamp.complete(wid, expected_id) is not None
            else "no run found for this id"
        )
        note(f"state  : {ReconcileState.UNKNOWN.value} — {missing_cause}", DIM)
        return ReconcileReport(
            wid=wid,
            run_id=expected_id,
            state=ReconcileState.UNKNOWN,
            exit_code=None,
            outcome=None,
            cause=missing_cause,
            reports=None,
        )

    # `m` (the manifest on disk at `dest`) and `run` (already fetched by the
    # caller from a SEPARATE docker poll) are two independent facts about
    # "the run" — combined here with no check, until now, that they name the
    # same one. `dest` is scoped to the WORKTREE, not to any one run, so
    # manifest.json is simply whatever run finished LAST there; if `run` is
    # not that run (its own manifest write hasn't landed yet, or `run.
    # is_running` read False from a poll that silently dropped the
    # supervisor's row — daemon._POLL_SCRIPT's own container_census/len(obs) check detects
    # exactly that shape but only warns, never invalidates the read), `m`
    # belongs to someone else's invocation. Reporting its exit code and
    # per-suite totals as THIS run's own is the false-green this closes
    # (cassini-63e): three `cassini run --detach` attempts each reported
    # `finished, exit=0` with a different single suite fresh and the other
    # six STALE, all reusing one leftover result directory.
    #
    # `expected_id` is the ONE identity every downstream check below is
    # scoped to -- `run.run_id` when a live poll actually resolved this
    # worktree to a specific run, falling back to the CALLER's own named
    # `requested_run_id` (the wid:run_id composite) when it did not. That
    # fallback closes a gap the fable agent flagged but could not confirm
    # (cassini-8aob): a caller naming a specific run whose containers have
    # already been reaped falls through resolve_target()/latest_of() to
    # `run=None`, and the ORIGINAL code's identity check below was gated on
    # `run is not None`, so a reaped-container lookup skipped it entirely
    # and read on into whatever manifest.json happened to sit at `dest` --
    # the same false-green this whole ticket exists to close, just reached
    # by a different door. If BOTH are empty (a bare `cassini status` on a
    # worktree the box currently has no live opinion about at all), there is
    # no identity anywhere to verify against, and `results.attribute()`
    # below refuses rather than falling back to an unchecked read -- by
    # construction, not by a check added here that a future caller could
    # forget. (Assigned above, before the no-record branches, which need it
    # too -- cassini-cuhw.)

    # A SECOND, expected-id-scoped read rather than reusing `m` above — this
    # is the primitive's own check (cassini-h0f), not a hand-rolled
    # comparison, so a future caller of remote_manifest_verified() cannot
    # forget it the way this function itself once did. One extra
    # read_remote() round trip on this not-live (already-finished) path
    # only; results.pull_reports() right below already does a full rsync,
    # which dominates this cost.
    if expected_id and archived is None:
        try:
            remote_manifest_verified(dest, expected_run_id=expected_id)
        except manifest.ManifestRunMismatch as exc:
            # cassini-98i4 leg B + cassini-3jj6 D1. The refusal is unchanged;
            # what follows it is the account of WHY this run has no record
            # here, built once (state and cause together) so the prose line
            # below and the returned record cannot describe two situations.
            mismatch = _mismatch_account(wid, dest, exc)
            note(f"state  : {mismatch.state.value} — {mismatch.cause}", WARN)
            return mismatch
        except manifest.ManifestMissing:
            missing_cause = (
                "the box's manifest could not be re-read to confirm this run's identity; its exit "
                "code and suite totals are not being reported"
            )
            note(f"state  : {ReconcileState.UNKNOWN.value} — {missing_cause}", WARN)
            return ReconcileReport(
                wid=wid,
                run_id=expected_id,
                state=ReconcileState.UNKNOWN,
                exit_code=None,
                outcome=None,
                cause=missing_cause,
                reports=None,
            )

    root = repo.repo_root()
    # Said, not swallowed. The pull is a courtesy that must never fail a run, so
    # it still does not raise -- but a pull that copied nothing used to be
    # indistinguishable from a run that produced nothing, and those want
    # different responses from whoever is reading (cassini-7k4l).
    try:
        # `wid` is passed for the vanish-witness ledger only (cassini-4mjo):
        # the pull itself behaves identically with or without it. This is the
        # one production caller that holds the worktree identity the ledger is
        # keyed on.
        if archived is not None:
            pulled = results.pull_reports(
                dest,
                root,
                slice_report=slice_report,
                wid=wid,
                local_source=True,
                manifest_name=archived.manifest_name,
            )
        else:
            pulled = results.pull_reports(dest, root, slice_report=slice_report, wid=wid)
    except lifecycle.DaemonRefused as exc:
        # cassini-yzhf: cassini-5e24's fix makes sync._transport()'s remote
        # branch call runtime.verified_daemon() unconditionally before every
        # rsync (identity roadmap step 3a) -- right, but it means this
        # courtesy pull can now legitimately raise DaemonRefused any time
        # the real daemon genuinely refuses (a transient outage, a real
        # misconfiguration) during a plain READ-ONLY status/fetch, which is
        # exactly the uncaught-traceback crash the comment above already
        # promises never happens. Same reporting convention as
        # containers()/follow()/logs() (cassini-mni9), but no typer.Exit
        # here -- unlike those commands, this call's own contract is "must
        # never fail a run", so it degrades to the SAME PullResult an
        # ordinary failed rsync already produces (pull_reports() itself
        # returns PullResult(reports=False, manifest=False) when every leg's
        # rsync_pull() comes back False) and lets everything below run
        # exactly the path it already has for that case -- no new branch.
        note(f"could not reach the daemon: {exc}", WARN)
        pulled = results.PullResult(reports=False, manifest=False)
    # `pulled` is a `results.PullResult` -- a NamedTuple, therefore ALWAYS
    # TRUTHY. Its two fields are DIAGNOSTIC WORDING ONLY as of cassini-8aob
    # (results.rsync_pull's own rc/itemize/exists signals are demoted the
    # same way, one layer down) -- printed below for a caller's benefit, but
    # neither gates whether the suite table/cause get computed. That
    # decision belongs entirely to `attribution.results`, just below, which
    # answers it from the manifest's own results_dirs, not from rsync's
    # opinion of what it moved.
    # Also carried on the returned record (cassini-sk6l's prose half, folded
    # in here): the same arrival detail the `reports:` note() line already
    # says, so a --json caller gets it too instead of only a discarded
    # stderr line.
    #
    # cassini-ihks: kind-aware when the record says which kind it is. "It
    # produced no suite reports" is a COMPLAINT, and for a slice it is a
    # complaint about the slice working correctly -- a slice grades through
    # its own junit report and writes no test-results directory at all, so
    # there is nothing here for a pull to have found. Reported as a warning,
    # it was the first of the two lines that made a healthy slice read as a
    # broken full run.
    reports_detail: str | None = None
    if not pulled.reports:
        if record_kind is labels.Kind.TEST:
            reports_detail = (
                "none expected — this record is a test slice, which grades through its own junit "
                "report and writes no test-results directory"
            )
            note(f"reports: {reports_detail}.", DIM)
        else:
            reports_detail = (
                "the run's own record arrived but it produced no suite reports"
                if pulled.manifest
                else f"nothing was pulled from {dest} — the artifacts are not there, or the box could not be reached"
            )
            note(f"reports: {reports_detail}.", WARN)
    # cassini-c5h1's own minimum bar, met by saying where the artifact IS. A
    # slice's junit report is the whole of what it produced, and until this it
    # never left the box -- so every new question about one result set cost a
    # full re-run. The path is the one `pull_reports()` actually wrote to, not
    # a second derivation of it, so a reader can copy the line and open the
    # file.
    if pulled.slice_report:
        note(f"report : {pulled.slice_report}")

    # The ONE call that goes from "a pull just happened" to "here is what
    # THIS run produced" -- reads the LOCAL pulled manifest copy, proves it
    # belongs to `expected_id`, and reads ONLY the directories it names as
    # its own. `attribution.results` is either a real AttributedResults or
    # Unattributable naming why not; there is no third, silent option.
    attribution = results.attribute(root, expected_id)
    # cassini-9rx5.45: a pull that landed completely says so on the box, by
    # run id, so a fleet archive of that server leaves out what this client
    # already has. Never raises; a missing marker only archives the run too.
    if archived is None:
        results.mark_pulled(dest, root, attribution, pulled, slice_report=slice_report)

    # Reconciled HERE because this is the only place both facts exist: the
    # manifest's exit code came from the box, the per-suite counts come from
    # the reports just attributed. The supervisor writes the manifest and
    # never parses a report, so it cannot do this.
    #
    # Forced empty rather than read from root's local test-results/ when
    # attribution failed (cassini-fiut/cassini-8aob): whatever that
    # directory holds otherwise is from some unrelated earlier invocation,
    # and printing "cause"/a suite table sourced from it reads as an
    # authoritative report of a run that reported nothing. Forcing `{}` here
    # — rather than skipping this whole block outright — routes this case
    # through the SAME "no reports" diagnosis two branches below
    # (provisioning failed / could not determine, both keyed off the
    # MANIFEST's own `executed` count, not off local files) that a
    # genuinely empty attribution already gets, instead of adding a third
    # branch that could drift from those two.
    totals = attribution.results.totals if isinstance(attribution.results, results.AttributedResults) else {}
    bad = sum(t["failed"] + t["error"] for t in totals.values())
    # cassini-3jj6 D2. `finalized is False` is the record saying, about itself,
    # that it is the PROVISIONAL copy the supervisor writes the moment its exit
    # code is known -- before the gate grading that can still worsen it. Only
    # an explicit False means that: None is "the record does not say", which
    # every final and every older manifest is.
    #
    # `getattr`, like every other manifest read in this function: reconcile()
    # is reached with duck-typed records (remote_manifest_unchecked()'s own
    # dynamic object, and test doubles), and a field a stub does not carry must
    # degrade to "not provisional" rather than raise.
    provisional = getattr(m, "finalized", None) is False
    note(
        f"state  : {ReconcileState.FINISHED.value}, exit={m.exit_code}",
        PASS if (m.exit_code == 0 and not provisional) else WARN,
    )
    if provisional:
        # Said before anything else this branch prints, because it qualifies
        # everything that follows: the numbers below are this run's own, and
        # the gate they were going to be checked against never ran.
        note(
            "caveat : this run's record is PROVISIONAL — its supervisor was killed after the suites "
            "finished and before final grading, so no gate step of this repo was graded. Whatever "
            f"exit={m.exit_code} says, it describes less than the run was asked to perform.",
            WARN,
        )

    # cassini-4mjo: what DISAPPEARED from the box's test-results/ while this
    # run was in flight, as the run itself witnessed it. Said HERE, beside the
    # state line and before the cause chain, rather than left in a field
    # nobody reads: the reported incident's whole cost was that the loss of a
    # baseline directory went unmentioned for half an hour while a membership
    # diff was being measured against it. `getattr`, like every other manifest
    # read in this function -- a duck-typed record or a test double that does
    # not carry the field must degrade to "nothing vanished", never raise.
    vanished = tuple(getattr(m, "results_dirs_vanished", ()) or ())
    if vanished:
        note(
            f"vanish : {len(vanished)} pre-existing test-results/ "
            f"director{'y' if len(vanished) == 1 else 'ies'} on the box disappeared while this run "
            f"was in flight — {', '.join(vanished)}. This run did not remove them and neither did "
            f"the fetch; whatever did is outside cassini. Any baseline you were diffing against may "
            f"be one of them.",
            WARN,
        )

    # cassini-5lzl: the NON-SUITE half of this repo's gate, as the run itself
    # recorded it. Read before the cause/outcome chain below because a step
    # this run says FAILED is the specific answer to a question that chain can
    # otherwise only shrug at (see its own branch below).
    recorded_steps = getattr(m, "gate_steps", ()) or ()
    failed_steps = tuple(s for s in recorded_steps if str(s.get("verdict")) == "failed")

    # `cause`/`outcome` computed ONCE here and used for both the note() prose
    # below AND the returned record's own fields (cassini-zoq2's Core
    # Invariant) -- never two independently-derived statements of the same
    # fact, which is exactly how cassini-l9mi's casing bug happened.
    cause: str | None = None
    outcome: Outcome
    killed = model.signal_death(m.exit_code)
    executed = getattr(m, "executed", None)
    if getattr(m, "provisioning_error", None):
        # cassini-q1tg: supervisor.run()'s own failure boundary recorded a
        # SPECIFIC cause when an exception pre-empted the run before it
        # reached its own manifest write -- print that, sourced from the
        # manifest's own statement, instead of falling into the
        # totals/executed disambiguation below. Without this branch, exactly
        # this shape (no suite reports, no executed count) fell into the
        # honest-but-vague "could not determine" case right below, which is
        # no longer the most specific true thing that can be said once the
        # manifest names its own cause.
        #
        # Phrased WITHOUT asserting WHEN relative to the run ("before it
        # began") -- a narrower failure in the slice-report check could, in
        # principle, follow real completed work, so this states only that an
        # unhandled exception was recorded, not when.
        cause = (
            f"this run recorded an unhandled exception — {m.provisioning_error}. "
            f"Check the supervisor log (`cassini logs {wid}`)."
        )
        outcome = Outcome.PROVISIONING_FAILED
        note(f"cause  : {cause}", WARN)
    elif killed and (totals or (executed is not None and executed > 0)):
        # A signal is not a test verdict, including when earlier suites
        # already failed. Keep their totals below, but name how the run ended.
        if totals and bad == 0:
            evidence = f"NOT the tests — {bad} failures/errors across {len(totals)} suite(s) but exit={m.exit_code}. "
        elif totals:
            evidence = f"The suites report {bad} failures/errors, but "
        else:
            evidence = f"The run's own record says it executed {executed} test(s), but "
        death = (
            lifecycle.ttl_reap_death(m.exit_code, expires_at=getattr(m, "slice_expires_at", None))
            if getattr(m, "reaped_at_ttl", None) is True
            else killed
        )
        excerpt = getattr(m, "failure_excerpt", None)
        last_output = (
            f"The run's own last output:\n{excerpt}" if excerpt else f"Check the supervisor log (`cassini logs {wid}`)."
        )
        cause = f"{evidence}{death} This exit is not a test verdict. {last_output}"
        outcome = Outcome.INDETERMINATE
        note(f"cause  : {cause}", WARN)
    elif failed_steps and bad == 0:
        # cassini-5lzl, and this branch REPLACES the generic one just below for
        # exactly the shape that one was invented for. Its message -- "NOT the
        # tests — 0 failures across N suite(s) but exit=1. Something else
        # failed the run (a missing tool, a kill)" -- was born from a security
        # audit failing because `uvx` was not on PATH (run sa-602eec0b), and it
        # is honest but anonymous: it tells a reader that something other than
        # the tests failed and cannot say what, because nothing recorded what.
        #
        # Now something does. A step the repo's profile DECLARED, that this run
        # graded and recorded as failed, is nameable -- so it is named, and the
        # outcome is FAILED rather than INDETERMINATE, because there is nothing
        # indeterminate about it: the run's own record says which part of the
        # gate failed and why it was looked for.
        #
        # Gated on `bad == 0`: when real suites failed too, THEY are the story
        # and the ordinary branches below tell it. The step's own line still
        # prints further down, so nothing is hidden either way.
        named = ", ".join(str(s.get("name")) for s in failed_steps)
        cause = (
            f"{named} FAILED — a gate step this repo's profile declares, not a test suite. "
            f"The suites report {bad} failures/errors, so exit={m.exit_code} is this step's "
            f"result, not the tests'."
        )
        outcome = Outcome.FAILED
        note(f"cause  : {cause}", WARN)
    elif totals and not lifecycle.exit_code_matches_suites(exit_code=m.exit_code, failed=bad, errors=0):
        # The numbers ARE the attribution. An exit code alone cannot say whether
        # it means the tests, a missing tool, or a kill — run sa-602eec0b exited 1
        # over 0 bad outcomes because a security audit could not find `uvx`, and
        # the sentence saying so was printed and discarded.
        if m.exit_code != 0 and bad == 0:
            # Named signal exits were handled above. This ordinary nonzero
            # code cannot identify what failed outside the clean suites.
            cause = (
                f"NOT the tests — {bad} failures/errors across {len(totals)} suite(s) but exit={m.exit_code}. "
                "Something else failed the run (a missing tool, a kill). "
                f"Check the supervisor log (`cassini logs {wid}`)."
            )
        else:
            cause = (
                f"the exit code says {m.exit_code} but the suites report {bad} failures/errors — "
                f"these disagree and the code cannot be believed."
            )
        outcome = Outcome.INDETERMINATE
        note(f"cause  : {cause}", WARN)
    elif not totals:
        # The case the gate above cannot reach, and the one it was built for.
        # With no reports there are no numbers to disagree with the exit code,
        # so a provisioning failure -- the stack never came up, nothing ran --
        # printed as a bare `exit=1` and read exactly like a failing test
        # (cassini-i480).
        #
        # The record answers it, and only the record can: `suites` is what the
        # launcher DECLARED and is empty for an ordinary bare full run, so it
        # cannot distinguish "asked for nothing" from "ran nothing".
        # cassini-armt ask 1: say the underlying error, not where to go look
        # for it. Both branches below used to end at "check the supervisor
        # log" -- advice that dies with the container, and did: for the
        # reported run ids no log survived on the box at all, and this
        # per-worktree manifest is itself overwritten by the next launch. When
        # the run's own record carries its last words (manifest.failure_excerpt,
        # written by supervisor.run()), print THOSE instead. Falls back to the
        # original pointer whenever nothing was captured, so a manifest written
        # before that field existed reads exactly as it always did.
        excerpt = getattr(m, "failure_excerpt", None)
        evidence = (
            f"The run's own last output:\n{excerpt}" if excerpt else f"Check the supervisor log (`cassini logs {wid}`)."
        )
        # cassini-78ep: an OOM-killed full run lands in exactly these branches --
        # no reports to attribute, an exit code shaped like 256 minus a signal
        # number. Prepended to `evidence` rather than appended, so the one
        # sentence that explains the integer is not buried under a multi-line
        # log excerpt. Empty for every ordinary exit code, so the branches below
        # read exactly as they did before this existed.
        signalled = f"{killed} " if killed else ""
        if record_kind is labels.Kind.TEST:
            # cassini-ihks. EVERY branch below this one reads an empty
            # test-results/ as a symptom, because for a FULL run it is one --
            # cassini-armt exists precisely to make that shape never green. A
            # SLICE writes no test-results directory at ALL, by construction:
            # lifecycle.run_slice_supervised() grades it through
            # lifecycle.slice_report_name(run_id), a junit file, and run()'s own
            # slice gate has ALREADY refused to leave the exit code at 0 unless
            # that report showed real collected-and-executed tests. So this
            # record's exit code is a verdict that has been checked, and
            # rendering it through the full-run lens does not add caution --
            # it discards a check that already ran and reports a healthy slice
            # as a provisioning failure. That is the reported bug: a slice's
            # record read as a full run's, on a box where the real full run of
            # the same invocation was still in flight somewhere else.
            #
            # First, so no later branch can reach a slice at all.
            # getattr, like `executed`/`failure_excerpt` above: this function
            # is reached with duck-typed records as well as real Manifests
            # (remote_manifest_unchecked()'s own payload), and a field a stub
            # does not carry must degrade to "unnamed", never raise.
            suite = ", ".join(getattr(m, "suites", ()) or ()) or "unnamed"
            # cassini-unok: when pytest stopped before grading anything (a
            # usage error, an interrupted collection, no tests collected), the
            # supervisor kept pytest's own words in `failure_excerpt`. Both
            # branches below end with them, so the reason pytest gave survives
            # the container that printed it. Empty when nothing was kept.
            said = f" pytest's own output:\n{excerpt}" if excerpt else ""
            # cassini-s9p9. The sentence below was UNCONDITIONAL, and for the one
            # case it could not see it was affirmatively FALSE: a `cassini test
            # bdd` slice SIGKILLed at ~91% of an 8554-item suite wrote no junit
            # report at all -- a killed pytest cannot have, it emits `--junitxml`
            # once, in its sessionfinish hook -- and this branch still told its
            # caller "exit=137 ... already checked against its report by the
            # supervisor". A claim about evidence that does not exist is worse
            # than saying nothing, because the reader believes it: the caller
            # could not tell a slice that ran clean and finished from a slice
            # killed with nothing gradable, which is the false-green shape this
            # whole function exists to end.
            #
            # A MISSING CASE, not a wrong predicate -- and the evidence it needed
            # was already in scope, one line up. `executed` is
            # supervisor._executed_count()'s own answer, and for a slice that is
            # a read of THIS run's junit report on the box: None is the
            # supervisor stating it could not read one. So the report-present
            # path keeps every word it had (cassini-ihks is right about it), and
            # the report-absent path says what actually happened.
            #
            # `executed is not None` rather than `or bool(pulled.slice_report)`
            # deliberately. The local pull is a courtesy that says only where a
            # file landed; a report that arrived but could not be PARSED leaves
            # `executed` None, and calling that "checked" would re-tell the same
            # lie about a second kind of missing evidence.
            if executed is not None:
                cause = (
                    f"this record is a test slice (suite {suite}), not a full run. A slice grades through "
                    f"its own junit report and writes no test-results directory, so having none here is "
                    f"expected — not a provisioning failure. exit={m.exit_code} is this slice's own "
                    f"verdict, already checked against its report by the supervisor. A full run of this "
                    f"worktree, if one was launched, is a SEPARATE record and may be on another box.{said}"
                )
                outcome = Outcome.PASSED if m.exit_code == 0 else Outcome.FAILED
                note(f"cause  : {cause}", PASS if m.exit_code == 0 else WARN)
            else:
                # The reporter's own request #4: "if there's a ceiling being hit,
                # name it in the output rather than leaving a bare signal
                # number". Only on an explicit True -- `oom_killed` is tri-state
                # and None means the inspect never answered, so blaming the
                # cgroup on the strength of None would be the fabricated cause
                # this function refuses everywhere else. The ceiling is read from
                # the constant that actually applies it, so this sentence cannot
                # outlive a change to the limit.
                ceiling = (
                    f"Docker recorded OOMKilled=true on the slice's own tests container: it hit its own "
                    f"memory ceiling (--memory {lifecycle.TEST_MEMORY}) and the cgroup killed it, which "
                    f"is independent of how much memory the box itself had free. "
                    if getattr(m, "oom_killed", None) is True
                    else ""
                )
                # cassini-fcfa. The supervisor witnessed the reaper remove this
                # slice at its TTL (SIGKILL, no container left, past the expiry
                # derived from its start), so the OOM-killer guess in `signalled` is the
                # wrong sentence: replaced, not appended to. Only on an explicit
                # True, by the same tri-state rule as `oom_killed` above.
                if getattr(m, "reaped_at_ttl", None) is True:
                    reaped = lifecycle.ttl_reap_death(m.exit_code, expires_at=getattr(m, "slice_expires_at", None))
                    signalled = f"{reaped} "
                cause = (
                    f"this record is a test slice (suite {suite}), not a full run, and it produced NO "
                    f"junit report — so nothing was graded and exit={m.exit_code} is NOT a checked "
                    f"verdict. The process ended before completion. {signalled}{ceiling}A slice grades "
                    f"through its own junit report, and pytest writes that file once, at session finish: "
                    f"a run that died before then wrote nothing at all, so there is no partial report to "
                    f"recover and no count of what it had already run. A full run of this worktree, if "
                    f"one was launched, is a SEPARATE record and may be on another box.{said}"
                )
                # INDETERMINATE, not INCOMPLETE, and not a new value. Both were
                # candidates and their own docstrings decide it. INCOMPLETE's
                # whole contrast with INDETERMINATE is written there: "here they
                # [the exit code and the suite numbers] agree perfectly, and are
                # both answering a smaller question than the caller asked" --
                # it is the value for a run that is GREEN and narrower than the
                # gate. A SIGKILL agrees with nothing, and sharing an outcome
                # with "passed, but skipped a suite" is precisely the collapse
                # this ticket was filed about. INDETERMINATE's own docstring
                # names this case instead: the exit code cannot be trusted as a
                # test verdict, "a kill signal" is its example, and the tests are
                # not what failed. Its one strained clause -- that the code and
                # the totals DISAGREE -- is strained only because there are no
                # totals at all, which is weaker ground for believing the exit
                # code, never stronger. It is also what the sibling full-run
                # branch above (totals clean, signal-shaped code) already calls
                # the same kill, so one kill does not get two names.
                outcome = Outcome.INDETERMINATE
                note(f"cause  : {cause}", WARN)
        elif executed == 0:
            cause = (
                f"provisioning failed — the run executed 0 tests, so exit={m.exit_code} is not a test "
                f"result. The stack never came up. {signalled}{evidence}"
            )
            outcome = Outcome.PROVISIONING_FAILED
            note(f"cause  : {cause}", WARN)
        elif executed is None:
            # Absence of evidence, said as absence of evidence. Calling this a
            # provisioning failure would mark every run with unreadable reports
            # as having run nothing.
            cause = (
                "could not determine — no suite reports were pulled and the run recorded no executed "
                f"count, so this exit code cannot be attributed either way. {signalled}{evidence}"
            )
            outcome = Outcome.UNKNOWN
            note(f"cause  : {cause}", WARN)
        else:
            # executed > 0 but totals is still empty -- real suites ran (the
            # manifest itself says so) but their reports never arrived
            # locally to attribute (attribution refuses below). Not a
            # provisioning failure (something DID execute), but there is no
            # local suite data to independently confirm the exit code either
            # -- the same "refuse rather than guess" reasoning as the
            # `executed is None` branch just above, not PASSED/FAILED
            # fabricated from the bare exit code alone.
            #
            # cassini-ihks: this was the ONE outcome branch in this whole
            # function that set an outcome and printed NOTHING. A caller got
            # `state  : finished, exit=0`, a `reports:` complaint, and no
            # cause line to connect them -- which is how the reported incident
            # was read as "a run provisioned nothing and still passed" when
            # the record in fact said real tests had executed. The distinction
            # this branch exists for (something DID run) is only useful if it
            # is said out loud.
            # Worded WITHOUT the word "provisioning", deliberately. The whole
            # point of this branch is that the stack DID come up, and
            # tests/test_zero_suite_run_is_named.py asserts exactly that by
            # checking the rendered text never says "provision" for a run with
            # a nonzero executed count. Saying "this is not a provisioning
            # failure" would trip that check while agreeing with it -- so the
            # positive statement is the one made.
            cause = (
                f"could not determine — the run's own record says it executed {executed} test(s), so "
                f"the stack came up and real tests ran, but none of its suite reports could be "
                f"attributed locally and exit={m.exit_code} cannot be confirmed against any suite "
                f"data. {evidence}"
            )
            outcome = Outcome.UNKNOWN
            note(f"cause  : {cause}", WARN)
    else:
        # totals present and the exit code agrees with them -- the ordinary
        # case: a genuinely successful or genuinely failing run.
        outcome = Outcome.PASSED if (m.exit_code == 0 and bad == 0) else Outcome.FAILED

    # cassini-5lzl. The NON-SUITE half of the repo's gate, printed BEFORE the
    # attribution branch below so a declared step gets its line on EVERY run --
    # including one whose suite reports could not be attributed at all, which
    # is precisely a run a reader most needs the rest of the account for.
    #
    # Rendered from the MANIFEST's own recorded verdicts, never re-derived from
    # a log here: the supervisor graded these on the box while its own log and
    # results directory still existed, and this function's own recorded lesson
    # (cassini-armt, just above) is that anything pointing at a container log
    # is advice that dies with the container.
    for line in results.format_gate_steps(recorded_steps):
        print(line, file=sys.stderr)
    if recorded_steps and not results.gate_steps_are_clean(recorded_steps) and outcome is Outcome.PASSED:
        # Only ever an UPGRADE from PASSED. A genuine FAILED stays FAILED --
        # it is the louder fact, and a caller chasing a red suite must not be
        # sent to a gate step instead.
        unclean = ", ".join(
            f"{s.get('name')} ({s.get('verdict')})"
            for s in recorded_steps
            if str(s.get("verdict")) not in ("passed", "skipped")
        )
        cause = (
            f"the tests that ran are green, but this repo's gate is not fully accounted for — "
            f"{unclean}. A gate step is not a test suite: this exit code describes less than the "
            f"repo's own gate performs."
        )
        outcome = Outcome.INCOMPLETE
        note(f"cause  : {cause}", WARN)

    if provisional and outcome is Outcome.PASSED:
        # cassini-3jj6 D2's consumer rule, enforced where the verdict is
        # actually decided rather than only described in prose above.
        #
        # The gate grading this record never reached can only ever WORSEN an
        # exit code -- supervisor.run() writes `exit_code = exit_code or 1` for
        # every unclean step and never the reverse -- so a provisional 0 is not
        # a run that passed the repo's gate, it is a run whose gate was never
        # graded. Reporting it PASSED would state that something ran which did
        # not, which is the same false green cassini-5lzl's own branch just
        # above exists to close, reached through a different door.
        #
        # INCOMPLETE for the same reason that branch chooses it: everything
        # that DID run is green and something the repo's gate contains is
        # unaccounted for. Only ever a downgrade FROM PASSED -- a genuine
        # FAILED stays FAILED, because a red suite is the louder fact and a
        # caller chasing one must not be sent to this caveat instead.
        cause = (
            f"the suites that ran are green, but this run's record is PROVISIONAL — its supervisor "
            f"was killed after the suites finished and before final grading, so no gate step this "
            f"repo declares was graded at all. exit={m.exit_code} describes less than the run was "
            f"asked to perform, and only a re-run can close the gap."
        )
        outcome = Outcome.INCOMPLETE
        note(f"cause  : {cause}", WARN)

    if isinstance(attribution.results, results.Unattributable):
        # This is the load-bearing refusal cassini-8aob exists for: neither
        # stale_report_note() nor summarize() may run here, whatever `root`'s
        # local test-results/ otherwise holds is not provably this run's own
        # (cassini-fiut/2y18/wico/bni4's shared shape) -- and unlike the
        # ORIGINAL code, this is decided by the manifest's own results_dirs,
        # never by rsync's own transfer signal, which cassini-2y18/wico each
        # separately proved can be wrong in either direction.
        note(f"reports: {attribution.results.reason}", WARN)
        return ReconcileReport(
            wid=wid,
            run_id=expected_id,
            state=ReconcileState.FINISHED,
            exit_code=m.exit_code,
            outcome=outcome,
            cause=cause,
            reports=reports_detail or attribution.results.reason,
        )

    attributed = attribution.results
    stale_dir = attributed.dirs[0] if attributed.dirs else None
    stale = stale_report_note(stale_dir, started)
    if stale:
        note(stale, WARN)
    # stale_report_forensics() (cassini-z2gd) computes the SAME comparison
    # stale_report_note() just made, but records it whenever it fired OR was
    # about to refuse on a naive `started` -- deliberately queried even when
    # `stale` above is falsy, so a naive-timestamp refusal (silent to a human
    # reading stderr) still lands in --json for a future investigation.
    stale_forensics = stale_report_forensics(stale_dir, started)
    # attribution.manifest is None exactly when attribution.results is
    # Unattributable (results.Attribution's own invariant) -- the isinstance
    # check above already proved we are past that case, so this can only
    # fail if that invariant itself broke.
    local_manifest = attribution.manifest
    assert local_manifest is not None, "Attribution.manifest was None alongside a real AttributedResults"
    # cassini-5lzl: the PROFILE's own suite vocabulary, for the staleness
    # tripwire only. Read here, from the `root` this function already resolved,
    # because results.py must not grow a profile dependency of its own -- and
    # None (a repo cassini knows nothing about) degrades to an empty tuple,
    # which turns the tripwire off entirely rather than warning about every
    # suite that exists.
    prof = profile.load(root)
    declared = tuple(prof.suites) if prof is not None else ()
    # `local_manifest` was already proven to belong to expected_id by
    # results.attribute() above -- summarize()/stack_unreachable_verdict()
    # take it and `attributed` directly rather than re-deriving either from
    # `root`, so there is no remaining call in this path that reads
    # test-results/ without a Manifest already in hand proving whose it is.
    for line in results.summarize(local_manifest, attributed, root, declared=declared):
        print(line, file=sys.stderr)

    # cassini-5lzl: the SUITE half of the same reconciliation summarize() just
    # printed, consulted again here for the OUTCOME. Computed from the same
    # function over the same inputs rather than re-derived, so the lines a
    # human reads and the value `--json` returns cannot disagree -- the
    # drift cassini-l9mi reported and this record's own Core Invariant bans.
    #
    # `missing` is populated ONLY from the runner's own `.suites` declaration
    # (see results.reconcile_gate): a run whose runner declared nothing is
    # reported unverifiable in the lines above and its outcome left alone.
    # Deriving an expected roster from the profile instead would report `bdd`
    # MISSING on every fast-bdd run -- the runner splits it into
    # bdd_inprocess/bdd_e2e -- and redden a healthy run.
    gate = results.reconcile_gate(
        attributed,
        runner_declared=results.runner_declared_suites(attributed.dirs),
        profile_declared=declared,
    )
    # cassini-y3dv: `corrupt` demotes exactly as `missing` does -- a suite
    # whose report landed unparseable is just as ungraded -- but the CAUSE
    # must not borrow the other's wording. "no report arrived" sent a reader
    # hunting for a suite that never started, when run sa-8b2a9481's own
    # `integration` had run for ~28 minutes and left 7,630,884 bytes behind.
    if (gate.missing or gate.corrupt) and outcome is Outcome.PASSED:
        ungraded = []
        if gate.missing:
            ungraded.append(
                f"{', '.join(gate.missing)} — the repo's own runner declared "
                f"{'it' if len(gate.missing) == 1 else 'them'} for this invocation and no report arrived"
            )
        if gate.corrupt:
            ungraded.append(
                f"{', '.join(gate.corrupt)} — a report arrived but could not be parsed, so "
                f"{'that suite' if len(gate.corrupt) == 1 else 'those suites'} ran and lost "
                f"{'its' if len(gate.corrupt) == 1 else 'their'} results; only a re-run can grade "
                f"{'it' if len(gate.corrupt) == 1 else 'them'}"
            )
        cause = (
            f"the suites that ran are green, but this run never graded {'; '.join(ungraded)}. "
            f"exit={m.exit_code} describes a SUBSET of what was asked for."
        )
        outcome = Outcome.INCOMPLETE
        note(f"cause  : {cause}", WARN)

    return ReconcileReport(
        wid=wid,
        run_id=expected_id,
        state=ReconcileState.FINISHED,
        exit_code=m.exit_code,
        outcome=outcome,
        cause=cause,
        reports=reports_detail,
        stale_forensics=stale_forensics,
    )


RUN_HELP = """\
cassini run [run_all_tests.sh args] — full-suite offload to a machine the fleet picks.

  cassini run                          every suite the repo's own runner declares
  cassini run quick                    no-Docker unit+integration
  cassini run ci tests/path -k name    targeted run (delegates to the host runner:
                                       in-process only, see below)
  cassini run unit,integration         explicit suite list
  cassini run bdd_e2e                  the whole e2e_rest leg, in-network
  cassini run --nodetach [...]         block and stream instead of detaching

Cassini controls apply before the first `--`. That delimiter and every token
after it belong to the configured runner, including runner filters and help:
  cassini run bdd_e2e -- -k 'e2e_rest and test_name'

A profile's forward_env name the shell leaves unset is read from
~/.config/cassini/<profile>.env (NAME=value lines, mode 600). `cassini env`
shows each name a run forwards and where it comes from, never a value, and
how to set the file up.

A targeted run is whatever the repo's own runner makes of it, and can grade
far less than the CI job it is narrowed from. salesagent's runner sends it
to the host runner, which has no in-network stack: a targeted BDD run grades
a2a/mcp/rest in-process and NEVER e2e_rest, so it cannot reproduce a CI
"BDD In-Network (e2e_rest)" failure. `cassini run bdd_e2e` is the form that
grades e2e_rest. A profile states what its targeted form skips in
`targeted_run_note`, and cassini prints that at every targeted launch.

With a fleet, a bare run returns its id while a detached local worker prepares
capacity, syncs and hands off to the supervisor. `--nodetach` waits and streams.
Ctrl-C/a killed
local viewer never kills it, and `--detach` is accepted for backward
compatibility but is a no-op. `--nodetach` is what blocks and streams
instead, and its own completion/exit-code is decided by the box's
`.sa-run.exit`, not by whether the streaming survived — if the local side
dies first, exit=75 (ambiguous, never a fabricated 0), and the run is
untouched. Check on it, pull results, or stop it any time, independent of
any of that:
  cassini status [id]                  reconciles — pulls + summarizes if finished
  cassini fetch  [id]                  same reconcile, explicit idempotent primitive
  cassini kill   [id]                  kill an in-flight run and its containers

The roster is the REPO'S, never cassini's: a bare `cassini run` execs the
repo's own run_command and whatever that resolves to is what runs, so a repo
that adds a suite needs no change here (cassini-5lzl — this line used to
enumerate six by name, which was wrong the moment a seventh existed). What
cassini adds is the reconciliation: a suite the runner declared in its own
`.suites` and produced no report for is named MISSING, a non-suite gate step
the profile declares gets a line every run whatever its verdict, and either
gap makes the result INCOMPLETE (exit 2) rather than green.

With no flag, the SAME `cassini run` either ATTACHes to a run already in
flight for this worktree or LAUNCHes a new one, decided silently by the
box's current state — fine by hand, but an automated caller (a script, an
agent) cannot tell which happened without parsing prose. State your own
expectation instead, and get a real, distinct error if it is wrong:
  cassini run --attach-if-running ...  exit 1 if nothing is in flight (never launches)
  cassini run --fail-if-running ...    exit 1 if a run is already in flight (never attaches)
Two-or-more live supervisors sharing this worktree (ambiguous either way)
always exit 75, regardless of either flag.

WHERE IT RUNS. With a fleet configured (~/.config/cassini/fleet.toml, or the
file CASSINI_FLEET_CONFIG names) and REMOTE_TEST_HOST unset, cassini places
every full run, for every project, and the banner names the machine and why.
It takes the first of these:
  1. the machine already running this worktree's full run (it attaches);
  2. the machine this worktree's last full run went to, if the run fits there
     (its caches are warm);
  3. the permanent machine with the most free run slots;
  4. a ready temporary server, pools in the file's order, the fullest first;
  5. none: a new server in the first pool below its max_servers (the next
     pool when one refuses), waited for and used.
A machine takes as many full runs as its max_runs (a pool's runs_per_server)
allows, and a slice never counts against that. The run reserves its slot
before the sync, so a run placed after it reads that slot taken. With every
pool at its limit it waits for a slot. Either way it prints what it waits
for, looking again every minute at the latest — a server the wait created
is probed every 5 s in the meantime, then 10 s and 15 s as the wait goes
on, and the probe's first answer brings the next look at once:
  cassini run --fleet-wait N ...       give up after N seconds (default 1800;
                                       0 looks once and creates nothing),
                                       exit 2, nothing launched
  cassini fleet status                 every machine: its runs, free slots,
                                       load and memory
The fleet's controller deletes a temporary server idle for the profile's
idle_timeout_minutes (else its pool's, 30), after a copy. `status`, `fetch`,
`kill`, `follow` and `logs` find the machine a run launched on by
themselves. REMOTE_TEST_HOST set means no placement: the run goes to that
host, and the banner says so. When the fleet configuration names that host
(a machine's ssh_alias, or a temporary server's fleet-<name>), the run still
reserves its slot there before the sync, against that machine's max_runs (a
pool's runs_per_server). A box that refuses it the slot (its full runs reach
that limit) refuses the run: exit 2, nothing synced or launched, never
queued; unset REMOTE_TEST_HOST so the fleet places it. On any other host, or
with no fleet, only its box's cap limits it. A run whose server its provider
took back (a spot interruption) reads `reclaimed` in `cassini status`, never
as a test failure. So does one its machine ended inside the provider's
notice; what it left is pulled, and `--nodetach` exits 75.

(This help is printed by cassini itself and never forwarded downstream —
run_all_tests.sh has no --help of its own and would treat "--help" as a
suite name, which starts a real run.)
"""

TOP_HELP = """\
cassini top [--once] [--history] — live box monitor.

  cassini top                 interactive: now runs `cassini stats`
                               (same run data, live 'a' toggles finished runs)
  cassini top --once          print one JSON snapshot and exit (for piping) —
                               top's own machine-readable contract, unchanged
  cassini top --history       print what has run on the box and exit
  REMOTE_TEST_HOST=box2 cassini top
"""

STATS_HELP = """\
cassini stats [--once] [--interval N] [--all] — box health AND live runs:
load, memory, disk, Docker's build cache, plus the same runs table
`cassini top`'s interactive view used to show (press 'a' to toggle
finished runs live).

  cassini stats                watch, refresh every 5s
  cassini stats --once         print one JSON snapshot and exit (for piping)
  cassini stats --interval 10  refresh every 10s instead
  cassini stats --all          show finished runs too from launch
"""


PRIMER = """\
[cassini] CI-offload available — run tests on a fleet machine or a test box, not the laptop.
  FULL RUNS (cassini run [suites]: every suite this repo's runner declares, or those named)
  - With ~/.config/cassini/fleet.toml present and REMOTE_TEST_HOST unset, cassini places
    each full run, for every project. It takes the first of: the machine already running
    this worktree's run (it attaches); the machine this worktree's last full run went to,
    if it has room (warm caches); a permanent machine with room (worker-a-vm); a ready
    temporary server, pools in order (AWS spot, AWS on-demand, Hetzner); else a new server,
    created and waited for (a few minutes). The banner names the machine and why.
  - A machine takes one full run at a time (its max_runs). The run reserves its slot before
    the sync. Idle servers are deleted after 30 minutes (profile key idle_timeout_minutes).
    `cassini fleet status` shows every machine, its runs and free slots.
  - REMOTE_TEST_HOST=<alias> pins the run there: no placement. A fleet machine still takes
    only its max_runs full runs: a pinned run past that is refused (exit 2, nothing launched,
    never queued); unset REMOTE_TEST_HOST so the fleet places it. Leave it unset unless a
    task names a machine.
  - A bare `cassini run` returns its id before fleet provisioning or sync; a detached
    local worker prepares capacity and hands off to the supervisor. While preparing,
    a relaunch attaches to that request. `--nodetach` waits for preparation and streams.
    `--detach` is accepted but is a no-op. Expectation flags check synchronously.
    `cassini status|fetch|kill|follow <id>` find the run's machine themselves.
    `--fleet-wait N` bounds preparation (default 1800). On timeout status reports
    `finished`/`provisioning_failed`, exit 2, nothing launched; the detached caller already returned.
  - GAM_* and the profile's other forward_env names come from your shell, else from
    ~/.config/cassini/salesagent.env (NAME=value lines, mode 600); never print that file.
    `cassini env` shows where each name would come from, and checks the file, without
    printing a value.
  - SCRIPTED WAIT: poll `cassini status --json <id>` and read `.state` from stdout —
    one of running|finished|unknown|displaced|reclaimed, lowercase. Do not grep the
    human line for a spelling you guessed; `FINISHED`/`DONE`/`COMPLETE` are not states
    cassini ever prints, and a loop waiting for one never terminates (cassini-evjt).
      while :; do
        record=$(cassini status --json ID) || :
        case "$(printf '%s' "$record" | jq -r .state)" in finished|displaced|reclaimed) break;; esac
        sleep 60
      done
    Keep polling on unknown: it means the command could not establish a result.
    Then read `.exit_code`, `.outcome` and `.cause` off the same record. A run whose spot
    server was taken back reads `reclaimed`, not a test failure: rerun it.

  SLICES (cassini test <suite|path> [pytest args]: not placed)
  - A slice runs on REMOTE_TEST_HOST, else worker-vm: cassini-vm, a 16-vCPU KVM guest
    with a tmpfs Postgres. Narrow it with a path or -k; it runs serial unless you pass -n,
    and on worker-a-vm a wide slice wants `-n 16`, passed by you.
      cassini test <suite> <test path> -k <name>
      cassini test <test path> -x                     # suite inferred from the path
  - The commands are the same from the Mac or a box. A session on a box is a client like
    the Mac and needs ssh to the machine; only inside cassini-vm itself does a slice run
    locally. Force a local run anywhere with REMOTE_TEST_ACTIVE=1.

  Full options: `cassini run --help`, `cassini test --help`, `cassini fleet --help`.
"""


@app.command()
def prime() -> None:
    """Emit the agent primer (how/when to use cassini). Silent outside the salesagent repo.

    Wire into a SessionStart hook (like beads' `bd prime`) so every session learns the
    tool is available. Self-gates on the repo fingerprint, so it's inert elsewhere.
    """
    if is_profiled_repo():
        print(PRIMER)


ENV_HELP = """\
HOW A LAUNCH GETS ITS FORWARDED VARIABLES

A profile's forward_env lists variables its runs need and cassini must not
know, such as salesagent's GAM credentials. A launch takes each from the
shell that runs cassini, else from the profile's secrets file:

  ~/.config/cassini/<profile>.env    ($XDG_CONFIG_HOME/cassini/ when set;
                                      $CASSINI_SECRETS_DIR names another directory)

Names. A full run (cassini run, cassini start-run) forwards cassini's own
tuning names, such as E2E_WORKERS, and the profile's forward_env. A slice
(cassini test) forwards forward_env only. A launch reads the file only when
forward_env names something. A name cassini sets in the supervisor itself,
such as PATH or DOCKER_HOST, is not forwarded.

Precedence, name by name. The shell's value wins unless it is empty; then
the file's. On a full run, a name neither sets can still get a value from
the fleet configuration's env table, the profile's entry for the machine's
type, or cassini's box defaults; the run's banner says which.

Format. One NAME=value per line; NAME is capitals, digits and _, with no
`export` before it. Blank lines, and lines whose first non-blank character
is #, are skipped; a # later in a line is part of the value. One pair of
single or double quotes around a value is stripped, and nothing is
unescaped. A value is one line: put JSON in minified, its `\\n` escapes as
they are. A name set twice takes the later line's value. A name no launch
forwards is ignored, and named without its value.

Refusals. A launch refuses the file (exit 2, nothing synced or launched)
when it is a symbolic link or not a regular file, is not yours, gives its
group or others any permission (chmod 600 fixes that), is not UTF-8, is
inside the repository (the sync would copy it to the box), or has a line
that is not NAME=value, named by its number, never its text. No file is not
an error: every name then comes from the shell.

On the box. cassini prints names, never values, and puts no value on an
argv. The supervisor's container gets each variable as a bare `-e NAME`,
its value in the docker CLI's environment, and passes it on to a slice's
container the same way. While a run is up, `docker inspect` on that box
shows the values to anyone who can reach its daemon.

Setup, for salesagent:

  mkdir -p ~/.config/cassini
  $EDITOR ~/.config/cassini/salesagent.env    # the example below, real values
  chmod 600 ~/.config/cassini/salesagent.env
  cassini env                                 # checks it; prints no value

    # GAM credentials for salesagent's e2e_rest GAM scenarios.
    GAM_SERVICE_ACCOUNT_JSON='<one-line JSON>'
    GAM_SUITE_NETWORK_CODE=<network code>
    GAM_SUITE_ADVERTISER_ID=<advertiser id>
    GAM_SUITE_AD_UNIT_IDS=<ad unit ids>

Sources: shell (the shell sets it), file (the file does, the shell does
not), missing (neither does), unread (the file is refused, so a launch stops
first), cassini (cassini sets it itself; not forwarded).

--json prints one record, with no value and no value's length: profile,
profile_source, file (path; verdict: passed, missing, refused or not-read;
why; ignored; ignored_lines) and names (name, source, run, slice).
"""

# Each verdict on the secrets file, in cassini env's words.
_ENV_PASSED = (
    "passed: your own regular file, no permission for group or others, outside the repository, every line NAME=value"
)
_ENV_MISSING = "no file there; every name comes from the shell"


@app.command("env")
def env_cmd(
    json_: bool = typer.Option(
        False, "--json", help="Print one JSON record of names and sources, and nothing else. It holds no value."
    ),
) -> None:
    """What a launch from this repo forwards, by name and source, never a value; then how the secrets file works.

    Reads the profile's secrets file through the reader every launch uses
    (cassini/forwarded.py), so it reports what `cassini run` and `cassini test`
    would do. It refuses nothing: a file a launch would refuse is reported with
    the reason, and the command exits 0.
    """
    root = repo.repo_root()
    prof = profile.load(root)
    if prof is None:
        unprofiled = (
            f"no cassini profile in {root}, so no launch from here reads a secrets file; "
            "cassini env reports on a repo with .cassini.toml or a [tool.cassini] table."
        )
        if json_:
            nothing: dict[str, object] = {
                "path": None,
                "verdict": "not-read",
                "why": unprofiled,
                "ignored": [],
                "ignored_lines": 0,
            }
            print(json.dumps({"profile": None, "profile_source": None, "file": nothing, "names": []}))
            return
        print(f"cassini env: {unprofiled}\n")
        print(ENV_HELP, end="")
        return

    # The names and the file a launch uses, from the helpers the launches
    # themselves call, and the one reader: what this says is what they do.
    names = list(dict.fromkeys(_run_forwards(prof)))
    own, rest = _own_and_forwarded(names)
    sliced = set(_own_and_forwarded(_slice_forwards(prof))[1])
    refused: forwarded.Refused | None = None
    try:
        fw = forwarded.read(rest, profile_name=_file_profile(prof), repo_root=root)
    except forwarded.Refused as exc:
        refused = exc
        # What the shell gives, through the same reader, with no file.
        fw = forwarded.read(rest, profile_name=None)

    path: Path | None
    why: str | None
    if refused is not None:
        path, verdict, why = refused.path, "refused", refused.why
    elif fw.found:
        path, verdict, why = fw.path, "passed", None
    elif fw.path is not None:
        path, verdict, why = fw.path, "missing", None
    else:
        path, verdict = forwarded.path_for(prof.name), "not-read"
        why = f"the {prof.name} profile's forward_env names nothing, so no launch reads a secrets file"

    def source(name: str) -> str:
        if name in own:
            return "cassini"
        if name in fw.from_file:
            return "file"
        if name in fw.values:
            return "shell"
        return "unread" if refused is not None else "missing"

    rows = [{"name": k, "source": source(k), "run": k not in own, "slice": k in sliced and k not in own} for k in names]
    if json_:
        file_ = {
            "path": str(path) if path is not None else None,
            "verdict": verdict,
            "why": why,
            "ignored": list(fw.ignored),
            "ignored_lines": fw.ignored_lines,
        }
        print(json.dumps({"profile": prof.name, "profile_source": prof.source, "file": file_, "names": rows}))
        return

    checks = {
        "passed": _ENV_PASSED,
        "missing": _ENV_MISSING,
        "refused": f"refused: {why}. A launch stops with exit 2 until it is fixed",
        "not-read": f"not read: {why}",
    }[verdict]
    print("cassini env: what a launch from this repo forwards, by name and source; no value is shown.\n")
    print(f"  profile  : {prof.name}, {prof.source}")
    print(f"  file     : {path}")
    print(f"  checks   : {checks}")
    if fw.ignored or fw.ignored_lines:
        said = [", ".join(fw.ignored)] if fw.ignored else []
        if lines := fw.ignored_lines:
            said.append(f"{lines} line{'' if lines == 1 else 's'} setting no value")
        print(f"  ignored  : {' and '.join(said)}: in the file, forwarded by no launch")
    width = max(len("NAME"), *(len(k) for k in names)) + 2
    print(f"\n  {'NAME':<{width}}{'SOURCE':<9}FORWARDED BY")
    for row in rows:
        if not row["run"]:
            by = "none: cassini sets it itself"
        else:
            by = "cassini run, cassini test" if row["slice"] else "cassini run"
        print(f"  {row['name']:<{width}}{row['source']:<9}{by}")
    print()
    print(ENV_HELP, end="")


def _fleet_wait_seconds(raw: str | None) -> float:
    """`--fleet-wait`'s value: whole seconds, 0 or more."""
    if raw is None or not raw.isdigit():
        raise typer.BadParameter(
            f"--fleet-wait needs a whole number of seconds, 0 or more (got {raw!r}); 0 looks once and does not wait."
        )
    return float(raw)


def _note_growth(placement: fleet_service.Placement) -> None:
    """What one look did to grow the fleet (cassini-9rx5.22): the server it
    created and now waits for, the one still on its way, or why no pool
    could take another."""
    growth = placement.growth
    if growth is None:
        return
    if growth.error is not None:
        note(f"    fleet    : no server can be created: {growth.error}; waiting for a run slot", WARN)
        return
    if growth.undersized and all(pool.name in placement.passed_over for pool in placement.status.pools):
        # cassini-9rx5.34: every pool made one too small already.
        note(
            f"    fleet    : creating no more servers for this run — {'; '.join(growth.undersized)}: a server it "
            "created is reachable and still does not fit it, and every pool it could try made one like it; "
            "waiting for a run slot",
            WARN,
        )
        return
    if growth.undersized:
        over = placement.passed_over
        pools = f"pool {over[0]} is" if len(over) == 1 else f"pools {', '.join(over)} are"
        note(
            f"    fleet    : {'; '.join(growth.undersized)}: a server it created is reachable and does not fit it, "
            f"so {pools} passed over and the next pool is tried",
            WARN,
        )
    for refused in growth.refused:
        note(f"    fleet    : not created {fleet_render.refused_create(refused)}", WARN)
    made = {c.name for c in growth.created}
    for c in growth.created:
        note(
            f"    fleet    : {fleet_render.created_line(c.name, c.pool, c.server)} — waiting for {c.name} "
            "to become reachable",
            INFO,
        )
    still = [name for name in growth.waiting_for if name not in made]
    if still:
        note(f"    fleet    : still waiting for {', '.join(still)} to become reachable", DIM)
    if growth.full:
        what = "every pool is at max_servers" if not placement.status.pool_errors else "no listed pool can grow"
        note(f"    fleet    : {what} — {growth.reason}; waiting for a run slot to free", WARN)
    elif not made and not still:
        note(f"    fleet    : no server was created — {growth.reason}; trying again at the next look", WARN)


def _fleet_clock(at: float) -> str:
    """The wall-clock stamp of a fleet waiting line (cassini-2i57.58), UTC
    to the second: the time each line names beside why a server the run's
    wait created is not ready."""
    return time.strftime("%H:%M:%S", time.gmtime(at))


def _note_placement(event: fleet_placement.Event, unstamped: set[str]) -> None:
    """One thing placement did as it went (fleet/placement.py), said as a
    `fleet :` line. A stamping failure is said once per run."""
    if isinstance(event, fleet_placement.SshNote):
        note(f"    fleet    : {event.text}", WARN)
    elif isinstance(event, fleet_placement.ReservationRefused):
        note(
            f"    fleet    : {event.machine} has no free run slot after all — {event.why}; it counts as full, "
            "and the run is placed again",
            WARN,
        )
    elif isinstance(event, fleet_placement.Unreserved):
        note(
            f"    fleet    : no run slot reserved on {event.machine}: {event.why}; "
            "admission is unknown, so this machine is passed over",
            WARN,
        )
    elif isinstance(event, fleet_placement.Unstamped):
        # cassini-9rx5.37: the clocks the controller times this look's
        # servers by. A write the provider refuses costs the controller a
        # clock, never the run; one that does not answer costs the run the
        # deadline at most (cassini-9rx5.40).
        line = (
            f"    fleet    : clocks not stamped on {event.failure}"
            if event.failure is not None
            else f"    fleet    : clocks not stamped within {event.deadline_s:.0f}s: the provider did not "
            "answer in time; the run goes ahead"
        )
        if line not in unstamped:
            unstamped.add(line)
            note(line, WARN)
    elif isinstance(event, fleet_placement.Waiting):
        # cassini-2i57.58: stamped with the clock, and why each server this
        # wait created is not ready, so an unexplained minute in the wait
        # leaves a line that names when and what. The servers are probed
        # together through the pause, the interval backing off (cassini-
        # 2i57.67), the first answer bringing the next look at once.
        when = _fleet_clock(event.at)
        finding = "fleet capacity is unknown" if event.look.status.pool_errors else "no machine has room for a full run"
        note(f"    fleet    : {when} {finding} — {event.look.reason}", WARN)
        for name, why in event.not_ready:
            note(f"    fleet    : {when} {name} not ready: {why}", WARN)
        _note_growth(event.look)
        if event.watching:
            at_first, *later = fleet_placement.CREATED_PROBE_INTERVALS_S
            note(
                f"               probing {', '.join(event.watching)} every {at_first:.0f}s at first, then "
                f"{' and '.join(f'{s:.0f}s' for s in later)}; the next look comes at the first answer, or in "
                f"{event.pause_s:.0f}s at the latest ({event.remaining_s:.0f}s left of --fleet-wait)",
                DIM,
            )
        else:
            left = f"({event.remaining_s:.0f}s left of --fleet-wait)"
            note(f"               looking again in {event.pause_s:.0f}s {left}", DIM)
    elif isinstance(event, fleet_placement.Probing):
        # cassini-2i57.58: one probe of a server this wait created, between
        # the looks, with its time and its reason — said only when the
        # reason changed (cassini-2i57.67).
        note(f"    fleet    : {_fleet_clock(event.at)} {event.name} not ready: {event.why}", DIM)


def _note_not_handed_back(unreturned: fleet_placement.NotHandedBack | fleet_placement.RenewalStopped) -> None:
    """A slot reserved for a run that will not start, which its box could not take back (cassini-9rx5.43)."""
    if isinstance(unreturned, fleet_placement.RenewalStopped):
        note(
            f"    fleet    : preparation reservation renewal stopped on {unreturned.machine}: {unreturned.why}; "
            f"the last reservation expires after {unreturned.ttl_s // 60} min "
            "and a busy supervisor will refuse, not queue",
            WARN,
        )
        return
    slot = "the run slot" if unreturned.slot is None else f"run slot {unreturned.slot}"
    note(
        f"    fleet    : {slot} reserved on {unreturned.machine} not handed back: {unreturned.why}; "
        f"it frees itself {unreturned.ttl_s // 60} min after it was reserved",
        WARN,
    )


def _background_fleet_preparation(
    pending: fleet_service.PendingLaunch, args: Sequence[str], fleet_wait_s: float
) -> bool:
    """Spawn only at this process boundary; in-process tests fake this seam."""
    try:
        pending.background(tuple(args), fleet_wait_s=fleet_wait_s)
    except OSError as exc:
        note(f"could not start preparation for run {pending.run_id}: {exc}", WARN)
        raise typer.Exit(2) from None
    return True


def _place_on_fleet(
    session: fleet_placement.Session,
    wid: str,
    prof,
    wait_s: float,
    *,
    attach_only: bool,
    run_id: str | None = None,
    pending: fleet_service.PendingLaunch | None = None,
) -> fleet_service.Placement | None:
    """Choose this full run's machine on the fleet and pin it for the process.

    Returns the look placement chose by, whose `env` (cassini-9rx5.13) and
    `mem_total_gb` (cassini-9rx5.19) size what the run starts with there; None
    when it placed nothing (pinned host, no fleet, or no run to attach to).

    Does nothing when REMOTE_TEST_HOST already names a host (the caller chose)
    or when no fleet is configured (single-host behavior, unchanged).
    Otherwise `session` places the run (fleet/placement.py, cassini-2i57.11),
    and this says what it does as it goes and maps what it comes to to an
    exit: placed, the host is pinned; refused (the machine this worktree's
    last full run went to cannot be read, cassini-9rx5.12, or the
    configuration cannot be used), or no room within `wait_s`, exit 2
    (fleet/exits.py's REFUSED, the table `cassini fleet` exits by too) with
    nothing synced or launched. With no time to wait (`--fleet-wait 0`) it
    creates nothing, and says when this run's own growth would have.

    With `run_id`, the slot chosen is reserved on the machine's box under
    that id before anything is synced (cassini-9rx5.43), and the session
    hands it back on every exit short of the run's launch (Session.hold).
    Under --attach-if-running, which launches nothing, nothing is reserved,
    and only a machine already running this worktree's full run is worth
    choosing: it looks once, never waits or creates, and otherwise leaves
    the host alone for that flag's own refusal to answer.
    """
    if runtime.host_source() == runtime.HOST_ENV:
        if fleet_service.configured():
            note(f"    fleet    : placement skipped — REMOTE_TEST_HOST pins this run to {host_phrase()}", DIM)
        return None
    if not fleet_service.configured():
        return None
    # The figure start_run()'s admission compares against on the chosen host,
    # so placement never picks a machine that check would refuse on the same
    # reading.
    mem_gb = prof.mem_gb or lifecycle.DEFAULT_STACK_MEM_GB
    placing = session.place(
        fleet_placement.Request(
            wid=wid,
            mem_gb=mem_gb,
            base=run_base(),
            wait_s=wait_s,
            run_id=None if attach_only else run_id,
            attach_only=attach_only,
            count=lifecycle.DEFAULT_MAX_PARALLEL,
        )
    )
    unstamped: set[str] = set()
    for event in placing:
        if pending is not None and isinstance(event, fleet_placement.Waiting) and event.look.growth is not None:
            for created in event.look.growth.created:
                pending.placed(fleet_service.server_alias(created.server.name))
                note(
                    f"    run {pending.run_id} preparing on {created.server.name}; supervisor has not started. "
                    f"Cancel preparation: cassini kill {pending.run_id}; then cancel server: "
                    f"cassini fleet kill {created.server.name} --force --no-archive",
                    INFO,
                )
        _note_placement(event, unstamped)
    outcome = placing.outcome
    if isinstance(outcome, fleet_placement.NotPlaced):
        if outcome.reason is fleet_placement.Unplaced.NOTHING_IN_FLIGHT:
            note("    fleet    : no run for this worktree is in flight on any readable machine", DIM)
        return None  # NO_FLEET: the file went away since configured() looked; single-host, as with none
    if isinstance(outcome, fleet_placement.Refused):
        if outcome.reason is fleet_placement.Refusal.INVALID_CONFIGURATION:
            note(fleet_render.invalid_configuration(outcome.facts["error"]), WARN)
            note("nothing was synced or launched. Fix the file, or set REMOTE_TEST_HOST to pick a host.", DIM)
            raise typer.Exit(fleet_exits.REFUSED)
        launched, why = outcome.facts["launched"], outcome.facts["why"]
        note(f" ✗  this worktree's last full run went to '{launched}'; the fleet cannot read it: {why}.", WARN)
        note("    its run may still be live there, so nothing was synced or launched on another machine.", WARN)
        note("    run this again once it reads (cassini fleet status), or set REMOTE_TEST_HOST to pick a host.", DIM)
        raise typer.Exit(fleet_exits.REFUSED)
    if isinstance(outcome, fleet_placement.TimedOut):
        _note_timed_out(outcome, wait_s)
        raise typer.Exit(fleet_exits.REFUSED)
    placement = outcome.look
    machine = outcome.machine
    if pending is not None:
        pending.placed(machine.ssh_alias)
    _pin_host(machine.ssh_alias, PLACED_ORIGIN)
    made_for_it = " (created for this run)" if machine.name in placement.created else ""
    note(f"    fleet    : placed on {machine.name}{made_for_it} — {placement.reason}", INFO)
    if outcome.slot is not None:
        note(f"    slot     : run slot {outcome.slot} reserved on {machine.name} for this run, before the sync", DIM)
    return placement


def _pinned_on_fleet() -> fleet_service.Pinned | None:
    """The fleet machine this run's caller pinned with REMOTE_TEST_HOST, and
    its full-run limit (cassini-2i57.59), said in the banner; None, and said
    that the box's cap alone limits the run, when the configuration names no
    such machine or cannot be read. Nothing is said without a fleet, or for
    a host cassini chose: asked only after _place_on_fleet placed nothing,
    when REMOTE_TEST_HOST can only be the caller's, and only on the launch
    path, after the ATTACH decision and the flags' refusals."""
    if runtime.host_source() != runtime.HOST_ENV or not fleet_service.configured():
        return None
    try:
        pinned = fleet_service.pinned(host())
    except fleet_service.FleetConfigError as exc:
        note(f"    fleet    : {fleet_render.invalid_configuration(exc)}", WARN)
        note(
            f"    fleet    : the limit of {host_phrase()} cannot be read from it, "
            "so only its box's cap limits this run",
            WARN,
        )
        return None
    if pinned is None:
        note(
            f"    fleet    : {host_phrase()} is not a machine of the fleet configuration, "
            "so only its box's cap limits this run",
            DIM,
        )
        return None
    note(f"    fleet    : {pinned.name} takes {pinned.limit} full run(s) at once: {pinned.source}", DIM)
    return pinned


def _reserve_pinned(session: fleet_placement.Session, pinned: fleet_service.Pinned, run_id: str) -> None:
    """Reserve this pinned full run's slot on its machine before the sync,
    against that machine's own limit, as a placed run's is (cassini-2i57.59).

    The owner's rule: a machine is never oversubscribed and a run is never
    queued. So a box that refuses the slot refuses the run: exit 2
    (fleet/exits.py's REFUSED, as a placement that cannot be made), nothing
    synced or launched, the box's reason, and the way out, which is to let
    the fleet place it. A box that cannot be asked refuses the run too:
    unknown admission is never permission to queue. A machine that takes
    no full run is refused without asking."""
    if pinned.limit < 1:
        _refuse_pinned(f"{pinned.name} takes no full run: {pinned.source} is 0")
    got = session.reserve_pinned(run_base(), run_id, pinned, count=lifecycle.DEFAULT_MAX_PARALLEL)
    if isinstance(got, fleet_placement.ReservationRefused):
        _refuse_pinned(f"{got.machine} refused this pinned full run a run slot: {got.why}")
    if isinstance(got, fleet_placement.Unreserved):
        _refuse_pinned(f"could not reserve a run slot on {pinned.name}: {got.why}; admission is unknown")
    note(f"    slot     : run slot {got} reserved on {pinned.name} for this run, before the sync", DIM)


def _refuse_pinned(why: str) -> NoReturn:
    """A pinned full run refused, as `why` says, and the way out (cassini-2i57.59)."""
    note(f" ✗  {why}.", WARN)
    note("    a pinned run is refused, never queued: nothing was synced or launched.", WARN)
    note("    Unset REMOTE_TEST_HOST so the fleet places the run.", DIM)
    raise typer.Exit(fleet_exits.REFUSED)


def _note_timed_out(outcome: fleet_placement.TimedOut, wait_s: float) -> None:
    """No machine had room within the wait: what it created, and why that did not take the run."""
    note(f" ✗  no machine in the fleet had room for this full run within --fleet-wait {wait_s:.0f}s.", WARN)
    note(f"    fleet    : {outcome.look.reason}", WARN)
    # cassini-9rx5.34: a wait can create in more than one pool, the next one
    # after a server too small for the run; each is said as it is.
    coming = [name for name in outcome.created if name not in outcome.too_small]
    if outcome.undersized:
        note(
            f"    fleet    : created {', '.join(outcome.too_small)} for this run; it is reachable and does not fit "
            f"it ({'; '.join(outcome.undersized)}), and reconcile deletes it once it has been idle past its pool's "
            "idle timeout",
            WARN,
        )
    if coming:
        note(
            f"    fleet    : created {', '.join(coming)} for this run, not reachable yet; another run can take "
            "it once this run's claim on it lapses, and reconcile deletes it once it has been idle past its "
            "pool's idle timeout",
            WARN,
        )
    if not outcome.created and wait_s == 0 and outcome.growable:
        note(
            f"    fleet    : a pool can still grow ({', '.join(outcome.growable)}), but --fleet-wait 0 does not wait "
            "for a new server; pass --fleet-wait N to create one and wait for it",
            WARN,
        )
    note("    nothing was synced or launched. Retry later, raise --fleet-wait, or set REMOTE_TEST_HOST.", DIM)
    note("    every machine:  cassini fleet status", DIM)


class _RunCommand(TyperCommand):
    """Retain literal runner data before Click consumes its option separator."""

    def parse_args(self, ctx, args: list[str]) -> list[str]:
        ctx.meta["cassini.run_arguments"] = tuple(args)
        return super().parse_args(ctx, args)


@app.command(
    cls=_RunCommand,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    add_help_option=False,
)
def run(ctx: typer.Context) -> None:
    """Full-suite offload, profile-driven — no private script, no execvp.

    `run` and `test` share `launch.launch()` and choose their command from
    the profile. A full run also places itself on the fleet and can prepare
    capacity in a detached local worker. It refuses a repo with no
    `run_command` and attaches to an existing run before syncing or launching.

    `cassini run --help` prints THIS help and exits — it does not start a run.
    add_help_option is off (so unknown flags like -k, -x fall through to the
    repo's own `run_command` unmolested), which means Typer never sees --help
    either; it has to be caught here first.

    `--attach-if-running`/`--fail-if-running` (cassini-r17y) state the
    caller's own expectation about whether a run is already in flight, so an
    automated caller (a script, an agent) gets a real, distinct error when
    that expectation is wrong instead of the same invocation silently doing
    whichever of ATTACH/LAUNCH the box's current state happens to produce —
    the exact ambiguity reported (one identical command, three different
    outcomes, indistinguishable without parsing prose). Neither flag changes
    the default (no-flag) behavior at all.
    """
    arguments = list(ctx.meta.get("cassini.run_arguments", ctx.args))
    own_arguments = arguments[: arguments.index("--")] if "--" in arguments else arguments
    if any(a in ("-h", "--help") for a in own_arguments):
        print(RUN_HELP)
        raise typer.Exit(0)

    # Bash semantics, ported verbatim from the wrapper this replaces: DETACH=1
    # by default (the box owns the run regardless), --nodetach clears it,
    # --detach is accepted-and-inert (it predates detach-by-default, and
    # erroring on a flag that used to work would break existing callers for
    # no reason).
    detach = True
    attach_if_running = False
    fail_if_running = False
    fleet_wait_s: float = fleet_placement.DEFAULT_WAIT_S
    args: list[str] = []
    given = iter(arguments)
    for a in given:
        if a == "--":
            # This separator belongs to the repository runner too. Preserve it
            # and every later token; Cassini controls apply only before it.
            args.extend([a, *given])
            break
        if a == "--nodetach":
            detach = False
        elif a == "--detach":
            continue
        elif a == "--attach-if-running":
            attach_if_running = True
        elif a == "--fail-if-running":
            fail_if_running = True
        elif a == "--fleet-wait" or a.startswith("--fleet-wait="):
            # cassini's own flag, consumed like the four above and never
            # forwarded to the repo's run_command.
            fleet_wait_s = _fleet_wait_seconds(a.partition("=")[2] if "=" in a else next(given, None))
        else:
            args.append(a)

    if attach_if_running and fail_if_running:
        raise typer.BadParameter(
            "--attach-if-running and --fail-if-running state opposite expectations about whether a "
            "run is already in flight — pass at most one."
        )

    root = repo.repo_root()
    # cassini-dche, same placement and same reason as `test()`'s: ahead of the
    # wid and of the ATTACH decision, both of which are functions of `root`.
    refuse_if_cwd_is_not_this_repo(root)
    try:
        wid = worktree_id(root)
        prof = profile.load(root)
    except profile.ProfileError as exc:
        typer.echo(f"invalid cassini profile: {exc}", err=True)
        raise typer.Exit(2) from None
    if prof is None or not prof.run_command:
        raise typer.BadParameter(
            f"{root} declares no `run_command` in its cassini profile, so there is nothing to say "
            f"what a full run actually executes. Add `run_command = [...]` to .cassini.toml, or a "
            f"[tool.cassini] table in pyproject.toml — see profiles/salesagent.toml for the shape. "
            f"Running it as if it were salesagent is how a repo gets someone else's command."
        )
    base = run_base()
    dest = f"{base}/{wid}"
    # One reader for this invocation (cassini-ry7g.3): the ATTACH decision's
    # poll, the supervisor lookup, the follow and the reconcile. The launch is
    # handed it and the one mutator beside it.
    observer, mutator = daemon.observer(), daemon.mutator()  # noqa: TID251

    note("═" * 68)
    # cassini-9rx5.2: which machine this run goes on, decided BEFORE the first
    # runtime.host() read below (state.is_live). Placement sets REMOTE_TEST_HOST
    # for this process and nothing else: the ATTACH check, the sync, the launch
    # and start_run()'s MemAvailable admission all read that one host through
    # the unchanged single-host seam.
    # cassini-9rx5.43: the id the run's slot is reserved under on the machine
    # placement chooses, and then its run id (launch.launch).
    run_id = fleet_service.preparation_run_id(wid) or uuid.uuid4().hex
    # cassini-2i57.11: the session that places the run holds the slot it
    # reserves until the run launches as itself. Every exit short of that (the
    # live check failing, an ATTACH, a refusal, a failed sync or launch, an
    # image that will not build, a launch onto another run, Ctrl-C anywhere,
    # the stamping wait inside placement included) hands it back, so it never
    # blocks the machine until the reservation expires (the review's N-02).
    session = fleet_placement.Session(boxslots, notify=_note_not_handed_back)
    with (
        fleet_service.pending_launch(
            wid, run_id, enabled=runtime.host_source() != runtime.HOST_ENV and fleet_service.configured()
        ) as pending,
        session.hold(run_id) as held,
    ):
        if pending is not None and not pending.owned:
            preparing = f"run {pending.run_id}" if pending.run_id else "another launcher"
            where = f" on {pending.host}" if pending.host else " for fleet placement"
            note(f" ▸  ATTACHED — {preparing} is preparing{where}; supervisor has not started yet.", INFO)
            if fail_if_running:
                note("    refusing to attach, per --fail-if-running.", WARN)
                raise typer.Exit(1)
            if not detach:
                note("    preparation is still owned by that launcher; check cassini status once it hands off.", WARN)
                raise typer.Exit(75)
            raise typer.Exit(0)
        if pending is not None:
            note(f"    run {run_id} preparing for {wid}; supervisor has not started yet.", INFO)
            if (
                detach
                and not attach_if_running
                and not fail_if_running
                and not pending.worker
                and _background_fleet_preparation(pending, args, fleet_wait_s)
            ):
                note(f" ▸  DETACHED — preparation accepted for run {run_id}; supervisor has not started yet.", INFO)
                note(f"    check: cassini status {run_id}   ·   preparation log: {pending.log_path}", DIM)
                raise typer.Exit(0)
            pending.watch_cancellation()
        placement = _place_on_fleet(
            session, wid, prof, fleet_wait_s, attach_only=attach_if_running, run_id=run_id, pending=pending
        )
        # ATTACH, not a second launch — the same `state.is_live()` every other
        # consumer imports (cassini-03k.5.5), scoped to Kind.RUN so an unrelated
        # `cassini test` slice from this worktree can never make a full run
        # ATTACH instead of launching (cassini-0rz). Unreachable is UNKNOWN, not
        # "not live": refusing here is the same choice the wrapper's own ATTACH
        # gate makes, since launching on a guess risks a second full run beside
        # one that may still be live (cassini-ai07).
        try:
            live = state.is_live(observer, wid, kind=labels.Kind.RUN)
        except Exception as exc:
            note(f"could not tell whether a run is already in flight: {exc}", WARN)
            note("refusing to launch — with that unanswered, a run may genuinely be in flight, and", WARN)
            note("launching now risks a second full run beside it.", WARN)
            raise typer.Exit(2) from exc

        # cassini-souh: WHICH kind of "live" — resolved here, BEFORE the flag gates
        # below, because both flags need the distinction and neither could see it
        # while this ran only inside the ATTACH branch further down.
        #
        # `live` above is honest but weaker than run() was reading it as. It means
        # "RUN-kind work occupies this worktree", which is true of a full run's own
        # compose stack surviving with no supervisor behind it — those containers
        # carry no cassini labels, so state._group() cannot graft them onto a
        # supervisor and they become an orphan row whose kind falls back to the
        # mirror root. is_live() is RIGHT to say True (its own docstring keeps the
        # kind fallback precisely so an orphaned full-run stack cannot read as
        # False); "in flight" is what run() had no business inferring from it.
        #
        # Reported: `cassini kill` SIGKILLed a supervisor, so run_all_tests.sh's
        # `trap cleanup EXIT` never fired and left exactly this. Every subsequent
        # invocation then refused — --fail-if-running because it read "already in
        # flight", --attach-if-running because there was no supervisor to attach to
        # and count=NONE fell through unhandled to an Unobserved exit 75. The
        # caller could not make progress by any invocation, which is the P1.
        match = None
        if live:
            try:
                match = state.resolve_supervisor(observer, wid, running_only=True, kind=labels.Kind.RUN)
            except lifecycle.DaemonRefused as exc:
                # Same honest report the ATTACH branch below already makes for
                # this exact call (cassini-4b97), not a traceback.
                note(f"could not reach the daemon: {exc}", WARN)
                raise typer.Exit(2) from None
            if match.count is state.SupervisorCount.NONE:
                # Occupied, but by nothing this command can attach to or report
                # through. Say that, and name the one action that can change it —
                # the old message sent the reporter looking for a run that did not
                # exist, and offered `cassini status`/`fetch`, neither of which
                # clears anything.
                note(" ✗  work for this worktree is still running, but NO supervisor is behind it —", WARN)
                note("    an unsupervised leftover (a compose stack whose supervisor was killed or", WARN)
                note("    reaped). There is no run to attach to and launching beside it would collide.", WARN)
                note(f"    clear it, then retry:  cassini kill {wid}", DIM)
                if fail_if_running or attach_if_running:
                    # A flag stated an expectation and reality does not match it:
                    # exit 1, the code both flags already document for exactly that
                    # (cassini-r17y), so an automated caller gets one deterministic
                    # answer instead of two different refusals it cannot act on.
                    raise typer.Exit(1)
                # No flag: this is run()'s own documented ambiguous/incomplete
                # case. 75 is what this path already produced — but by accident,
                # via Unobserved, after printing "ATTACHING" and advice that could
                # not help. Same code, now reached deliberately and explained.
                raise typer.Exit(75)

        # The caller's own stated expectation, checked BEFORE either branch does
        # anything — a script that asked for one outcome and got told its
        # assumption was wrong is the whole point of these flags (cassini-r17y).
        if fail_if_running and live:
            note(" ✗  a run for this worktree is already in flight — refusing, per --fail-if-running.", WARN)
            note(f"    check it / pull results:  cassini status {wid}   ·   cassini fetch {wid}", DIM)
            raise typer.Exit(1)
        if attach_if_running and not live:
            note(" ✗  no run for this worktree is in flight — refusing to launch one, per --attach-if-running.", WARN)
            note("    drop --attach-if-running (or pass --fail-if-running) to launch a new run instead.", DIM)
            raise typer.Exit(1)

        name = None
        # This invocation's OWN run, when this invocation is what started it
        # (cassini-c5h1). Stays None on the ATTACH path below, where the run
        # belongs to whoever launched it and recency is the only question left to
        # ask -- see reconcile_and_grade().
        own_run_id: str | None = None
        if live:
            # Through the shared resolver, not the bare `is_live()` bool above — a
            # MANY match (two or more live supervisors sharing this wid: a full
            # run and a test slice, or two full runs) is a fact this decision is
            # structurally forced to look at before committing to ATTACH, rather
            # than silently pointing the caller at whichever one `is_live()`
            # happened to see (cassini-0xop's resolver, consumed here).
            #
            # cassini-souh: resolved ONCE, above, since the flag gates needed the
            # same answer — asking the daemon a second identical question here
            # would be the "two places asking the same thing" shape this module
            # keeps closing, and could answer differently mid-command.
            # `match` is never None here: `live` is the only condition that fills
            # it, and it is the same condition guarding this branch.
            assert match is not None
            if match.count is state.SupervisorCount.MANY:
                note(
                    f" ✗  {len(match.ids)} live supervisors share this worktree's wid — cannot tell which "
                    "one `run` means to attach to.",
                    WARN,
                )
                note("    narrow with `cassini status`/`cassini stats`, or stop the extras with `cassini kill`.", DIM)
                raise typer.Exit(75)
            note(" ↻  a run for this worktree is already in flight — ATTACHING to it.", INFO)
            note("    (Ctrl-C detaches the viewer; it does NOT kill the run.)", DIM)
            if pending is not None:
                attached_id = (
                    next(
                        (
                            run.run_id
                            for run in placement.chosen.live_runs
                            if run.id == wid and run.full_run and run.run_id
                        ),
                        None,
                    )
                    if placement is not None and placement.chosen is not None
                    else None
                )
                if attached_id is not None:
                    pending.completed(attached_id, attached=True)
                elif pending.worker:
                    note(
                        "    could not identify that supervisor's run id; inspect cassini status for the worktree.",
                        WARN,
                    )
                    raise typer.Exit(75)
        else:
            # cassini-2i57.59: a run its caller pinned to a fleet machine takes
            # its slot there against that machine's limit. Asked, and said,
            # on the launch path only, so an ATTACH or a flag's refusal says
            # nothing about a slot it never takes; before the banner and the
            # sync, so a machine at its limit refuses the run with nothing
            # synced or launched.
            pinned = _pinned_on_fleet() if placement is None else None
            # What the run forwards (cassini-ud13): salesagent's hardcoded nine
            # and this repo's own `forward_env` (cassini-evp3), from the
            # caller's shell, else from the profile's secrets file. On the
            # launch path only, as the slot above is, and before the sync, so a
            # file it cannot trust refuses the run with nothing synced or
            # launched. This is runenv.choose's first row.
            fw = _forwarded(
                _run_forwards(prof),
                prof,
                root=root,
                nothing="nothing was synced and no run was launched.",
            )
            if pinned is not None:
                _reserve_pinned(session, pinned, run_id)
            note(f" ☁  FULL RUN — offloading to {host_phrase()}, NOT this Mac.", INFO)
            note(f"    worktree : {root}")
            note(f"    remote   : {host()}:{dest}")
            # cassini-sh0c. THIS banner, and not `test`'s, because `dest` here is
            # `<run root>/<wid>` and the run root is what REMOTE_TEST_BASE
            # overrides. The address line stays copy-pasteable; the provenance sits
            # beside it, exactly as the host's does one line up.
            note(f"    base     : {base_phrase()}", DIM)
            note(_profile_line(root))
            # cassini-u1yn: what this targeted form does NOT grade, in the repo's
            # own words, before anything is synced or launched. Launch only: on
            # ATTACH the caller's args do not describe the run already in flight.
            if prof.targeted_run_note and _targeted_run(args):
                note(f" ⚠  targeted run: {prof.targeted_run_note}", WARN)
            note("═" * 68)
            # Never sync over a live tree — skipped entirely on ATTACH, above.
            try:
                sync_mod.sync_tree(root, base, wid, include=prof.sync_include)
            except lifecycle.DaemonRefused as exc:
                # cassini-yzr3, same as test()'s own sync handler. Exit 2 and NOT
                # run()'s documented 75 (EX_TEMPFAIL), for the identical reason the
                # follow handler at the end of this function already gives up 75:
                # "could not reach the daemon" is one outcome with one code across
                # every command (cassini-i480), and this run in particular never
                # started -- the box's tree is exactly as it was.
                note(f"could not reach the daemon: {exc}", WARN)
                note("nothing was synced and no run was launched.", DIM)
                raise typer.Exit(2) from None
            command = run_argv(prof, args=args, workdir=dest)
            # `fw`, read above, is the precedence's first row, which every
            # lower row loses to (runenv.choose).
            run_suites = _run_suites(args, prof.suites)
            # cassini-9rx5.19: the machine's memory decides whether the box
            # defaults apply, read where placement already read it, else from the
            # unplaced host the way admission will; not read when a table applies.
            machine_env = placement.env if placement is not None else {}
            if machine_env:
                mem_total_gb = None
            elif placement is not None:
                mem_total_gb = placement.mem_total_gb
            else:
                mem_total_gb = _unplaced_mem_total_gb()
            typed = _machine_type_entry(prof, placement)
            chosen = runenv.choose(
                args,
                exported=fw.values,
                machine_env=machine_env,
                type_env=None if typed is None else typed[1].env,
                mem_total_gb=mem_total_gb,
            )
            _note_run_env(chosen, prof=prof, placement=placement, typed=typed, fw=fw)
            forward = chosen.env
            try:
                launched = launch_mod.launch(
                    observer,
                    mutator,
                    kind=labels.Kind.RUN,
                    wid=wid,
                    worktree=repo.worktree_name(root),
                    branch=repo.current_branch(root),
                    base=base,
                    workdir=dest,
                    suites=run_suites,
                    command=command,
                    # cassini-ufe3: a full run never carried the profile's own box
                    # facts (compose_file/service/db/needs_db/env) at all — box_facts()
                    # itself needs exactly one suite, which a full run does not always
                    # have, hence the sibling. env reaches this run's own process
                    # through box.env -> --repo-env -> supervisor.py's full-run branch
                    # ONLY (not duplicated through `forward`, which stays the
                    # salesagent-tuning + explicit-caller-override channel it always
                    # was — cassini-evp3 widened WHICH names that channel reads from
                    # the caller's shell, via `prof.forward_env` above, but not what
                    # it is for).
                    box=box_facts_for_run(prof, run_suites),
                    required_services=prof.required_services,
                    provisioning_services=prof.provisioning_services,
                    idle_timeout_minutes=prof.idle_timeout_minutes,  # cassini-2i57.62, for the fleet's controller
                    project=prof.name or None,
                    billing_identity=fleet_service.user_billing_identity(),
                    forward=forward,
                    # cassini-9rx5.43: the id placement reserved the run's slot
                    # under, or a run pinned to a fleet machine did
                    # (cassini-2i57.59), so its supervisor adopts that
                    # reservation. A run pinned anywhere else gets one minted.
                    run_id=(
                        run_id if (placement is not None and not placement.in_flight) or pinned is not None else None
                    ),
                    # cassini-2i57.22: and the limit that reservation was admitted against, which
                    # its supervisor takes its slot against too; a run pinned outside the fleet
                    # carries none, and the box's cap decides.
                    machine_max_runs=(
                        placement.chosen.machine.max_runs
                        if placement is not None and placement.chosen is not None
                        else pinned.limit
                        if pinned is not None
                        else None
                    ),
                )
            except lifecycle.DaemonRefused as exc:
                # cassini-yzr3. The tree was synced a few lines up, so the box's copy
                # is current -- but nothing is running, which is why this says so
                # rather than reusing the sync handler's wording.
                note(f"could not reach the daemon: {exc}", WARN)
                note("the tree was synced, but no run was launched.", DIM)
                raise typer.Exit(2) from None
            except sync_mod.RemoteNotReady as exc:
                # cassini-qwv9, same site: the box-readiness check start_run() now
                # does right beside verified_daemon() -- same exit 2.
                note(f"{exc}", WARN)
                note("the tree was synced, but no run was launched.", DIM)
                raise typer.Exit(2) from None
            name, own_run_id = launched.name, launched.run_id
            if pending is not None:
                pending.completed(own_run_id)
            note(f"    run {own_run_id} handed to supervisor on {host_phrase()}", INFO)
            note(f"{DIM}supervisor {name}{END}")
            # Launched as itself, so its supervisor adopts the reservation.
            # Onto another launch of this worktree already up (start_run's
            # same-worktree race), it is not adopted, and the hold hands it
            # back (cassini-9rx5.43 review).
            if own_run_id == run_id:
                held.adopted()

    if detach:
        if name:
            note(" ▸  DETACHED (default) — launched, not waiting.", INFO)
            note("    ⚠  this means LAUNCHED, not passed — nothing about the result is known yet.", WARN)
        else:
            note(" ▸  ATTACHED — nothing new was launched.", INFO)
        note(f"    check on it / pull results:  cassini status {wid}   ·   cassini fetch {wid}", DIM)
        raise typer.Exit(0)

    # Non-detached: block + stream, then the box's OWN exit code decides
    # completion — never whether the local streamer survived (this is the
    # false-green this whole area exists to prevent). `follow_supervisor`
    # already refuses to replay a finished run's own output as this one's.
    #
    # kind=labels.Kind.RUN on the ATTACH path (name is None here): this call
    # already established a RUN-kind supervisor is live via state.is_live(
    # kind=labels.Kind.RUN) above, and was discarding that fact by the time it
    # reached follow_supervisor() — unscoped, a concurrent TEST slice sharing
    # this wid could silently hijack a full run's own blocking follow via the
    # old ids[0] fallback (cassini-0xop). Harmless on the launch path (name is
    # never None there, so `container=` always wins and `kind` is ignored).
    try:
        rc = follow_mod.follow_supervisor(observer, wid, container=name, kind=labels.Kind.RUN)
    except follow_mod.Unobserved as exc:
        # RUN_HELP's own documented contract for `cassini run` (unlike
        # `test()`'s exit 2) is 75 (EX_TEMPFAIL): ambiguous/incomplete, never a
        # fabricated 0 and never the suite's own code, because there is no
        # suite code to report.
        _exit_if_reclaimed(wid)
        note(f"{exc}", WARN)
        note("check the box directly:  cassini status", DIM)
        raise typer.Exit(75) from None
    except follow_mod.ProvisioningStuck as exc:
        note(f"{exc}", WARN)
        raise typer.Exit(75) from None
    except lifecycle.DaemonRefused as exc:
        # cassini-4b97: same gap cassini-mni9 already closed for
        # containers()/logs()/follow() -- follow_supervisor() reaches the
        # daemon repeatedly with no exception handling of its own around a
        # genuine handshake refusal. Exit 2 (not 75, RUN_HELP's own
        # ambiguous/incomplete code above) per cassini-i480's precedent:
        # "could not reach the daemon" must stay distinguishable from every
        # other outcome across every command, not just this one's own.
        _exit_if_reclaimed(wid)
        note(f"could not reach the daemon: {exc}", WARN)
        raise typer.Exit(2) from None

    note(f"{DIM}run exit={rc}{END}")
    # The same "resolve the run -> reconcile() -> exit_code_for_report" tail
    # `fetch()` already is — reconcile() pulls results and prints the summary.
    # Shared with `cassini test` since cassini-c5h1, so the two commands differ
    # only in the command they hand launch.launch(), which is what they have
    # always claimed. `own_run_id` is None on the ATTACH path, where recency is
    # the only question this invocation can ask.
    raise typer.Exit(reconcile_and_grade(observer, wid, dest, rc, own_run_id=own_run_id))


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    add_help_option=False,
)
def top(ctx: typer.Context) -> None:
    """Live box monitor. NOT a passthrough to `sa-top` (cassini-59s.2) —
    `bin/sa-top` is a legacy-name SHIM that execs `cassini top`, the
    opposite dependency direction this docstring used to claim. --once/
    --history run `cassini.top`'s own module in-process (a plain import,
    not a subprocess); the interactive view redirects to `cassini stats`
    in-process too (591874b, cassini-zky/cassini-03k.41). Nothing here
    execs an external binary by any name.

    `cassini top --help` prints THIS help and exits (same reasoning as `run`).
    """
    if any(a in ("-h", "--help") for a in ctx.args):
        print(TOP_HELP)
        raise typer.Exit(0)
    if "--once" in ctx.args or "--history" in ctx.args:
        # Machine-readable contracts (external scripts pipe --once; --history
        # has no stats equivalent at all) — top.py's own implementation,
        # unchanged, so nothing consuming either breaks.
        from cassini import top as top_module

        sys.argv = ["cassini top", *ctx.args]
        top_module.main(daemon.observer())  # noqa: TID251
        return

    # Interactive live view retired in favor of `cassini stats`
    # (cassini-zky / cassini-03k.41): same run data — top.rows()/
    # LIVE_COLUMNS, reused by stats_app.py, not re-derived — rendered by
    # textual instead of a hand-rolled Rich Live loop, which is what gives
    # it the live 'a' toggle for finished runs that cassini-zky asked for
    # and top's own loop has no keyboard-input mechanism to offer without
    # duplicating the raw tty/termios handling stats_app.py already does.
    note("cassini top's live view now runs as `cassini stats` (same data; 'a' toggles finished runs).", DIM)
    from cassini import stats_app

    sys.argv = ["cassini stats", *ctx.args]
    stats_app.main(daemon.observer(), daemon.mutator())  # noqa: TID251


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    add_help_option=False,
)
def stats(ctx: typer.Context) -> None:
    """Box health — load, memory, disk, Docker's build cache. Not per-run.

    `cassini top` answers "what is my run doing"; this answers "is the box
    itself okay". Separate command, separate module: `cassini top` is
    untouched by this one (cassini-03k.41's scope boundary).

      cassini stats                watch, refresh every 5s
      cassini stats --once         print one JSON snapshot and exit
    """
    if any(a in ("-h", "--help") for a in ctx.args):
        print(STATS_HELP)
        raise typer.Exit(0)
    from cassini import stats_app as stats_module

    sys.argv = ["cassini stats", *ctx.args]
    stats_module.main(daemon.observer(), daemon.mutator())  # noqa: TID251


def _reclaimed(wid: str, *, run_id: str | None = None) -> ReconcileReport | None:
    """The report for a run whose fleet server its provider reclaimed
    (cassini-9rx5.22), or None when it was not, or no fleet can tell.

    Asks the provider's listing about the host this process reads, before
    anything reads that host: the machine is gone, and a poll of it could
    only time out into "could not reach the daemon", which reads like a
    fault rather than a known event. Never a test failure: nothing was
    graded, so `outcome` and `exit_code` stay None.
    """
    if not fleet_service.configured():
        return None
    try:
        why = fleet_service.reclaimed(host(), wid=wid, run_id=run_id)
    except fleet_service.ControllerError as exc:
        note(f"could not read controller reclaim evidence: {exc}", WARN)
        return None
    if why is None:
        return None
    report = ReconcileReport(
        wid=wid,
        run_id=run_id,
        state=ReconcileState.RECLAIMED,
        exit_code=None,
        outcome=None,
        cause=why,
        reports=None,
    )
    note(wid)
    note(f"host   : {host_phrase()}", DIM)
    note(f"state  : {report.state.value} — {report.cause}", WARN)
    note("         this is not a test failure: nothing was graded. Run it again with `cassini run`.", DIM)
    return report


def _machine_boot_id() -> str | None:
    """The boot id of the machine this process reads (`reclaim.BOOT_ID_PATH`),
    or None when it cannot be read. A fact of the machine's current boot, not
    of any run: a reclaim record is about runs by their own ids, and this only
    says whether the boot that wrote it is still the one running."""
    try:
        return sync_mod.read_remote(reclaim.BOOT_ID_PATH).decode("utf-8", "replace").strip() or None
    except Exception:  # noqa: BLE001 -- an unreadable boot id vouches for no record
        return None


def _reclaimed_by_its_machine(
    wid: str, dest: str, run_id: str | None, slice_report: str | None, kind: labels.Kind | None
) -> ReconcileReport | None:
    """The report for a run its machine's reclaim watcher ended inside its
    provider's notice (cassini-2i57.30), or None when the machine's record
    does not name it.

    The watcher writes `reclaim.RECORD_NAME` beside the run directories, and
    only then kills each live supervisor, so a run whose supervisor exited
    with no record of its own finds why here. The machine still answers for
    the rest of the notice, not for long, so what the run left is pulled now,
    through the one pull every finished run takes. Never a test failure:
    nothing was graded, `outcome` and `exit_code` stay None, and the exit is
    fleet/exits.py's RETRY (exit_code_for_report).

    The record counts only while the machine is in the boot it names
    (`reclaim.BOOT_ID_PATH`, read only once the record names the run), and a
    match by worktree only for a run of the same `kind` (the review of
    e5d68ae).
    """
    record = _remote_manifest_payload(posixpath.join(posixpath.dirname(dest), reclaim.RECORD_NAME))
    notice = reclaim.read(record)
    kind_value = kind.value if kind else None
    ended = notice.ended(wid, run_id, kind_value, _machine_boot_id) if notice is not None else None
    if notice is None or ended is None:
        return None
    try:
        pulled = results.pull_reports(dest, repo.repo_root(), slice_report=slice_report, wid=wid)
        landed = pulled.reports or pulled.slice_report is not None
    except lifecycle.DaemonRefused as exc:
        note(f"could not reach the daemon: {exc}", WARN)
        landed = False
    cause = notice.cause(host())
    note(f"state  : {ReconcileState.RECLAIMED.value} — {cause}", WARN)
    note("         this is not a test failure: nothing was graded. Run it again with `cassini run`.", DIM)
    note(f"results: {'pulled what the run left' if landed else 'nothing arrived'}", DIM)
    return ReconcileReport(
        wid=wid,
        run_id=ended.run_id or run_id,
        state=ReconcileState.RECLAIMED,
        exit_code=None,
        outcome=None,
        cause=cause,
        reports=None,
    )


def _exit_if_reclaimed(wid: str) -> None:
    """When following a run loses its machine because the provider reclaimed
    it (cassini-9rx5.22), say so and exit 75, `cassini run`'s "retry" code
    (fleet/exits.py's RETRY), instead of reporting an unreachable daemon."""
    if _reclaimed(wid) is not None:
        raise typer.Exit(fleet_exits.RETRY)


@contextlib.contextmanager
def _archived_run(per_run: PerRun, *, controller_fallback: bool = False) -> Iterator[fleet_service.ArchivedRun | None]:
    """A completed copy of the exact requested run, locally or on its controller."""
    run_id = per_run.run_id
    if not run_id:
        yield None
        return
    try:
        lookup = (
            fleet_service.archived_run(per_run.wid, run_id, controller_fallback=True)
            if controller_fallback
            else fleet_service.archived_run(per_run.wid, run_id)
        )
    except (fleet_service.FleetConfigError, fleet_service.ControllerError) as exc:
        note(f"could not read the results archive configuration: {exc}", WARN)
        yield None
        return
    with lookup as found:
        yield found


def _preparation_failure_report(id_: str | None) -> ReconcileReport | None:
    """A durable preparation failure terminates a waiter without claiming a test verdict."""
    if runtime.host_source() == runtime.HOST_ENV:
        return None
    try:
        prepared = _preparation_for(id_)
    except model.AmbiguousRunKey as exc:
        raise _refused(exc) from None
    if prepared is None or prepared.phase != "failed":
        return None
    report = ReconcileReport(
        prepared.wid,
        prepared.run_id,
        ReconcileState.FINISHED,
        2,
        Outcome.PROVISIONING_FAILED,
        prepared.cause or f"preparation stopped before supervisor handoff; see {prepared.log_path}",
        None,
    )
    note(f"run    : {prepared.run_id}", DIM)
    note(f"state  : finished — {report.cause}", WARN)
    return report


def _pending_run_report(id_: str | None) -> ReconcileReport | None:
    """Report a live local launch before a supervisor exists to be polled.

    The preparation's kernel lock proves a launcher is still working. A
    launch record for that same run means handoff already happened, so the
    ordinary remote lookup wins. Prefixes shared by an older launch and a
    new preparation are ambiguous, just as two recorded launches are.
    """
    if runtime.host_source() == runtime.HOST_ENV:
        return None
    try:
        recorded: model.RunKey | None = None
        asked: str | None = None
        if id_ is None:
            pending = fleet_service.pending_run(wid=worktree_id(repo.repo_root()))
        else:
            key = model.RunKey.parse(id_)
            asked = key.run_id or id_
            if key.run_id is not None:
                record = launchstamp.complete(key.wid, key.run_id)
                recorded = model.RunKey(key.wid, record.run_id) if record is not None else None
            else:
                recorded = launchstamp.find(id_)
            if recorded is not None and recorded.run_id == asked:
                return None
            pending = (
                fleet_service.pending_run(key.run_id, wid=key.wid) if key.run_id else fleet_service.pending_run(id_)
            )
            if pending is None and key.run_id is None and recorded is None:
                pending = fleet_service.pending_run(wid=id_)
        if pending is None:
            return None
        launched = launchstamp.complete(pending.wid, pending.run_id)
        if launched is not None and launched.run_id == pending.run_id:
            return None
        if recorded is not None and pending.run_id != asked:
            raise model.AmbiguousRunKey(
                model.RunKey("recorded or preparing worktrees", asked),
                [str(recorded), str(model.RunKey(pending.wid, pending.run_id))],
            )
    except model.AmbiguousRunKey as exc:
        raise _refused(exc) from None

    where = f" on {pending.host}" if pending.host else " for fleet placement"
    cause = f"the local launcher is preparing{where}; the supervisor has not started yet"
    report = ReconcileReport(
        wid=pending.wid,
        run_id=pending.run_id,
        state=ReconcileState.RUNNING,
        exit_code=None,
        outcome=None,
        cause=cause,
        reports=None,
    )
    note(pending.wid)
    note(f"run    : {pending.run_id}")
    note(f"state  : {report.state.value} — {cause}", INFO)
    return report


@app.command()
def status(
    id_: str = typer.Argument(
        None,
        metavar="ID",
        help="Run id or prefix, sa-<hash>, or wid:run_id from stats/top; default: this worktree's run.",
    ),
    json_: bool = typer.Option(
        False,
        "--json",
        help="Print the structured record (cassini-zoq2) to stdout, additive beside the usual stderr prose.",
    ),
) -> None:
    """Is a `cassini run` active for this worktree (or a given id) — reconciles.

    If the box recorded a finished run, this pulls the results (idempotent —
    cheap incremental rsync) and prints the real summary, whether or not the
    process that launched the run is still around to have told you itself.
    Safe to call any number of times, whether the run just finished, finished
    an hour ago, or is still going (in which case this just shows `state  :
    running`).

    To WAIT on a run, poll `--json` and read `.state` from stdout rather than
    grepping the human line. Stop only for finished, displaced or reclaimed;
    keep polling on running or unknown (cassini-03fd).

      while :; do
        record=$(cassini status --json ID) || :
        case "$(printf '%s' "$record" | jq -r .state)" in finished|displaced|reclaimed) break;; esac
        sleep 60
      done

    The process exit code cannot drive that loop on its own -- it is narrowed
    to FINISHED (see below), so running, unknown, and a finished-and-passed run
    all exit 0 and are indistinguishable from each other by exit code alone.

    This exists because nothing about "did it finish, and what happened"
    should depend on a local process having survived to tell you — a
    detached run's own local viewer routinely doesn't (closed pipe, TaskStop,
    a timeout): `reconcile()` below, reading the daemon and the run's own
    manifest, is what's authoritative — not a local file.

    `cassini fetch` is this exact command under a second name (cassini-ngwr:
    the two used to be independent, byte-identical copies of this body that
    could only drift silently against each other -- now there is one
    implementation, registered under both names, so that can't happen again).
    """
    # Both preparation lookups may load this worktree's profile to derive
    # its id. Refuse a broken profile before selecting or reading a machine.
    try:
        preparing = _pending_run_report(id_)
        if preparing is None:
            preparing = _preparation_failure_report(id_)
    except profile.ProfileError as exc:
        typer.echo(f"invalid cassini profile: {exc}", err=True)
        raise typer.Exit(2) from None
    if preparing is not None:
        if json_:
            print(json.dumps(preparing.as_dict()))
        if preparing.exit_code is not None:
            raise typer.Exit(exit_code_for_report(preparing, preparing.exit_code))
        return
    # The machine the run is on, then the one reader this invocation builds
    # (cassini-ry7g.3), for the poll and every fallback reconcile() makes.
    # An explicit host skips the preparation lookups, so this may be the
    # first preamble that derives the worktree id from its profile.
    try:
        per_run = _per_run(id_)
    except profile.ProfileError as exc:
        typer.echo(f"invalid cassini profile: {exc}", err=True)
        raise typer.Exit(2) from None
    wid = per_run.wid
    with _archived_run(per_run) as archived:
        if archived is not None:
            report = reconcile(
                per_run.observer,
                wid,
                str(archived.path),
                requested_run_id=archived.record.run_id,
                archived=archived,
            )
        else:
            # cassini-9rx5.22: a reclaimed fleet server is answered from its
            # provider's listing, before the poll below reads a machine that is gone.
            reclaimed = _reclaimed(wid, run_id=per_run.run_id)
            if reclaimed is not None:
                report = reclaimed
            else:
                # Tolerant: reconcile() below prints the honest "state  : unknown — could
                # not reach the daemon" line for an unreadable box, which is a better
                # message than a traceback from here.
                run, dest, polled, asked = per_run.target()
                _note_other_runs(wid, run, id_, polled)
                report = reconcile(
                    per_run.observer,
                    wid,
                    dest,
                    started=(run.supervisor.started_at if run and run.supervisor else None),
                    run=run,
                    # The COMPLETED id, not the typed one (cassini-c7vj): the RUN column
                    # shows a prefix, and reconcile() compares and verifies by full id.
                    requested_run_id=asked,
                    polled=polled,
                )
    if report.state in (ReconcileState.UNKNOWN, ReconcileState.RECLAIMED):
        with _archived_run(per_run, controller_fallback=True) as recovered:
            if recovered is not None:
                note("recovering completed results from the fleet archive", INFO)
                report = reconcile(
                    per_run.observer,
                    wid,
                    str(recovered.path),
                    requested_run_id=recovered.record.run_id,
                    archived=recovered,
                )
    if json_:
        # top.as_json()'s own precedent: additive, printed to stdout, the
        # prose above is unchanged on stderr -- a script or agent can pipe
        # this without disturbing a human reading the same invocation.
        print(json.dumps(report.as_dict()))

    # cassini-ihks: the diagnosis reaches this command's OWN exit code.
    #
    # cassini-n2kh built exit_code_for_report() so a caller keying on the
    # process exit code alone could tell a provisioning failure from a real
    # test failure, and cassini-armt extended it so a run that graded nothing
    # could never hand back the one code that means "the suite passed". Both
    # landed at exactly ONE call site: non-detached `cassini run`. But
    # --detach is the DEFAULT, and a detached caller polls with THIS command,
    # which returned None and therefore exited 0 for every outcome it had just
    # finished diagnosing in prose. The reported incident is precisely that
    # gap: prose saying "produced no suite reports", exit code saying 0.
    #
    # Narrowed to FINISHED, deliberately. RUNNING has no verdict yet and
    # UNKNOWN means this reading is not a statement about the box at all
    # (an unreachable daemon, a manifest that could not be re-read) -- turning
    # either into a nonzero exit would make polling a live run in a `set -e`
    # loop abort on a run that is doing nothing wrong. This is not a new
    # convention: it is `cassini run`'s existing one, reaching the command a
    # detached caller actually uses.
    if report.state is ReconcileState.FINISHED and report.exit_code is not None:
        raise typer.Exit(exit_code_for_report(report, report.exit_code))


# `fetch` is not a second implementation (cassini-ngwr): it used to be a
# byte-identical COPY of status()'s body -- 1,949 chars of ast.dump, same
# signature, differing only in docstring -- which is exactly the shape that
# lets the two drift apart silently the next time only one of them gets
# fixed. Registering the SAME function under a second command name makes
# that impossible: there is nothing left to drift.
fetch = app.command("fetch")(status)


@app.command()
def containers(
    id_: str = typer.Argument(
        None, metavar="ID", help="Run id or prefix, sa-<hash>, or wid:run_id; default: this worktree's."
    ),
) -> None:
    """Every container belonging to this run — including the ones with no cassini label.

    The same canonical lookup `cassini kill` uses, so what this lists is exactly
    what would be stopped. That is the point: the advice an operator was given
    for years was `docker ps --filter label=cassini.wid=<id>`, which shows the
    supervisor and hides the five-to-seven compose containers actually holding
    the box, because `docker compose` creates them inside the run and they carry
    none of our labels (cassini-8uii, operator-facing half).

    Each row says HOW the container was reached, because that decides what may
    be done to it: `label` and `workdir` members are ours beyond doubt, while a
    `project` member merely shares a compose project name — and that name is not
    cassini's to own (test-stack.sh exports `adcp-test-$$`), so it is reported
    and never removed.
    """
    # The machine the run is on first (cassini-9rx5.12): the completion below
    # polls the host this process reads.
    per_run = _per_run(id_)
    wid = per_run.wid
    # The RUN column shows a prefix of the run id; containers_for's label
    # filter matches exactly, so it is completed against one poll first
    # (cassini-c7vj). A bare wid asks nothing more of the box than before.
    run_id = per_run.completed_run_id()
    try:
        found = state.containers_for(per_run.observer, wid, run_id=run_id)
    except lifecycle.DaemonRefused as exc:
        # cassini-mni9: containers_for() reaches the daemon through
        # find_supervisor()/daemon.Observer several times over, with no
        # exception handling of its own around a genuine handshake refusal
        # (identity roadmap step 3a, cassini-4ly5) -- before that, an
        # unreachable box degraded silently here (check=False swallowing a
        # nonzero exit), same as every other read-side command this ticket
        # closes the gap for. Honest report, not a traceback.
        note(f"could not reach the daemon: {exc}", WARN)
        raise typer.Exit(2) from None

    if not found.members:
        note(f"nothing on the box for {wid}", DIM)
        return

    from cassini.top import kind_from_workdir_label

    note(f"{wid}" + (f" (run {run_id})" if run_id else ""), INFO)
    # KIND alongside the state each row already carried (cassini-7950). This
    # listing is what an operator reads before deciding what to kill, and a
    # supervisor row that says `running` but not whether it owns a slice or a
    # full run is exactly the entry the reported cleanup table mis-added.
    for m in found.supervisors:
        state_ = "running" if m.running else "exited "
        note(
            f"  supervisor  {m.id}  {state_}  {kind_from_workdir_label(m.workdir):5}  "
            f"run={m.run_id or '?'}  {m.workdir or '(no workdir label)'}",
            DIM,
        )
    for m in found.stack:
        state_ = "running" if m.running else "exited "
        note(
            f"  stack       {m.id}  {state_}  {kind_from_workdir_label(m.workdir):5}  "
            f"via={m.reach.value:8} {m.service or ''}",
            DIM,
        )
    for c in found.conflicts:
        note(
            f"  CONFLICT    {c.id}  a live sibling {kind_from_workdir_label(c.workdir)} run "
            f"shares {c.workdir or '(unknown)'}",
            WARN,
        )

    unowned = [m for m in found.stack if not m.removable]
    if unowned:
        note(
            f"{len(unowned)} container(s) share this compose project but were created outside "
            f"this worktree's roots — listed, never removed.",
            DIM,
        )


# cassini-5kxe: the predicate cassini-souh introduced here now lives in
# state.py as `state.run_work_still_live()`, unchanged in behaviour. It moved
# because main.py is the top of the import graph and stats_app.py's TUI kill
# needed the SAME re-poll -- it could not import this module, so it went
# without one and reproduced souh's defect verbatim. Two consumers, one
# predicate, in the module that owns liveness reads.


# How `cassini kill` voices each line of a kill's verdict (cassini-zz1l). The
# tone is the verdict's; the colour is this channel's.
_TONE_COLOUR = {kill_mod.Tone.DONE: PASS, kill_mod.Tone.DETAIL: DIM, kill_mod.Tone.WARNING: WARN}


@app.command()
def kill(
    id_: str = typer.Argument(
        None,
        metavar="ID",
        help="Run id or prefix, sa-<hash>, or wid:run_id from stats/top; default: this worktree's run.",
    ),
    all_: bool = typer.Option(False, "--all", help="Every run of the worktree, not just the reported one."),
    force: bool = typer.Option(False, "--force", help="Remove the compose stack even if a live sibling shares it."),
) -> None:
    """Kill an in-flight `cassini run`: its supervisor, then its compose stack.

    Scoped to the run `cassini status` reports, NOT to every run of the
    worktree (cassini-gm1: `cassini kill <wid>` stopped a full run you did not
    mean to touch, because a worktree carries concurrent runs and the wid is
    shared by all of them). `--all` is the old behaviour, asked for explicitly;
    a `wid:run_id` argument scopes to one run, as the stats TUI's 'k' key does.

    Located by LABEL (`cassini.owner`/`cassini.role`/`cassini.wid`), not by
    a process session — the old `setsid bash` payload this replaced is gone,
    and pgrep-based session killing went with it. Also reaps the run's own
    compose stack (postgres/proxy/server-gw*), which used to outlive this
    command entirely: three kill attempts left 13 orphaned containers that
    had to be `docker rm -f`'d by hand on the shared box (cassini-2g5) — and
    which, until cassini-fudf, was still unreachable whenever the supervisor
    had exited or carried no workdir label.

    If the scoped attempt finds no supervisor/work of its own run_id but the
    daemon still reports the wid live, and no OTHER run's supervisor explains
    that (no `conflicts`), this falls through to one more attempt unscoped by
    run_id before giving up (cassini-fca5) — the scope picked above can be
    stale without the work itself being gone, and the old behaviour told the
    caller to "retry" a query whose answer could never change.
    """
    preparing = _pending_run_report(id_)
    if preparing is not None:
        try:
            canceled = fleet_service.cancel_preparation(preparing.run_id, wid=preparing.wid)
        except fleet_service.CancellationPending as exc:
            note(str(exc), WARN)
            raise typer.Exit(75) from None
        if canceled is not None:
            note(f"preparation canceled for run {canceled.run_id}; its local worker has stopped.", INFO)
            server = fleet_service.preparation_server(canceled)
            if server is not None:
                note(f"server cleanup: cassini fleet kill {server} --force --no-archive", WARN)
            else:
                note(
                    "a provider create may still finish; inspect cassini fleet status for the server to clean up.", WARN
                )
            if not all_:
                return
            id_ = preparing.wid
    # The machine the run is on, then the one reader this invocation builds
    # (cassini-ry7g.3): the polls that scope the kill below and the kill's own
    # lookups.
    per_run = _per_run(id_)
    wid, observer = per_run.wid, per_run.observer
    # A composite id (the RUN column's wid:run_id, cassini-qf6) scopes the
    # kill to that ONE run, same as the stats TUI's per-row 'k' key -- a
    # bare wid (or none, the default) still means "kill this worktree's
    # run(s)", unchanged.
    #
    # Completed against one poll first (cassini-c7vj): the RUN column shows a
    # prefix of the run id, and kill_supervisor's label filter matches the run
    # id exactly, so the prefix scoped the kill to a run no container carries.
    # A prefix two runs share is refused rather than resolved to either: this
    # is the write path, and it must not pick which run to stop. Not wrapped
    # in a tolerant except: an unreadable box raises here exactly as the
    # latest_of() poll just below always has, so a typed prefix never reaches
    # the unscoped escalation further down.
    run_id = per_run.completed_run_id()
    # One way to kill, because there is one way to launch. The pgrep fallback
    # that used to sit here searched for `.sa-run.sh` — an artefact deleted with
    # the payload, so nothing writes it and the branch could never fire. It was
    # the third instance of the same shape (the ATTACH heuristic and the follow
    # fallback were the others): a fallback kept because removing it felt
    # riskier than leaving it, long after it stopped being able to match.
    if run_id is None and not all_:
        # Narrow to the run `cassini status` reports, unless told otherwise.
        latest = latest_of(state.list_runs(observer).runs, wid)
        if latest is not None:
            run_id = latest.run_id
    # The kill and everything it came to are ONE record, built where the kill
    # happens (kill.kill_run, cassini-zz1l): the scoped kill, cassini-souh's
    # unscoped widening when it left work in flight, cassini-fca5's unscoped
    # retry when it found nothing while the wid still reads live, and the final
    # "did it stop" re-poll. This command used to run all of that itself, and
    # the stats TUI ran its own copy; they drifted. What is left here is the
    # channel: each line of the verdict through note(), and the exit code.
    killed = kill_mod.kill_run(
        observer,
        daemon.mutator(),  # noqa: TID251
        wid,
        run_id=run_id,
        force=force,
        before_widening=lambda text: note(text, _TONE_COLOUR[kill_mod.Tone.DETAIL]),
    )
    verdict = killed.verdict
    for tone, text in verdict.lines:
        note(text, _TONE_COLOUR[tone])
    # cassini-souh's invariant, decided by the verdict: exit success only when
    # the worktree has actually stopped reading as in flight (or a leftover
    # stack was cleared), never on what the kill merely attempted.
    if not verdict.ok:
        raise typer.Exit(1)


if __name__ == "__main__":
    # No self-elevation. It exec'd `su - claudeuser`, a user that does not exist
    # on this box and never will — verified: the only non-system accounts are
    # ubuntu and sacirunner. Under rootless there is nothing to elevate TO: a
    # container's files are already owned by whoever invoked docker.
    app()


@app.command()
def follow(
    id_: str = typer.Argument(
        None, metavar="ID", help="Run id or prefix, sa-<hash>, or wid:run_id from stats/top; default: this worktree's."
    ),
    container: str = typer.Option(None, "--container", help="Exact supervisor container to follow."),
) -> None:
    """Stream an in-flight supervisor run's logs, then exit with its code.

    What the wrapper's ATTACH branch needs. It previously tailed `.sa-run.log`
    and polled `.sa-run.exit`, which only the old payload writes — so once
    ATTACH could see supervisor runs it could not follow them.

    WHICH run is decided by `latest_of`, the same function `status` and `fetch`
    ask (cassini-zn0). Left to itself, `follow_supervisor(wid)` takes `ids[0]`
    of a wid-filtered docker query — and since a `cassini test` slice and a
    `cassini run` from one worktree carry the same cassini.wid, that is an
    arbitrary choice between two live supervisors. Three commands answering
    "this worktree's run" from two different definitions is the disease this
    module keeps finding; the fix for `status` is not a fix while `follow`
    keeps its own.

    `--container` still wins, and the fallback when no run is found is the old
    path unchanged — which is what returns 127 for the wrapper.

    A caller-supplied `wid:run_id` (the RUN column's own shape, cassini-qf6)
    that no longer matches what `latest_run_or_unknown` resolves gets the same
    loud warning `status`/`fetch` give (cassini-d7v6 symptom B) before this
    streams — otherwise it would silently follow a DIFFERENT run's log and
    exit with ITS code, unannounced.
    """
    per_run = _per_run(id_)
    wid, observer = per_run.wid, per_run.observer
    if not container:
        # The NAMED run when the box can still show it, exactly as status and
        # fetch do (cassini-dc24). Following by recency while the caller had
        # named a run was the same defect those two had, and fixing it there
        # and not here would have left the sibling site this ticket's own
        # codebase scan listed.
        run, _dest, _polled, wanted = per_run.target()
        # `wanted` is the caller's run id COMPLETED (cassini-c7vj): compared
        # as typed, the RUN column's prefix never equalled the full id of the
        # very run it named, and this warned about a run it was following.
        if wanted and run is not None and run.run_id and run.run_id != wanted:
            note(
                f"⚠ SUBJECT CHANGED: you asked to follow run {wanted}, but the run "
                f"reported for {wid} is {run.run_id} — following THAT one; the run you "
                "asked about is no longer one the box can show.",
                WARN,
            )
        # short_id, not a name: it is the one identity a container always has,
        # and `docker logs` takes it. Only a RUNNING supervisor — following an
        # exited one replays a finished run's output and returns its exit code
        # (cassini-03k.16), which is the refusal follow_supervisor's own
        # running_only default already encodes.
        sup = run.supervisor if run is not None else None
        if sup is not None and sup.running:
            container = sup.short_id
    try:
        raise typer.Exit(follow_mod.follow_supervisor(observer, wid, container=container))
    except follow_mod.Unobserved as exc:
        note(f"{exc}", WARN)
        raise typer.Exit(2) from None
    except follow_mod.ProvisioningStuck as exc:
        # Distinct from 2 (Unobserved, "could not read a result at all") on
        # purpose: this IS a read result — cassini gave up waiting on one it
        # could read perfectly well. The run itself is untouched (cassini-afyh):
        # nothing here kills it, this only stops OUR OWN wait.
        note(f"{exc}", WARN)
        raise typer.Exit(3) from None
    except lifecycle.DaemonRefused as exc:
        # cassini-mni9: follow_supervisor() reaches the daemon repeatedly
        # (resolve_supervisor()/daemon.Observer, the streamed `logs -f` calls,
        # the final `inspect`) with no exception handling of its own around a
        # genuine handshake refusal (identity roadmap step 3a, cassini-4ly5).
        # Distinct from both codes above: this is neither "no result at all"
        # nor "a result we gave up waiting on" -- the daemon refused to even
        # be asked. Reported the same honest way reconcile() already does for
        # status/fetch, not a traceback.
        note(f"could not reach the daemon: {exc}", WARN)
        raise typer.Exit(4) from None


@app.command()
def logs(
    id_: str = typer.Argument(
        None, metavar="ID", help="Run id or prefix, sa-<hash>, or wid:run_id from stats/top; default: this worktree's."
    ),
) -> None:
    """A run's own stdout/stderr — from the daemon while any trace of the
    container survives, or from the durable copy the supervisor itself
    persisted otherwise (cassini-sk6l).

    `follow` refuses on purpose to replay an EXITED container's log
    (cassini-03k.16 — presenting a finished run's output as a live one's),
    which is right for a live follow and leaves an ordinary FINISHED run
    with nothing to show for it once its process moves on. This asks the
    daemon first — RUNNING or merely exited-but-not-yet-reaped both answer,
    and neither is a live result to confuse with another run's, so there is
    nothing here for cassini-03k.16 to protect against. Only when the daemon
    has genuinely nothing left — the container has been reaped or removed —
    does this fall back to the box-side file supervisor.run()'s full-run
    path tees the suite's own output into as it happens
    (workdir/supervisor.SUPERVISOR_LOG_NAME), which is what survives a reaped
    container when nothing else does: the live report that prompted this
    ticket found a run genuinely healthy on the box with `docker logs`, and
    the one this ticket's own corroboration describes found an exited run
    with an empty results dir and NOTHING else retrievable through any
    cassini subcommand.

    A slice's own output is not yet teed to that file (supervisor.py's own
    scope note on _tee_command) — for a reaped slice, only the daemon leg
    below can still answer.

    cassini-ihks: when a run id is known, the persisted leg reads THAT RUN'S
    OWN file and refuses when there is none, instead of following the shared
    `SUPERVISOR_LOG_NAME` pointer to whichever run of this worktree happened to
    finish last. And every output — from either leg — is headed with the run id
    and the source it is actually being served from, so a future recurrence of
    cross-run leakage is visible in the output itself rather than only to
    someone who notices two runs' tox timings match to the hundredth of a
    second.
    """
    # The machine the run is on first (cassini-9rx5.12), then one reader for
    # this invocation's poll, its lookup and its dump.
    per_run = _per_run(id_)
    wid, observer = per_run.wid, per_run.observer
    # `wanted` is the caller's run id COMPLETED to the full id (cassini-c7vj):
    # resolve_supervisor's label filter matches exactly.
    run, dest, _polled, wanted = per_run.target()
    # The run_id to narrow the daemon query by: whichever the caller actually
    # named, else whichever `resolve_target` resolved for this worktree —
    # never left bare-wid on a worktree that has resolved a specific run,
    # which is how a bare wid could still land on SupervisorCount.MANY when
    # there is really only the one this invocation is about.
    run_id = wanted or (run.run_id if run is not None else None)

    try:
        match = state.resolve_supervisor(observer, wid, running_only=False, run_id=run_id)
    except lifecycle.DaemonRefused as exc:
        # cassini-mni9: resolve_supervisor() reaches the daemon through
        # find_supervisor()/daemon.Observer with no exception handling of its
        # own around a genuine handshake refusal (identity roadmap step 3a,
        # cassini-4ly5) -- before that, an unreachable box degraded silently
        # here (check=False swallowing a nonzero exit). Honest report, not a
        # traceback.
        note(f"could not reach the daemon: {exc}", WARN)
        raise typer.Exit(2) from None
    if match.count is state.SupervisorCount.MANY:
        note(
            f"⚠ {len(match.ids)} supervisors share wid {wid} ({', '.join(match.ids)}) — cannot tell which "
            "one's log to show without a container id, a run_id, or a kind. Narrow with "
            "`cassini status`/`cassini stats`.",
            WARN,
        )
        raise typer.Exit(2)
    if match.count is state.SupervisorCount.ONE:
        # Not `follow_supervisor()`: that one is scoped to RUNNING containers
        # and exists to STREAM a live run. This one shows whatever the
        # daemon still holds, running or already exited — a plain dump, not
        # a follow, of exactly what `docker logs` would show for this id.
        #
        # SupervisorCount.ONE already ruled out NONE/MANY above, so `.one` is
        # never None here — asserted, not cast, mirroring
        # follow.follow_supervisor()'s own proof of the same fact.
        assert match.one is not None
        _note_log_provenance(wid, run_id, f"live daemon container {match.one}")
        try:
            rc = state.dump_supervisor_logs(observer, match.one)
        except lifecycle.DaemonRefused as exc:
            # cassini-mni9: dump_supervisor_logs() is a single daemon.Observer
            # call, with no exception handling of its own around a genuine
            # handshake refusal that can arrive between the resolve above and
            # this call (identity roadmap step 3a, cassini-4ly5).
            note(f"could not reach the daemon: {exc}", WARN)
            raise typer.Exit(2) from None
        raise typer.Exit(rc)

    # NONE: the daemon has nothing left under this wid/run_id at all. The one
    # thing that can still answer is the durable copy the supervisor itself
    # persisted beside its own manifest — present for a REAPED full run
    # precisely because it no longer depends on the container that produced
    # it (cassini-sk6l). `dest` is the same box-side directory `status`/
    # `fetch` already resolve for this exact id (resolve_target, above).
    #
    # cassini-ihks: WHICH file, and that is the whole fix. With a run id in
    # hand this reads that run's OWN log — the run's own statement of where it
    # put it (manifest.log_path) when the record at `dest` provably belongs to
    # this run, else the deterministic name supervisor.run() writes by
    # convention — and NEVER the shared pointer. Without one, the pointer is
    # all there is, and the header below says so rather than presenting it as
    # some specific run's own.
    if run_id:
        source_name = _own_log_name(dest, run_id)
        provenance = f"persisted file {dest}/{source_name}"
    else:
        source_name = supervisor.SUPERVISOR_LOG_NAME
        provenance = (
            f"persisted file {dest}/{source_name} — the LATEST-RUN pointer; no run id was resolved "
            f"for {wid}, so this may belong to a different run of this worktree"
        )
    try:
        persisted = _read_persisted_log(dest, source_name)
    except lifecycle.DaemonRefused as exc:
        # cassini-mni9: read_remote() rides runtime._run_remote(), which
        # carries the identical verified_daemon() precondition as
        # daemon.py's argv calls (identity roadmap step 3a, cassini-4ly5) -- confirmed
        # by main.py's own _remote_recorded_cap(), which narrows an identical
        # catch around this exact primitive for the exact same reason. Before
        # that precondition, an unreachable box degraded silently here too
        # (check=False on _run_remote swallowing a nonzero ssh exit).
        note(f"could not reach the daemon: {exc}", WARN)
        raise typer.Exit(2) from None
    if not persisted:
        # REFUSAL, not a fallback. Before cassini-ihks this branch was only
        # reached when the shared pointer was empty too, so a named run with no
        # log of its own never got here at all — it got somebody else's bytes
        # and exit 0. There is no second place to look: a run that teed a log
        # tees it under its own name, and one that did not has none.
        note(
            f"no supervisor log for {wid}"
            + (f" run {run_id}" if run_id else "")
            + f" — no container survives on the daemon, and nothing was persisted at "
            f"{dest}/{source_name}. It may predate this feature, belong to a slice (which grades "
            "through its own junit report and tees no log), or genuinely never have run at all."
            + (
                " NOT falling back to this worktree's shared latest-run log: that would report "
                "another run's output as this one's."
                if run_id
                else ""
            ),
            WARN,
        )
        raise typer.Exit(2)
    _note_log_provenance(wid, run_id, provenance)
    sys.stdout.buffer.write(persisted)


def _note_log_provenance(wid: str, run_id: str | None, source: str) -> None:
    """Head every `cassini logs` dump with WHOSE log this is and WHERE it came
    from (cassini-ihks).

    On stderr, like every other note(), so stdout stays exactly the log bytes a
    caller may be piping. The reported incident was undetectable for precisely
    this reason: the output named no run and no source, so bytes belonging to a
    different run read as an ordinary answer.

    cassini-dche adds the BOX to that same header. ihks headed these bytes with
    which run they belong to and stopped one identity short: a log fetched from
    a box the caller did not mean is exactly as misattributed as a log fetched
    from the wrong run of the right box, and read exactly as plausibly.
    """
    note(f"logs   : {wid} · run {run_id or '(none resolved)'} · source: {source}", DIM)
    note(f"host   : {host_phrase()}", DIM)
    # cassini-sh0c: same reasoning one identity further. A log read from the
    # right box under a root the caller did not mean is misattributed exactly
    # as plausibly as one from the wrong box.
    note(f"base   : {base_phrase()}", DIM)


def _own_log_name(dest: str, run_id: str) -> str:
    """The relative name of `run_id`'s OWN persisted log under `dest`.

    The run's own statement first: when the manifest sitting at `dest` PROVES
    it belongs to this run, `log_path` is what that run recorded about where it
    put its output, and it outranks any convention this process could apply.
    Falls back to `supervisor.supervisor_log_name(run_id)` — the same
    deterministic name supervisor.run() writes by — whenever there is no such
    proof or the record names no log: a run whose manifest was overwritten by
    the next launch of the same worktree still has its own log sitting there
    under a name derived from nothing but its id.

    Never returns `SUPERVISOR_LOG_NAME`. That is the point: a caller holding a
    run id must never be handed the shared pointer, whatever went wrong here.
    """
    try:
        own = remote_manifest_verified(dest, expected_run_id=run_id)
    except (manifest.ManifestMissing, manifest.ManifestRunMismatch, lifecycle.DaemonRefused):
        # All three mean the same thing HERE: nothing at `dest` proves anything
        # about this run, so the convention is the best available answer. Never
        # a reason to widen the search to a shared name.
        return supervisor.supervisor_log_name(run_id)
    log_path = getattr(own, "log_path", None)
    return log_path or supervisor.supervisor_log_name(run_id)


def _read_persisted_log(dest: str, name: str) -> bytes:
    """The bytes of `dest/name` on the box, or empty when there is no such
    file. Split out so the one read of the shared LATEST-RUN pointer lives in a
    function holding NO run identity -- which is exactly true of it, and is
    what tests/test_guards_identity_free_reads.py checks for."""
    return sync_mod.read_remote(f"{dest}/{name}")


# cassini-m2js: mirrors slots.py's OWN provisioning logic (mkdir the .slots
# dir, first-writer-wins-but-cap()-overrides the .cap file atomically, create
# each slot file WITHOUT truncating an existing one) rather than repeating
# its VALUES — SLOTS_DIR/CAP_NAME/SLOT_MODE/DIR_MODE are interpolated in from
# slots.py itself below, so there is still exactly one place that decides
# what they mean. Only the MECHANISM differs for the box-remote case (a
# shell script run over _run_remote(), not slots.py's own os.replace()), the
# same way sync.py's own _reinstall_via_flock() already shells out for an
# operation this process cannot always perform with a local primitive.


def _remote_recorded_cap(base: str) -> int | None:
    """`slots.recorded_cap(base)`'s answer, without the bare local `open()`
    on a box path this process may not have at all (cassini-m2js). Reads it
    the same way sync.py's own `_read_box_file()` reads any other box-side
    stamp: a `cat` over `_run_remote()`, which resolves to a local `bash -c`
    when this process happens to already be `on_workload_host()` and to ssh
    otherwise — so this same call is correct from the Mac, from `example`,
    or from `cassini-vm` itself, with no branch of its own to get wrong.

    This is `cassini cap`'s READ path (omit `count` to show, not set, the
    current one) — a report, not a mutation. Before cassini-4ly5 (identity
    roadmap step 3a), an unreachable box already degraded here silently: ssh
    itself returns a plain nonzero exit rather than raising, `read_remote()`
    is `check=False`, and `int("")` on the resulting empty stdout falls
    straight into the ValueError branch below. Step 3a's blanket
    `verified_daemon()` precondition inside `_run_remote()` changed that: a
    failed handshake now raises `DaemonRefused` BEFORE ssh ever runs, which
    this function's ValueError-only catch would let through uncaught —
    turning "box unreachable" from the pre-existing "unset" answer into a
    crash. Caught here for the same reason stats.box_stats() narrows its own
    catch to the one call that can fail environmentally: this IS that call.
    """
    try:
        raw = sync_mod.read_remote(slots.cap_path(base)).decode("utf-8", "replace").strip()
    except Exception:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _remote_set_cap(base: str, count: int) -> int | None:
    """`slots.set_cap(base, count)`'s effect — overwrite the cap file
    unconditionally, then provision slot files up to `count` without
    truncating any that already exist — executed on whichever machine
    actually owns `base`, never wherever `cassini cap` itself happened to
    run (cassini-m2js). See `_remote_recorded_cap`'s own docstring for why
    that distinction matters here specifically: `base` is `run_base()`,
    a BOX path, and the one time a sibling primitive (`slots.wid_lock()`)
    was called with a bare box path from client-side code it crashed a real
    remote-orchestrated run with `OSError [Errno 30] Read-only file system:
    '/srv'` (cassini-djs9) — this command had the identical shape and
    "zero test coverage", per this ticket's own disease scan.
    """
    r = set_box_cap(base, count)
    out = r.stdout.strip()
    try:
        return int(out)
    except ValueError:
        return None


@app.command()
def cap(
    count: int = typer.Argument(None, help="New cap. Omit to show the current one."),
) -> None:
    """Show or change how many runs the box admits at once.

    The cap lives ON THE BOX (.slots/.cap) so every run reads the same number.
    provision() writes it first-writer-wins, which stops a run redefining policy
    as a side effect — and left no way to change it deliberately, so a raised
    REMOTE_TEST_MAX was silently ignored.

    SAME COMMAND EVERYWHERE (cassini-m2js), like every other command in this
    module (see this file's own module docstring). This used to call
    slots.py's local `open()`/`os.replace()` directly regardless of where
    `cassini cap` was invoked from — reading or writing a DIFFERENT
    machine's own filesystem at the path `run_base()` names whenever the
    caller was not already sitting on the box, silently on read (a Mac has
    no `/srv/sa-runs`, so `recorded_cap` just returned None) and either
    silently or destructively on write, depending on what that machine
    happened to have at that path. Gated the same way `test`'s own
    `local = on_workload_host()` already is.
    """
    base = run_base()
    local = on_workload_host()
    current = slots.recorded_cap(base) if local else _remote_recorded_cap(base)
    if count is None:
        note(f"cap: {current if current is not None else 'unset (callers decide)'}")
        return
    previous = slots.set_cap(base, count) if local else _remote_set_cap(base, count)
    note(f"cap: {previous if previous is not None else 'unset'} -> {count}", PASS)


@app.command()
def reap() -> None:
    """Remove cassini resources past their expiry. Prints what went.

    The same reaper that runs at the start of every run — this is the entry
    point for a cron schedule, which covers the one case run-start cleanup
    cannot: an IDLE box, where nothing new ever starts to trigger the sweep.

    Safe to run at any cadence. It decides purely from Docker's own clock: a
    running container expires its role's TTL after it started, a stopped one
    an hour after it finished, and a network its TTL after it was created.
    A work container starts after its queue wait and image build, so those do
    not count against a run (the box's previous age-based reaper counted them
    and reaped runs that had barely started). A running slice or supervisor
    keeps its worktree's sidecar and network alive regardless of their own
    expiry.

    It DOES reap a live run that outlives its own TTL, mid-suite: a slice's
    tests container past its hour, or a supervisor past its six hours
    (labels.TTL_BY_ROLE). Only worktree-scoped resources are spared while in
    use. That is the policy, not an accident (cassini-fcfa: the hour stays and
    a slice that needs longer should be split). A slice's supervisor outlives
    the removal and records it as a reap at the TTL, so `cassini status` says
    so instead of reporting a bare SIGKILL.
    """
    # Stamp WHICH code ran. A deployed copy silently differing from source is
    # this epic's recurring failure — it hit the supervisor image
    # (cassini-03k.5.12) and then this command's own install on the VM, which
    # sat ten commits behind while its cron printed healthy output for weeks
    # (cassini-03k.23). The image refuses to launch on mismatch; a cron job
    # cannot refuse anything, so it says what it is instead, in the artefact
    # someone actually reads.
    #
    # cassini-em7h: this install might not be able to back that claim up. A
    # non-editable (wheel) install's site-packages/ never has bin/, uv.lock
    # or pyproject.toml to hash, so the fingerprint above silently narrows to
    # whatever it could find. Naming the gap here means the one artefact a
    # human actually reads says "incomplete" instead of looking identical to
    # a healthy, fully-covered stamp.
    gaps = fingerprint.missing_for()
    suffix = f" (incomplete: missing {', '.join(gaps)})" if gaps else ""
    note(f"cassini {fingerprint.source_fingerprint()}{suffix}", DIM)

    # One observer and one mutator for the whole command, handed to every
    # step (cassini-ry7g.3).
    observer, mutator = daemon.observer(), daemon.mutator()  # noqa: TID251
    failures: list[str] = []
    gone = reap_mod.reap_expired(observer, mutator, on_error=lambda what, exc: failures.append(f"{what}: {exc}"))
    for name in gone:
        note(f"reaped {name}", WARN)
    if failures:
        # Distinguishable from "nothing expired" (cassini-qay.9): a reaper
        # that could not even LIST candidates used to print the same line as
        # a box with nothing to reap.
        for msg in failures:
            note(f"reap FAILED: {msg}", WARN)
    elif not gone:
        note("nothing expired", DIM)

    # cassini-9rx5.43: run-slot reservations whose run never started, past
    # their TTL. Every reader already treats one as gone; this removes it.
    # This process's own box: REMOTE_TEST_HOST, or the default, named.
    try:
        reserved = boxslots.reap(run_base(), host=host())
    except boxslots.SlotScriptFailed as reservation_failure:
        note(f"reap of run-slot reservations FAILED: {reservation_failure}", WARN)
    else:
        for held in reserved:
            taken = datetime.fromtimestamp(held.taken_at, timezone.utc)
            note(
                f"reaped expired run-slot reservation: slot {held.slot}: reservation of run {held.run_id}, "
                f"taken {taken:%Y-%m-%d %H:%M:%S} UTC by the box's clock",
                WARN,
            )

    # Stale DATA, not just expired resources. The reaper removes what cassini
    # labels; images are the one thing it causes to exist and cannot label, and
    # nothing had ever removed one — the box reached 81% with ~245GB reclaimable
    # (cassini-03k.42). Here rather than in a separate command because "purged
    # regularly" is the requirement, and this is the thing cron already runs.
    purge_failures: list[str] = []
    purged = reap_mod.purge_stale_data(
        observer, mutator, on_error=lambda what, exc: purge_failures.append(f"{what}: {exc}")
    )
    for name in purged:
        note(f"purged {name} (worktree dormant >{lifecycle.STALE_AFTER_DAYS}d)", WARN)
    if purge_failures:
        # Distinguishable from "no stale images" (cassini-qay.26, same shape
        # as qay.9): a purge that could not even list images used to print
        # the same line as a box with nothing stale.
        for msg in purge_failures:
            note(f"purge FAILED: {msg}", WARN)
    elif not purged:
        note("no stale images", DIM)

    # Reported, never removed (cassini-qay.19). A stack started outside
    # cassini entirely (run_all_tests.sh on someone's laptop, bypassing
    # `cassini run`) carries no cassini labels and no working_dir under a
    # cassini root — both listings above are blind to it by construction,
    # which is how 19 containers and 3 networks reached four weeks
    # unnoticed. A name match is evidence for a human to act on, not
    # permission for this tool to act on it unasked — the same restraint
    # that already refuses a blanket `docker network prune -f`.
    foreign = state.foreign_compose_projects(observer)
    for name in foreign:
        note(f"foreign but recognizable: {name} (no cassini label, not touched — check manually)", WARN)


@app.command("host")
def host_cmd() -> None:
    """Print the box this tool talks to. The single definition.

    bin/salesagent-remote-run carried its own `${REMOTE_TEST_HOST:-worker-vm}`
    beside runtime.host()'s. tests/test_one_host_definition.py pinned the two
    agreeing and its own docstring said full collapse waited for sa-top to
    become a console script — which happened; bin/sa-top is a shim now. So the
    duplicate goes rather than staying pinned.

    This is the fact where drift is most expensive: the wrapper's header
    documented the default as `controller-host`, the BARE-METAL host, and running
    workloads there instead of the VM is what cassini-03k.12 exists to prevent.
    """
    print(host())


@app.command("run-base")
def run_base_cmd() -> None:
    """Print the root full runs live under on the box. The single definition.

    REMOTE_TEST_BASE still overrides it — that is the salesagent repo's
    contract. The point is one definition, not one value.
    """
    print(run_base())


@app.command("wid")
def wid_cmd(
    path: str = typer.Argument("", help="Worktree path (default: this repo)."),
) -> None:
    """Print the run id for a worktree. The single source of that id.

    bin/salesagent-remote-run used to derive it in bash —

        id="sa-$(printf '%s' "$repo_root" | shasum | cut -c1-8)"

    — which was correct for exactly one repo, because the PREFIX was a literal.
    Once the prefix comes from a profile, a second implementation computing it
    from a different rule means the wrapper and cassini operate on different
    directories on the box, silently. tests/test_main_pure.py pinned the two
    hashes agreeing; nothing could have pinned the two prefixes.

    So there is one implementation and the wrapper asks it. A subprocess per
    invocation is a trivial price for deleting a cross-language duplicate of an
    identity.
    """
    print(worktree_id(path or repo.repo_root()))


@app.command("is-live")
def is_live_cmd(
    id_: str = typer.Argument("", help="Worktree id (default: this repo's)."),
    kind: str = typer.Option("", "--kind", help="Narrow to 'run' (full runs) or 'test' (slices). Default: either."),
) -> None:
    """Exit 0 if a run for this worktree is in flight, 1 if not, 2 if the daemon cannot say.

    It takes a bare worktree id: a run's form (`wid:run`) exits 64
    (fleet/exits.py's USAGE), never 2, which the wrapper reads as "could
    not verify" (cassini-2i57.13).

    The seam the box-side wrapper uses instead of its ATTACH heuristic, which
    asks three file/process questions to answer one:

        [ -f "$runsh" ] && [ ! -f "$runexit" ] && pgrep -f "$runsh"

    Every one of those can be wrong about a run that died badly — a panicked
    run leaves .sa-run.sh behind and never writes .sa-run.exit, so the first two
    say "in flight" forever. This asks Docker instead, through the same
    state.is_live() every other consumer uses.

    A subcommand rather than a library call because the wrapper is bash. It
    already shells out to this CLI for sync, so the definition stays
    single-sourced rather than being re-implemented in shell for a third time.
    """
    from cassini import state

    if ":" in id_:
        # cassini-2i57.13: a run's form (`wid:run`, the RUN column's prefix)
        # went through the per-run preamble, so a named run was answered for
        # the whole worktree and a prefix two runs share exited 2, which the
        # wrapper reads as "could not verify the daemon". is-live answers for
        # a worktree; any other form is refused with its own code, before
        # anything is read.
        wid = model.RunKey.parse(id_).wid
        print(
            f"is-live takes a worktree id, not a run's: {id_} names a run; "
            f"ask about its worktree with `cassini is-live {wid}`",
            file=sys.stderr,
        )
        raise typer.Exit(fleet_exits.USAGE)
    per_run = _per_run(id_)
    # cassini-0rz: "is this worktree busy" was unanswerable per KIND, so a
    # caller that meant "is a FULL RUN in flight" got True from an unrelated
    # ad-hoc slice. Unscoped by default, so the wrapper's own call is unchanged.
    want = labels.Kind(kind) if kind else None
    try:
        live = state.is_live(per_run.observer, per_run.wid, kind=want)
    except Exception as exc:
        # cassini-k5f: state.is_live() now raises on an unreachable box
        # (previously silent {}). This is the wrapper's own critical path —
        # "the wrapper calls cassini is-live on every single launch" — so a
        # raw traceback here is the same class of bug cassini-qay.33 fixed
        # for docker_socket(). Exit 2 rather than 1: the wrapper's own
        # conditional already treats any non-zero as "not live", so this is
        # functionally equivalent for it today, but honestly distinguishable
        # from a confirmed 1 for anything that wants to tell them apart.
        print(f"could not reach the daemon: {exc}", file=sys.stderr)
        raise typer.Exit(2) from exc
    raise typer.Exit(0 if live else 1)


# Tuning knobs the suite reads: worker counts, transport gating, tmpfs size.
# Forwarded from the invoking shell onto the supervisor container. The old bash
# payload carried these base64-packed in its argv; that pack outlived its only
# consumer for one commit, during which setting them did nothing at all.
#
# Hand-synced with bin/salesagent-remote-run's own defaults (its header
# comment, and the `export VAR="${VAR:-default}"` lines further down) — a
# name in one list and not the other is the same class of bug cassini-i04
# fixed: a default decided in one place that silently never reaches the
# other. Adding a var to either side without the other goes inert again.
#
# salesagent's own nine, and ONLY salesagent's — a second repo's own knob does
# not belong here (cassini-evp3). It joins through its own profile's
# `forward_env` instead (Profile.forward_env's own docstring has the full
# account): both full-run call sites (`run()` and `start-run` below) take
# FORWARD_ENV and `prof.forward_env` from `_run_forwards()`, and `_forwarded()` reads them (the
# caller's shell, then the profile's secrets file, cassini-ud13); a slice
# forwards the profile's names only. So this tuple staying salesagent-only does not
# leave a second repo's own tuning knob with nowhere to go — it names it in
# its own profile, next to the compose file and suites that are already that
# repo's own facts, rather than editing cassini's source to be heard at all.
FORWARD_ENV = (
    "BDD_XDIST_N",
    "PYTEST_XDIST_AUTO_NUM_WORKERS",
    "BDD_E2E_ENABLED",
    "UNIT_XDIST_N",
    "INTEGRATION_XDIST_N",
    "BDD_DIST",
    "PGDATA_TMPFS_SIZE",
    "TEST_DB_TEMPLATE",
    "E2E_WORKERS",
)


@app.command("start-run", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def start_run_cmd(
    ctx: typer.Context,
    base: str = typer.Option(RUN_BASE, "--base", help="Mirror root for full runs on the box."),
    suite: list[str] = typer.Option(None, "--suite", help="Suite this run invokes; repeatable."),  # noqa: B008
    max_parallel: int = typer.Option(
        # 5, matching what the box is provisioned with (/srv/sa-runs/.slots/.cap).
        # It was 2, so every run printed "slot cap disagreement: this run wants 2,
        # the box was provisioned with 5" — harmless, because the supervisor uses
        # the box's value and says so, but a warning that fires on every healthy
        # run is one nobody reads when it finally means something.
        int(os.environ.get("REMOTE_TEST_MAX", str(lifecycle.DEFAULT_MAX_PARALLEL))),
        "--max-parallel",
        help="Run-slot cap. Defaults to REMOTE_TEST_MAX, the same source the wrapper reads.",
    ),
) -> None:
    """Launch a full run as a labelled supervisor container. Prints its name.

    The replacement for the wrapper's `setsid bash` payload. A process tree is
    invisible to everything but `pgrep` on the box, which is why liveness
    needed four hand-synchronised definitions; a container is visible to the
    daemon, so the monitor, the ATTACH check and the reaper read one fact.

    This is the only way a full run starts. The bash payload it replaced, and
    the flag that used to gate it, are gone (cassini-03k.7.1).
    """
    root = repo.repo_root()
    # The THIRD launch path, guarded like the other two (cassini-dche). Not a
    # carve-out for the wrapper's sake: bin/salesagent-remote-run resolves its
    # own `repo_root` from the same `git rev-parse --show-toplevel` in the same
    # cwd and never cds, so a divergence here means the wrapper's own idea of
    # the tree is already wrong. Exempting one launch path is how this
    # codebase's concurrency policy came to apply to only half the ways of
    # putting work on the box (see `test()`'s own ONE-way-in comment).
    refuse_if_cwd_is_not_this_repo(root)
    wid = worktree_id(root)
    dest = f"{base}/{wid}"
    # Through launch(), like `cassini test`. Calling start_run directly here
    # left the FULL-run path outside the very unification that fixed the slice
    # path — functionally identical at the time, which is how the first
    # divergence started too. It had already begun: `box=` reaches the
    # supervisor through launch(), so a run launched around it would carry no
    # per-repo profile and nothing would say so (cassini-ufe3: this was that
    # exact gap, a second instance of the same disease as `cassini run`'s
    # own -- fixed by the same box_facts_for_run() helper).
    #
    # None is a real answer here, unlike on the slice path: `cassini run` is the
    # wrapper's entry point and does not refuse a repo it has no profile for.
    # box_facts_for_run(None, ...) returns None too, so a no-profile repo
    # keeps launching exactly as it did before this field existed.
    prof = profile.load(root)
    # `prof.forward_env` (cassini-evp3), the same names `run()` forwards and
    # through the same reader, the profile's secrets file included
    # (cassini-ud13). `_run_forwards(None)` is FORWARD_ENV alone: a no-profile repo is a real
    # answer on this path (the comment above `prof = profile.load(root)`): it
    # forwards exactly salesagent's nine from the shell, as it always did,
    # and has no secrets file. Its lines go to stderr; stdout stays the
    # container name alone.
    fw = _forwarded(_run_forwards(prof), prof, root=root, nothing="no run was launched.")
    _note_forwarded(fw, prof)
    try:
        launched = launch_mod.launch(
            daemon.observer(),  # noqa: TID251
            daemon.mutator(),  # noqa: TID251
            kind=labels.Kind.RUN,
            wid=wid,
            worktree=repo.worktree_name(root),
            branch=repo.current_branch(root),
            base=base,
            workdir=dest,
            suites=tuple(suite or ()),
            command=list(ctx.args),
            max_parallel=max_parallel,
            box=box_facts_for_run(prof, tuple(suite or ())),
            # THE path that has a compose stack at all. `cassini test` runs one
            # container against a warm sidecar; a full run brings up the app's
            # whole stack, so this is where "which of those services actually
            # carry the run" decides whether STATE reads as an alarm. An empty
            # tuple for a repo with no profile means "nobody said", which the
            # display treats exactly as it did before the label existed.
            required_services=prof.required_services if prof else (),
            # THE path where "coming up" is a phase at all: a full run brings the
            # app's whole stack up before any test runs, and until this label
            # existed only salesagent's service names were recognised — every other
            # repo's boot read as an idle workspace (cassini-os0).
            provisioning_services=prof.provisioning_services if prof else (),
            project=prof.name or None if prof else None,
            billing_identity=fleet_service.user_billing_identity(),
            forward=fw.values,
        )
    except lifecycle.DaemonRefused as exc:
        # cassini-yzr3, the third launch call site. Reported through note() and
        # NOT print(), which matters more here than anywhere else: stdout is this
        # command's whole contract -- bin/salesagent-remote-run reads it as the
        # supervisor's container name. Writing the error there would hand the
        # wrapper a sentence to use as a container id, which is worse than the
        # traceback this replaces. Same exit 2 as every other site.
        note(f"could not reach the daemon: {exc}", WARN)
        note("no run was launched.", DIM)
        raise typer.Exit(2) from None
    except sync_mod.RemoteNotReady as exc:
        # cassini-qwv9, the third launch call site: same "note(), not
        # print()" reasoning as the DaemonRefused handler just above --
        # stdout is bin/salesagent-remote-run's own contract here.
        note(f"{exc}", WARN)
        note("no run was launched.", DIM)
        raise typer.Exit(2) from None
    # The container NAME alone, unchanged: stdout is this command's whole
    # contract and bin/salesagent-remote-run reads it as the supervisor's id.
    # `launched.run_id` is deliberately not printed here -- adding a second
    # line to a channel a wrapper parses as one value is how a contract breaks
    # silently.
    print(launched.name)
