"""One fleet context per command: the configuration and the adapters built from it (cassini-2i57.5).

`build()` is the fleet's composition root. It reads the configuration file
once, reads `CASSINI_FLEET_FAKE` once (the only read of it in the package,
tests/test_guards_fleet_one_composition_root.py), and chooses every adapter
there: each pool's provider, the probe, each archive_root's archive, the
credential reader, and the deletion fence (cassini-2i57.9). Everything below
receives them. Before it, the probe, each provider, and the archive were
each chosen where they were used, by reading the variable at every call
(AR-02, adapter half), so one code path could delete through a real provider
and archive into a fake.

This is the one production module that imports fleet/fake.py. A fake world
replaces the provider, the probe and the archive; the configuration, the
credentials, the journal, and the bake's source and record of failed
attempts (fleet/source.py, cassini-2i57.17) are real either way.

No credential is read here. Each is read at its first use, through the
context's one reader (fleet/credentials.py, cassini-2i57.31): the Hetzner
token when the pool's provider is built (`_hetzner_provider`, for a
listing), the ssh key before the probe reads a server with it
(`FleetContext.reach`, which inventory.status calls) and before a create
authorizes it (fleet/cloudinit.py), the Tailscale auth key when a create
renders its cloud-init. An ssm: parameter that cannot be read then stops the
command that uses it with exit 2 (ParameterUnreadable), and a command that
never uses it goes on; the ssh key alone is taken from RAM instead when an
earlier command left it there (credentials.py, cassini-2i57.34). A pool
whose identity_file reads ssm: is handed on with identity_file the RAM file
its key goes to, chosen here, so the ssh configuration and the cloud-init's
authorized key see a path, whichever source the key comes from.

A context belongs to one command: `cassini fleet *` builds one per
invocation (fleet/cli.py), placement one per wait (service.py), and each
FleetStatus carries the one it was read through (inventory.py).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, overload

from cassini import daemon, repo
from cassini import initiator as billing_identity
from cassini.fleet import config as config_mod
from cassini.fleet import controller, fake
from cassini.fleet.config import FleetConfig, FleetNotConfigured
from cassini.fleet.control_store import FileControllerObservations
from cassini.fleet.credentials import Credentials, CredentialUnreadable, ParameterUnreadable, credential_label
from cassini.fleet.domain import Machine, Pool, Provider
from cassini.fleet.journal import JsonlJournal
from cassini.fleet.ledger import FileLedger
from cassini.fleet.ports import (
    Archiver,
    BakeAttempts,
    CloudMutator,
    ControllerObservations,
    Journal,
    MachineFence,
    MachineProbe,
    NameLedger,
    ProviderError,
    ReadListings,
    RunRetention,
    SourceReader,
    SupervisorBuild,
    SupervisorReader,
)
from cassini.fleet.pricing_transport import LocalPricing
from cassini.fleet.run_retention import LocalRetention
from cassini.fleet.source import AttemptFiles, CassiniSource, GitSource, SshSupervisorBuild

# The provider that serves a pool.
ProviderFor = Callable[[Pool], CloudMutator]
# The archive an archive_root names.
ArchiverFor = Callable[[str], Archiver]


class ProviderUnavailable(RuntimeError):
    """The configuration declares a pool, but no provider adapter can serve it."""


def system_creator(name: str) -> billing_identity.Initiator:
    return billing_identity.system(name)


@dataclass(frozen=True)
class FleetContext:
    """What one command reads the fleet through."""

    config: FleetConfig
    providers: ProviderFor
    probe: MachineProbe
    archiver: ArchiverFor
    credentials: Credentials
    # The deletion fence on each machine's box (fleet/fence.py, cassini-2i57.9).
    fence: MachineFence
    # The transition journal on this machine (fleet/journal.py, cassini-2i57.23):
    # the real file even with a fake world, where $CASSINI_FLEET_JOURNAL names it.
    journal: Journal
    # The server-number ledger on this machine (fleet/ledger.py,
    # cassini-2i57.16): real with a fake world too, as the journal is, where
    # $CASSINI_FLEET_SERVER_NUMBERS names its directory.
    ledger: NameLedger
    # The repository a bake pre-builds, and the bakes that failed, on this
    # machine (fleet/source.py, cassini-2i57.17): real with a fake world too,
    # as the journal is; a test routes the repository's URL to a local one.
    source: SourceReader
    attempts: BakeAttempts
    # cassini's own source, for the supervisor image a bake pre-builds
    # (fleet/source.py, cassini-2i57.19): the same reader a launch's
    # fingerprint check goes through, real with a fake world too.
    supervisor: SupervisorReader
    # The supervisor image built on the builder from that source
    # (fleet/source.py, cassini-2i57.19): over ssh for real, answered by
    # the world a fake one names.
    supervisor_build: SupervisorBuild
    run_retention: RunRetention = field(default_factory=LocalRetention)
    control_observations: ControllerObservations = field(default_factory=FileControllerObservations)
    remote_controller: str | None = None
    initiator: billing_identity.Initiator | None = None
    pricer: LocalPricing | None = None
    inventory_cache: ReadListings | None = None

    def creator(self, writer: str) -> billing_identity.Initiator | None:
        """The automated creator is explicit; human identity is metadata."""
        if writer == "cassini fleet reconcile":
            return billing_identity.system("controller")
        if writer == "cassini fleet bake":
            return billing_identity.system("bake")
        return self.initiator

    def history(self) -> tuple[tuple[dict, ...], int]:
        """Compose the authoritative history reader without leaking transport errors."""
        from cassini.fleet import controller

        if self.remote_controller:
            try:
                return controller.history(self.remote_controller)
            except controller.ControllerError as exc:
                raise OSError(str(exc)) from exc
        return self.journal.history(), getattr(self.journal, "skipped", 0)

    def deletion_archive(self, root: str | None, given: Archiver | None = None) -> Archiver | None:
        """Compose a deletion's legacy copy and authoritative completion store here.

        The gate invokes the resulting port only while holding its fence.
        Periodic ingestion and archive readers continue to use archiver().
        """
        from cassini.fleet import archive, controller

        store = given if given is not None else self.archiver(root) if root is not None else None
        if store is None:
            return None
        central = self.config.results_archive_root
        if central is not None:
            return archive.IngestingArchiver(store, self.archiver(str(Path(central).expanduser())))
        remote = controller.configured_host(self.config.controller_host)
        return archive.IngestingArchiver(store, archive.ControllerIngestor(remote)) if remote is not None else store

    def reach(self, machines: Iterable[Machine]) -> None:
        """Put the ssh key of each pool one of `machines` is in where ssh
        reads it, an ssm: one read now if this command has not yet: its
        first use, before the probe reads a server with it (cassini-2i57.31).
        A permanent machine is reached through the user's own ssh setup.

        Raises ParameterUnreadable for a key that cannot be read and is not
        held in RAM from an earlier command (credentials.write_identity), and
        CredentialUnreadable for one that cannot be written: either stops
        the command, rather than every server reading incomplete.
        """
        wanted = {machine.pool for machine in machines if machine.pool is not None}
        for pool in self.config.pools:
            if pool.name in wanted:
                self.credentials.write_identity(pool.identity_file)


@dataclass(frozen=True)
class ProviderContext:
    """The independent lifetime sweep receives no workload capabilities."""

    config: FleetConfig
    providers: ProviderFor
    journal: Journal
    control_observations: ControllerObservations = field(default_factory=FileControllerObservations)
    remote_controller: str | None = None


@overload
def build(path: Path | None = None, *, provider_only: Literal[False] = False) -> FleetContext: ...


@overload
def build(path: Path | None = None, *, provider_only: Literal[True]) -> ProviderContext: ...


def build(path: Path | None = None, *, provider_only: bool = False) -> FleetContext | ProviderContext:
    """The context for one command, from the configuration at `path` (the
    configured path when None) and the fake world `CASSINI_FLEET_FAKE`
    names, if any. Reads no credential (module docstring).

    Raises FleetNotConfigured when no configuration file exists, and
    FleetConfigError when it is invalid, cannot be read, or names an ssm:
    identity with nowhere in RAM to go.
    """
    cfg = config_mod.load(path)
    if cfg is None:
        raise FleetNotConfigured(path or config_mod.config_path())
    try:
        remote_controller = controller.configured_host(cfg.controller_host)
    except controller.ControllerError as exc:
        raise config_mod.FleetConfigError(str(exc)) from None
    world = os.environ.get(fake.FAKE_ENV) or None
    credentials = Credentials(region=cfg.secrets_region, profile=cfg.secrets_profile, store=_ssm_reader(cfg))
    if provider_only:
        provider_for = (
            (lambda pool: fake.FakeProvider(Path(world), pool, credentials))
            if world is not None
            else (lambda pool: _provider(pool, credentials))
        )
        return ProviderContext(
            config=cfg,
            providers=provider_for,
            journal=JsonlJournal(wait_for_lock=False),
            remote_controller=remote_controller,
        )
    if cfg.billing_identity:
        user = billing_identity.of(cfg.billing_identity, source="configured")
    else:
        try:
            user = billing_identity.of(repo.billing_identity(), source="git:user.email")
        except ValueError:
            # Optional Git metadata grants no permissions and cannot stop
            # an otherwise valid fleet operation. Explicit config is strict.
            user = None
    cfg = replace(cfg, pools=tuple(_reachable(pool, credentials) for pool in cfg.pools))
    if world is not None:
        world_path = Path(world)
        return FleetContext(
            config=cfg,
            remote_controller=remote_controller,
            initiator=user,
            pricer=LocalPricing(cfg.path),
            providers=lambda pool: fake.FakeProvider(world_path, pool, credentials),
            probe=fake.FakeProbe(world_path),
            archiver=lambda root: fake.FakeArchiver(world_path, Path(root).expanduser()),
            credentials=credentials,
            fence=fake.FakeFence(world_path),
            journal=JsonlJournal(),
            ledger=FileLedger(),
            source=GitSource(),
            attempts=AttemptFiles(),
            supervisor=CassiniSource(),
            supervisor_build=fake.WorldSupervisorBuild(world_path),
        )
    from cassini.fleet.fence import SlotFence
    from cassini.fleet.listing_store import ReadSideListings
    from cassini.fleet.probe import CassiniProbe

    retention = LocalRetention()

    def providers(pool: Pool) -> CloudMutator:
        return _provider(pool, credentials, changing=lambda: listings.mutating(pool))

    listings = ReadSideListings(cfg.pools, providers, lambda pool: _listing_scope(cfg, pool, credentials))
    return FleetContext(
        config=cfg,
        remote_controller=remote_controller,
        initiator=user,
        pricer=LocalPricing(cfg.path),
        providers=providers,
        inventory_cache=listings,
        probe=CassiniProbe(),
        archiver=lambda root: _rsync_archive(root, cfg=cfg, retention=retention),
        credentials=credentials,
        fence=SlotFence(),
        journal=JsonlJournal(),
        ledger=FileLedger(),
        source=GitSource(),
        attempts=AttemptFiles(),
        supervisor=CassiniSource(),
        supervisor_build=SshSupervisorBuild(daemon.builder()),  # noqa: TID251 -- fleet composition root
        run_retention=retention,
    )


def resolve(
    given: FleetContext | None = None, *, probe: MachineProbe | None = None, providers: ProviderFor | None = None
) -> FleetContext:
    """`given`, or a context built now, with the probe or the providers a
    caller hands in instead of its own."""
    ctx = given if given is not None else build()
    if probe is not None:
        ctx = replace(ctx, probe=probe)
    if providers is not None:
        # A supplied provider port is the whole provider capability,
        # including pricing. Never escape an injected fake into a fresh
        # real SDK child selected from the configuration file.
        ctx = replace(ctx, providers=providers, pricer=None, inventory_cache=None)
    return ctx


def _reachable(pool: Pool, credentials: Credentials) -> Pool:
    """`pool` with identity_file a path ssh can read: itself for a file,
    the RAM file for ssm:, where FleetContext.reach puts the key."""
    path = credentials.ssh_identity(pool.identity_file, credential_label(pool, "identity_file"))
    return pool if path == pool.identity_file else replace(pool, identity_file=path)


def _ssm_reader(cfg: FleetConfig) -> Callable[[], Callable[[str], str]] | None:
    """What builds the SSM reader, on the first ssm: value; None without a
    secrets_region, which config.load requires once one is named."""
    region, profile = cfg.secrets_region, cfg.secrets_profile
    if region is None:
        return None

    def reader() -> Callable[[str], str]:
        try:
            from cassini.fleet import aws
        except ImportError as exc:
            raise ProviderError(f"the AWS adapter is not installed: {exc}") from exc
        return aws.parameter_store(profile, region).read

    return reader


def _rsync_archive(root: str, *, cfg: FleetConfig | None = None, retention: RunRetention | None = None) -> Archiver:
    """rsync into `root` (a [pool] archive_root; `~` expands)."""
    from cassini.fleet import archive

    roots = []
    if cfg is not None:
        if cfg.results_archive_root is not None:
            roots.append(Path(cfg.results_archive_root).expanduser())
        roots += [Path(pool.archive_root).expanduser() for pool in cfg.pools if pool.archive_root is not None]
    return archive.RsyncArchiver(
        Path(root).expanduser(),
        run_retention=retention,
        retention_roots=tuple(dict.fromkeys(roots)),
        keep_runs=cfg.archive_keep_runs if cfg is not None else None,
    )


def _provider(
    pool: Pool, credentials: Credentials, *, changing: Callable[[], AbstractContextManager[None]] | None = None
) -> CloudMutator:
    """The adapter that serves `pool`: its own provider (cassini-9rx5.18).

    Raises ProviderUnavailable when the adapter's SDK is not installed, and
    ProviderError when its credentials cannot be had: a token file missing
    or empty, an AWS profile that does not exist. No error shows a
    credential.
    """
    if pool.provider is Provider.AWS:
        return _aws_provider(pool)
    return _hetzner_provider(pool, credentials, changing=changing)


def _hetzner_provider(
    pool: Pool, credentials: Credentials, *, changing: Callable[[], AbstractContextManager[None]] | None = None
) -> CloudMutator:
    """Hetzner Cloud, with the token the pool's `token_file` names, or from
    HCLOUD_TOKEN when it names none. HCLOUD_ENDPOINT applies either way. The
    token is read here, its first use (a listing). A token file that cannot
    be read is the pool's error (ProviderError); an ssm: token that cannot
    be read stops the command (ParameterUnreadable, passed on)."""
    try:
        from cassini.fleet import hetzner
    except ImportError as exc:
        raise ProviderUnavailable(f"the Hetzner adapter is not installed: {exc}") from exc
    from cassini.fleet.listing_store import Cooldown, scope

    if pool.token_file is None:
        token = os.environ.get(hetzner.TOKEN_ENV, "")
    else:
        try:
            token = credentials.read(pool.token_file, credential_label(pool, "token_file"))
        except ParameterUnreadable:
            raise
        except CredentialUnreadable as exc:
            raise ProviderError(str(exc)) from None
    endpoint = os.environ.get(hetzner.ENDPOINT_ENV, "").strip() or "https://api.hetzner.cloud/v1"
    environ = {hetzner.TOKEN_ENV: token, hetzner.ENDPOINT_ENV: endpoint}
    quota = Cooldown(scope("hetzner-quota", endpoint, token.strip()))
    return hetzner.from_environment(environ, cooldown=quota, changed=changing)


def _aws_provider(pool: Pool) -> CloudMutator:
    """EC2 through the pool's AWS profile, in its market, with the knobs the
    pool sets; every other one is fleet/aws.py's own default."""
    options = pool.aws
    if options is None:
        raise ProviderUnavailable(f"pool {pool.name} is an aws pool without its AWS settings")
    try:
        from cassini.fleet import aws
    except ImportError as exc:
        raise ProviderUnavailable(f"the AWS adapter is not installed: {exc}") from exc
    knobs: dict[str, Any] = {
        key: value
        for key, value in (
            ("region", options.region),
            ("root_volume_gb", options.root_volume_gb),
            ("root_throughput_mibps", options.root_throughput_mibps),
            ("root_iops", options.root_iops),
        )
        if value is not None
    }
    return aws.connect(options.profile, market=options.market.value, **knobs)


def _listing_scope(cfg: FleetConfig, pool: Pool, credentials: Credentials) -> str:
    """Separate config, provider account/profile, endpoint and credential rotation."""
    from cassini.fleet.listing_store import scope

    token = ""
    if pool.provider is Provider.HETZNER:
        if pool.token_file is None:
            token = os.environ.get("HCLOUD_TOKEN", "")
        else:
            try:
                token = credentials.read(pool.token_file, credential_label(pool, "token_file"))
            except ParameterUnreadable:
                raise
            except CredentialUnreadable as exc:
                raise ProviderError(str(exc)) from None
    # AWS is never cached. No token or pool environment value goes on disk.
    return scope(
        "listing-v1",
        str(cfg.path.resolve()),
        repr(pool),
        token.strip(),
        os.environ.get("HCLOUD_ENDPOINT", "").strip() or "https://api.hetzner.cloud/v1",
    )
