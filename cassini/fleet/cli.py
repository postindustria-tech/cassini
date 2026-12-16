"""`cassini fleet`: the fleet's commands for people and agents.

This module parses arguments, calls the use cases, prints what
fleet/render.py says of their outcome or, with --json, what fleet/wire.py
serializes, and exits by fleet/exits.py's one table. It decides nothing, and
it imports no policy, vocabulary or port (docs/architecture/fleet-state.md,
"Layers"; cassini-2i57.13).

Acting: a command that acts on more than the one target it names
(`reconcile`, `up`, `bake`) only prints what it would do unless given
--apply; `kill` names its target and acts.

Exit status, the same table `cassini run`'s fleet path exits by: 0 done, or
a dry run planned it; 1 a mutation it applied failed, a listing it needed
failed, or a write is stuck past its deadline; 2 it refused what it was
asked (a named server, a bake whose profile declares no bake, a reconcile
whose controller is suspect), or no fleet is configured, or the configuration is
invalid; 75 nothing done, try again later. When a command both failed and
refused, 1. `status` reports and exits 0 unless the configuration is
missing or invalid.

`--json` output is a contract for agents: each key has one type and one
meaning in every command (fleet/wire.py), and keys are only ever added from
here on, never renamed or repurposed.

Every command that lists servers (status, reconcile, up, kill) rewrites the
fleet's ssh configuration from that listing before it reads any machine
(service.status()'s `on_listed`, cassini-9rx5.36), so a server this machine
never listed is read through its alias rather than read unreachable; then,
after the command's work, again with the servers it created added and the
ones it deleted taken out (fleet/sshconfig.py, cassini-9rx5.21). It says on
stderr which Include line ~/.ssh/config still needs. The writer is
service.write_ssh(), which `cassini run`'s placement calls too
(cassini-9rx5.25).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TypeVar

import typer
from rich.console import Console

from cassini.fleet import bake, costs, exits, reaping, reconcile, render, service, wire
from cassini.fleet import context as context_mod

app = typer.Typer(
    no_args_is_help=True,
    help="The fleet: every machine full runs can be placed on (docs/architecture/fleet.md).",
    epilog=exits.help_text(),
)

JSON_HELP = "Print one JSON document for scripts and agents."
APPLY_HELP = "Act. Without it the command only prints what it would do."

T = TypeVar("T")


def _configured(read: Callable[[], T]) -> T:
    """Run a fleet read, turning a missing or invalid configuration into a
    message and exits.REFUSED."""
    try:
        return read()
    except service.FleetNotConfigured as exc:
        typer.echo(render.not_configured(exc), err=True)
        raise typer.Exit(exits.REFUSED) from None
    except service.FleetConfigError as exc:
        typer.echo(render.invalid_configuration(exc), err=True)
        raise typer.Exit(exits.REFUSED) from None


def _say(said: render.Said) -> None:
    """Print what render says: its lines and tables on stdout, as they are
    (no rich markup: a message's `[[pool]]` is text), then stderr's."""
    console = Console(markup=False)
    for item in said.out:
        console.print(item, soft_wrap=True)
    for line in said.err:
        typer.echo(line, err=True)


def _exit(code: int) -> None:
    if code != exits.OK:
        raise typer.Exit(code)


def _write_ssh(
    fleet: service.FleetStatus | service.Listing,
    created: Iterable[service.CloudServer] = (),
    deleted: frozenset[str] = frozenset(),
    *,
    hint: bool = True,
) -> None:
    """Rewrite the ssh configuration from `fleet`'s listing, with `created`
    servers added and the `deleted` server ids taken out (service.write_ssh).
    A pool that could not be listed keeps the hosts the file had. A fleet
    with no pool writes nothing.

    The command's own work is done by now, so a file that cannot be written
    is said on stderr and leaves the exit status alone: a reconcile that
    deleted servers must not report failing, or cron would read it so.
    Without `hint`, the missing Include line is left for a later write to say.
    Both lines are service.write_ssh_report's, which `cassini run` says too.
    """
    for line in service.write_ssh_report(fleet, tuple(created), deleted, hint=hint):
        typer.echo(line, err=True)


def _before_the_probe(listing: service.Listing) -> None:
    """service.status()'s `on_listed` for a command that writes the file
    again once its work is done: the aliases, before any machine is read."""
    _write_ssh(listing, hint=False)


@app.command("status")
def status_cmd(
    json_: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Show every machine in the fleet, its state, live runs, and free run
    slots, and every disk snapshot reconcile took of a server it could not
    copy. A snapshot still being written 3 hours after it was taken is
    reported stuck; status still exits 0, and only reconcile exits 1 on it."""
    fleet = _configured(lambda: service.status(on_listed=_write_ssh))
    snapshots = reconcile.list_snapshots(fleet)
    compared, journal_error = reconcile.look(fleet)
    if json_:
        typer.echo(wire.dumps(wire.status(fleet, snapshots, compared, journal_error)))
        return
    _say(render.status(fleet, snapshots, compared, journal_error))


@app.command("dashboard")
def dashboard_cmd(
    interval: float = typer.Option(300.0, "--interval", min=30, help="Refresh seconds; default five minutes."),
    since: str | None = typer.Option(None, "--since", help="Accounting on/after YYYY-MM-DD, UTC."),
) -> None:
    """Watch every fleet worker/builder, run occupancy and durable costs."""
    from cassini.fleet import dashboard

    try:
        _configured(lambda: dashboard.run(interval=interval, since=since))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None


@app.command("costs")
def costs_cmd(
    since: str | None = typer.Option(None, "--since", help="Include usage on/after YYYY-MM-DD, UTC."),
    by: str = typer.Option("run", "--by", help="Group by run, project, day, or server."),
    json_: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Report durable controller charges and time; unknown prices remain explicit.

    This read never asks a cloud provider for prices. Incomplete accounting
    exits 1 while still printing all known evidence.
    """
    try:
        done = _configured(lambda: costs.report(since=since, by=by))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    if json_:
        typer.echo(wire.dumps(wire.costs(done)))
    else:
        _say(render.costs(done))
    _exit(exits.OK if done.complete else exits.FAILED)


@app.command("reap")
def reap_cmd(
    apply: bool = typer.Option(False, "--apply", help=APPLY_HELP),
    json_: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Enforce expired controller observation deadlines using provider APIs only.

    Independent of workload probes, SSH, Docker, archives, snapshots and the
    main reconcile lock. Each gate rechecks resource ownership and its latest
    deadline before deletion. Final results can be unverified at expiry.
    """
    done = _configured(lambda: reaping.reap(apply=apply))
    if json_:
        typer.echo(wire.dumps(wire.reaped(done)))
    else:
        _say(render.reaped(done))
    _exit(exits.status(done.outcomes, failed=done.failed, refused=done.refusal is not None))


@app.command("reconcile")
def reconcile_cmd(
    apply: bool = typer.Option(False, "--apply", help=APPLY_HELP),
    json_: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Stamp busy and seen servers, and delete the idle and the unreachable.

    What cron runs every two minutes with --apply. A server is deleted for
    idleness only on a complete reading with no live run of any kind and a
    cassini.busy-at older than the idle timeout: the one its last run's
    project profile set, else its pool's. A Hetzner server, billed for every
    started hour, is kept past it to the last 8 minutes of its paid hour,
    and deleted inside them unless a run starts. Every complete reading
    stamps cassini.seen-at. An unreadable server is deleted the provisioning
    timeout after its creation if it was never seen, else the unreachable
    timeout after its cassini.seen-at. A permanent machine, and a server
    without cassini.fleet=ephemeral, are never touched. When every machine
    reads incomplete the controller itself is suspect: nothing is deleted on
    an incomplete reading, and the command exits 2.

    Before a deletion the results of the server's run directories are
    copied to the pool's archive_root, less the result directories and slice
    reports each run's client already pulled, and a copy that does not
    complete keeps the server, reported as blocked. An archive entry is
    removed the pool's snapshot_retention_days after its last copy; one
    that names no configured pool keeps the longest retention of the pools
    sharing its root. A server that never gave a complete reading holds
    no run the fleet placed, and is deleted without a copy. A server past
    its unreachable timeout whose copy fails gets a provider snapshot of its
    disk instead, and is deleted once the snapshot is ready. A snapshot
    still being written 3 hours after it was taken is reported stuck on
    every run, which exits 1, and its server is kept. A snapshot the
    provider fails is retried once; if the retry fails too, the server is
    deleted without its results and the command exits 1 saying so. Snapshots
    are deleted the pool's snapshot_retention_days after they were taken. A
    cassini.fleet=builder server past its cassini.deadline label (twice its
    bake's --timeout-minutes plus ten minutes after its creation), and in
    any case 610 minutes after its creation, left behind by a killed bake,
    is deleted too. So is a pool's image the provider says it is still
    writing 610 minutes after its creation, which no bake waits on any more:
    it is reported stuck, the command exits 1, and it is read again just
    before the delete. An image the provider calls neither ready, being
    written, nor failed is kept and reported, however old.
    """
    try:
        done = _configured(lambda: reconcile.reconcile(apply=apply, on_listed=_before_the_probe))
    except reconcile.ReconcileBusy as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(exits.RETRY) from None
    _write_ssh(done.fleet, deleted=done.deleted)
    if json_:
        typer.echo(wire.dumps(wire.reconciled(done)))
    else:
        _say(render.reconciled(done))
    _exit(exits.status(done.outcomes, failed=done.failed, refused=done.refused))


@app.command("up")
def up_cmd(
    count: int | None = typer.Option(
        None,
        "--count",
        min=1,
        help="Create this many servers. Without it, create one only when no machine has a free run slot.",
    ),
    apply: bool = typer.Option(False, "--apply", help=APPLY_HELP),
    json_: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Create temporary servers ahead of a burst, up to the pool's max_servers.

    A server still provisioning counts toward the request. A fleet with no
    [[pool]] has nothing to create, and the command exits 2.
    """
    done = _configured(lambda: reconcile.up(count, apply=apply, on_listed=_before_the_probe))
    _write_ssh(done.fleet, created=(c.server for c in done.servers if c.server is not None))
    if json_:
        typer.echo(wire.dumps(wire.scaled(done)))
    else:
        _say(render.scaled(done))
    _exit(exits.status(failed=done.failed, refused=done.refused))


@app.command("kill")
def kill_cmd(
    name: str = typer.Argument(..., help="The temporary server to delete, as fleet status names it."),
    force: bool = typer.Option(False, "--force", help="Delete it even with a live run or no complete reading."),
    no_archive: bool = typer.Option(
        False, "--no-archive", help="With --force: delete it without copying its results to the archive."
    ),
    json_: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Copy one temporary server's results to the archive, then delete it now.

    No --apply: the name is the target. Refuses a permanent machine always,
    and a server with a live run or no complete reading unless --force,
    exiting 2. A copy that does not complete keeps the server even with
    --force, and the command exits 1; only --force --no-archive deletes
    without a copy. The copy takes the results of every run directory
    (test-results, coverage, manifests, supervisor and image-events logs,
    slice reports), less the result directories and slice report a run's
    client already pulled, and never caches, virtualenvs, or source.
    """
    # One context for the kill and the listing after it (cassini-2i57.5).
    ctx = _configured(context_mod.build)
    done = _configured(
        lambda: reconcile.kill(name, force=force, no_archive=no_archive, on_listed=_before_the_probe, context=ctx)
    )
    server = done.view.machine.server if done.view is not None else None
    # Listed again, after the deletion, without reading any machine. The
    # deleted id is taken out too: a provider may still list a server that
    # is shutting down.
    gone = frozenset({server.id}) if server is not None and done.deleted else frozenset()
    try:
        _write_ssh(service.relisted(ctx), deleted=gone)
    except (service.FleetNotConfigured, service.FleetConfigError) as exc:
        # Read a moment ago; the kill's own outcome still stands.
        typer.echo(f"fleet ssh configuration not written: {exc}", err=True)
    said = render.killed(done)
    if json_:
        typer.echo(wire.dumps(wire.killed(done)))
        said = render.Said(err=said.err)
    _say(said)
    _exit(exits.status([done.outcome]))


@app.command("ingest")
def ingest_cmd(
    name: str = typer.Argument(..., help="The exact temporary worker to ingest on the controller."),
    server_id: str = typer.Option(..., "--server-id", help="Its provider server ID; a reused name is refused."),
    final: bool = typer.Option(False, "--final", help="Refuse provisional records before a fenced deletion."),
    json_: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Confirm authoritative completed results for one worker without deleting it."""
    done = _configured(lambda: reconcile.ingest(name, server_id, final=final, on_listed=_before_the_probe))
    if json_:
        typer.echo(wire.dumps(wire.ingested(done)))
    else:
        _say(render.ingested(done))
    _exit(exits.status([done.outcome]))


@app.command("bake")
def bake_cmd(
    apply: bool = typer.Option(False, "--apply", help=APPLY_HELP),
    pool: str | None = typer.Option(
        None, "--pool", help="The pool to bake for, by name (default: the first hetzner pool, else the first pool)."
    ),
    keep: int = typer.Option(bake.DEFAULT_KEEP, "--keep", min=1, help="How many of the pool's ready images to keep."),
    server_type: list[str] | None = typer.Option(  # noqa: B008 -- repeatable, as main.py's --suite
        None,
        "--server-type",
        help="The builder's server type, in order of preference (repeatable; default: the pool's). "
        "A snapshot boots only on a type with at least the builder's disk, so name the pool's smallest.",
    ),
    base_image: str | None = typer.Option(
        None,
        "--base-image",
        help=f"The image the builder boots (default: {bake.BASE_IMAGE} on hetzner, {bake.AWS_BASE_IMAGE} on aws).",
    ),
    timeout_minutes: int = typer.Option(
        bake.DEFAULT_TIMEOUT_S // 60,
        "--timeout-minutes",
        min=1,
        max=bake.MAX_TIMEOUT_S // 60,
        help="How long the builder may take to power itself off, and then the snapshot to be written "
        f"(at most {bake.MAX_TIMEOUT_S // 60}).",
    ),
    if_changed: bool = typer.Option(
        False,
        "--if-changed",
        help="Bake nothing while the pool's newest ready image was baked from the same build inputs, "
        "nor while a bake of them in the pool failed and no bake without --if-changed has tried them since.",
    ),
    json_: bool = typer.Option(False, "--json", help=JSON_HELP),
) -> None:
    """Bake the snapshot the pool's servers boot from, with its repository pre-built.

    What is pre-built is the profile's [tool.cassini.bake] (salesagent's,
    shipped with cassini): the head of its branch, read from its repository
    now, and the digest of its build inputs. Boots a builder from the base
    image with the fleet's cloud-init, which pulls the base images and
    builds that commit, waits for it to power itself off, snapshots it as
    the pool's `image`, deletes the builder on every exit path, and keeps
    the newest --keep images. On AWS the builder is on-demand and stops on
    shutdown; the image is an AMI. A bake whose builder create could have billed but
    got no image is recorded on this machine, and --if-changed holds its inputs
    for that pool until they change or a bake without it tries them. A
    profile that declares no bake, or a pool it cannot bake, is refused and
    exits 2; a repository that cannot be read, or a bake that failed, exits
    1.
    """
    ctx = _configured(context_mod.build)

    def baking() -> bake.Baked:
        return bake.bake(
            apply=apply,
            pool_name=pool,
            keep=keep,
            server_types=tuple(server_type or ()),
            base_image=base_image,
            timeout_s=timeout_minutes * 60,
            if_changed=if_changed,
            on_progress=None if json_ else typer.echo,
            context=ctx,
        )

    try:
        done = _configured(baking)
    except (OSError, ValueError, service.ProviderError, service.ProviderUnavailable) as exc:
        typer.echo(f"no image baked: {exc}", err=True)
        raise typer.Exit(exits.FAILED) from None
    if json_:
        typer.echo(wire.dumps(wire.baked(done, ctx.config.pools)))
    else:
        _say(render.baked(done))
    _exit(exits.status([done.builder_outcome], failed=done.failed, refused=done.refused))
