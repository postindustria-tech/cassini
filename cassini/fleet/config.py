"""Read and validate the fleet configuration file.

The file belongs to the person running cassini, not to any repo: which
machines they can reach is a fact about them. It lives at
`$XDG_CONFIG_HOME/cassini/fleet.toml` (`~/.config/cassini/fleet.toml` when
the variable is unset), and `CASSINI_FLEET_CONFIG` names another path.

    [[machine]]
    name = "worker-a-vm"
    max_runs = 2

    [[machine]]
    name = "worker-vm"
    max_runs = 1
    ssh_alias = "worker-vm"   # optional, defaults to name
    env = { E2E_WORKERS = 2, BDD_XDIST_N = 8 }   # optional: see below

    [[pool]]                    # optional: temporary servers, tried in this order
    name = "burst"              # lowercase DNS label: servers are burst-1, ...
    provider = "hetzner"        # optional, the default
    token_file = "~/.config/cassini/hcloud-token"   # optional: default HCLOUD_TOKEN
    max_servers = 3
    runs_per_server = 2
    server_types = ["ccx63", "ccx53"]   # in order of preference
    locations = ["hel1", "fsn1", "nbg1"]
    image = "cassini-box"               # snapshot description or image name
    ssh_keys = ["maintainer"]
    firewalls = []
    idle_timeout_minutes = 30   # optional, the default; a run's profile may set its own
    unreachable_timeout_minutes = 60
    provision_timeout_minutes = 15
    archive_root = "/srv/fleet-archive"  # required: results are copied here before a deletion
    snapshot_retention_days = 14         # optional: how long a fallback disk snapshot is kept
    # Reaching the servers over the tailnet (cassini-9rx5.11). All optional.
    ssh_user = "sacirunner"                     # the image's user, the only one taken
    identity_file = "~/.ssh/cassini-fleet"      # default: the key it authorizes
    tailnet_domain = "tail1234.ts.net"          # MagicDNS domain for HostName
    tailscale_authkey_file = "~/.config/tailscale-fleet-authkey"
    prepull_images = ["python:3.12-slim"]   # optional: what `fleet bake` pulls
    env = { E2E_WORKERS = 2, BDD_XDIST_N = 4, INTEGRATION_XDIST_N = 4 }   # optional
    min_idle_servers = 1        # optional, default 0: see below

    [[pool]]
    name = "spot"
    provider = "aws"
    profile = "cassini-fleet"   # required: the AWS profile, never keys
    market = "spot"             # required: "spot" or "on-demand"
    region = "eu-central-1"     # optional: default, the adapter's
    root_volume_gb = 600        # optional, and so are the next two
    root_throughput_mibps = 500
    root_iops = 6000
    max_servers = 2
    runs_per_server = 1         # an m7a.12xlarge holds one full run
    server_types = ["m7a.12xlarge", "c7a.24xlarge"]   # instance types
    locations = ["eu-central-1a", "eu-central-1b"]    # availability zones
    image = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
    archive_root = "/srv/fleet-archive"
    idle_timeout_minutes = 30

    [[pool]]                    # the last resort: the same, bought on demand
    name = "ondemand"
    provider = "aws"
    profile = "cassini-fleet"
    market = "on-demand"
    # ... the rest as the spot pool

Pools are tried in the order they are listed: placement prefers a ready
server of an earlier pool, and scale-up moves to the next pool when one is
out of stock, refuses, or is already at its max_servers (cassini-9rx5.18).
A single `[pool]` table, the format before pools were a list, is read as a
one-element list. Pool names are unique: each server's name starts with its
pool's, and its `cassini.pool` label is how a listing finds it.

Credentials are named, never held: a Hetzner pool's `token_file` names
where its API token is (absent: the HCLOUD_TOKEN variable), and an AWS
pool's `profile` names an AWS profile. A key that belongs to the other
provider (`ssh_keys` on an AWS pool, `market` on a Hetzner one) is an
error, as is any key written inline in their place.

A credential setting (`token_file`, `tailscale_authkey_file`,
`identity_file`) names where the secret is (cassini-2i57.5): a file path,
or `ssm:<parameter name>` in AWS SSM Parameter Store, where the fleet's
secrets live for every provider:

    secrets_region = "us-east-1"      # required once a value reads ssm:
    secrets_profile = "default"       # optional: absent, boto3's default credentials

    [[pool]]
    token_file = "ssm:/example/cassini-fleet/hcloud-token"
    tailscale_authkey_file = "ssm:/example/cassini-fleet/tailscale-authkey"
    identity_file = "ssm:/example/cassini-fleet/ssh-private-key"

`secrets_region` has no default: a parameter read in the wrong region does
not exist. The two are the secrets' own; an AWS pool's `profile` is
unrelated. A value that starts with a lowercase word and a colon is read
as such a prefix, and any prefix but `ssm:` is an error naming the key,
never the value (a file whose path must start so is written `./word:...`).
Each ssm: value is read once, when a command first uses it
(fleet/credentials.py, cassini-2i57.31): the token for a listing, the ssh
key for a probe or a create, the auth key for a create. It is held in
memory, and one that cannot be read stops the command that uses it with
exit 2, naming the parameter; a command that does not use it goes on. A
token file that cannot be read stays that pool's error, as before, and the
rest of the fleet is still read. ssh needs its key in a file, so an ssm:
identity_file is written to one private file in RAM (fleet/credentials.py),
replaced when the parameter changes; when SSM cannot be read, a command
uses the key held there and says so on stderr (cassini-2i57.34).

`ssh_user` may be left out: it can only be the user the fleet's image
creates and authorizes the key for (domain.FLEET_USER), so any other is
refused by name (cassini-2i57.4), rather than giving servers nobody can log
in to.

`tailnet_domain` is the robust choice: without it the generated ssh alias
points at the bare server name, which resolves only on a client that takes
MagicDNS's search domain. `tailscale_authkey_file` names the file that holds
the auth key, never the key itself; only creating a server reads it.

A pool needs `archive_root`: without it every deletion that copies the
server's results first would be blocked, so the pool could never shrink. The
pool `name` must be a lowercase DNS label of at most 52 characters, because
`<name>-<n>` becomes each server's name and its Tailscale hostname, which
take one lowercase label of at most 63; a name that cannot would otherwise
fail only when a server is created.

`env` (cassini-9rx5.13), on a machine or a pool, is what a full run
placed there starts with: on that machine, or on any server of that pool.
It replaces the box defaults sized for worker-a-vm
(`runenv.box_defaults`), so a variable it leaves out is decided by the
repo's own runner on the machine itself (salesagent's run_all_tests.sh sizes
E2E_WORKERS from `docker info`). A variable the caller exports still wins.
A machine without `env` gets the box defaults only when it reports 86 GB of
Docker memory or more (`runenv.choose`); below that the repo's own runner
sizes the run. A name is an environment variable name; a value is a
non-empty string or a whole number (`runenv.parse_env_table`, the rules the
profile's machine-type tables follow too).

`idle_timeout_minutes`, on a pool, is how long reconcile keeps one of its
servers idle when the run that ended last there set no timeout of its own in
its project's profile (cassini-2i57.62): 30 minutes when unset, the owner's
default. A Hetzner server past it stays to the last minutes of its paid hour
(policy.idle_goes_at); an AWS one goes at once. It and the two other
`*_timeout_minutes` keys take a whole number from 1 to 1440, a day.

`min_idle_servers` (cassini-9rx5.22), on a pool, is how many of its idle
servers reconcile keeps past their own idle timeout while the pool has had a
live run within that timeout, so the next run of a burst lands on a warm
server. Once the whole pool has been idle for its idle timeout, none is kept.
At most `max_servers`; 0, the default, keeps none.

Unknown keys are an error rather than ignored: a misspelled `max_run` that
silently fell back to a default would place runs on a machine nobody sized.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomllib

from cassini import initiator, runenv
from cassini.fleet import controller
from cassini.fleet.domain import FLEET_USER, AwsOptions, Kind, Machine, Market, Pool, Provider

CONFIG_ENV = "CASSINI_FLEET_CONFIG"

# The secrets' own AWS settings (cassini-2i57.5): the region every ssm:
# value is read in, and the profile it is read with.
_SECRETS_REGION = "secrets_region"
_SECRETS_PROFILE = "secrets_profile"
_TOP_LEVEL_KEYS = frozenset(
    {
        "machine",
        "pool",
        _SECRETS_REGION,
        _SECRETS_PROFILE,
        "controller_host",
        "archive_keep_runs",
        "results_archive_root",
        "billing_identity",
        "journal_backup_bucket",
        "journal_backup_prefix",
    }
)
# archive_root is where results are copied before a deletion (cassini-9rx5.5);
# a pool without one could delete no server that holds them.
_POOL_REQUIRED = frozenset(
    {"name", "max_servers", "runs_per_server", "server_types", "locations", "image", "archive_root"}
)
# The pool keys that hold one non-empty string and default when absent.
_POOL_TEXT = ("ssh_user", "identity_file", "tailnet_domain", "tailscale_authkey_file")
# The images `cassini fleet bake` pre-pulls into the snapshot (cassini-9rx5.6):
# optional, a list of image names; absent means Pool's default.
_POOL_PREPULL_KEY = "prepull_images"
# How long the disk snapshot of a server whose copy failed is kept, in
# whole days (cassini-9rx5.16): optional, absent means Pool's default.
_POOL_RETENTION_KEY = "snapshot_retention_days"
_DAY_S = 24 * 3600
# cassini-9rx5.22: how many idle servers stay warm while the pool is busy;
# optional, a whole number up to max_servers, absent means Pool's default.
_POOL_MIN_IDLE_KEY = "min_idle_servers"
# Every provider's pool takes these.
_POOL_KEYS = (
    _POOL_REQUIRED
    | frozenset(
        {
            "provider",
            "idle_timeout_minutes",
            "unreachable_timeout_minutes",
            "provision_timeout_minutes",
            _POOL_PREPULL_KEY,
            _POOL_RETENTION_KEY,
            _POOL_MIN_IDLE_KEY,
        }
    )
    | frozenset(_POOL_TEXT)
)
# What only one provider's pool takes (cassini-9rx5.18). A Hetzner token
# lives in a file the pool names; an AWS pool names a profile. EC2 servers
# take no key pair and no Hetzner firewall (fleet/aws.py refuses both).
_HETZNER_TEXT = ("token_file",)
_HETZNER_KEYS = frozenset({*_HETZNER_TEXT, "ssh_keys", "firewalls"})
_AWS_REQUIRED = frozenset({"profile", "market"})
_AWS_WHOLE = ("root_volume_gb", "root_throughput_mibps", "root_iops")
_AWS_KEYS = _AWS_REQUIRED | {"region", *_AWS_WHOLE}
_PROVIDER_KEYS = {Provider.HETZNER: _HETZNER_KEYS, Provider.AWS: _AWS_KEYS}
_MACHINE_KEYS = frozenset({"name", "max_runs", "ssh_alias"})
# A pool name: one lowercase DNS label short enough that `<name>-<n>`, for
# any n policy.next_names hands out, is still one (cloudinit.user_data's check,
# applied at server creation).
_POOL_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,50}[a-z0-9])?")
# cassini-9rx5.13: the optional table, on a machine or a pool, of what a full
# run placed there starts with (its rules: runenv.parse_env_table).
_ENV_KEY = "env"
# The settings that name where a credential is (cassini-2i57.5).
CREDENTIAL_KEYS = ("token_file", "tailscale_authkey_file", "identity_file")
# What marks a value as read from AWS SSM Parameter Store, and the parameter
# names it takes: letters, digits and `_.-/` (the SSM API's parameter Name).
SSM_PREFIX = "ssm:"
_SSM_NAME = re.compile(r"[A-Za-z0-9_.\-/]+")
# A lowercase word and a colon at the start: a prefix, never a path.
_PREFIX = re.compile(r"[a-z][a-z0-9]*:")


class FleetConfigError(ValueError):
    """The configuration file exists and says something cassini cannot use."""


class FleetNotConfigured(LookupError):
    """No configuration file exists; the caller uses single-host behavior."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"no fleet configured: {path} does not exist")
        self.path = path


@dataclass(frozen=True)
class FleetConfig:
    path: Path
    machines: tuple[Machine, ...]
    # In the order they are tried; empty when the file declares no pool:
    # permanent machines only.
    pools: tuple[Pool, ...] = ()
    # Where every ssm: value is read (cassini-2i57.5): the region, and the
    # AWS profile; None for the profile is boto3's default credentials.
    secrets_region: str | None = None
    secrets_profile: str | None = None
    # Archive/journal recovery and authoritative confirmation before deletion.
    # The environment override is resolved by controller.configured_host().
    controller_host: str | None = None
    # Global completed-run result retention, replacing archive age expiry.
    archive_keep_runs: int | None = None
    # Set on the controller: periodically ingest every worker's completed runs.
    results_archive_root: str | None = None
    billing_identity: str | None = None
    journal_backup_bucket: str | None = None
    journal_backup_prefix: str | None = None


def ssm_parameter(value: str) -> str | None:
    """The SSM parameter a credential setting names, or None for a path."""
    return value[len(SSM_PREFIX) :] if value.startswith(SSM_PREFIX) else None


def default_path() -> Path:
    """Where the configuration lives when `CASSINI_FLEET_CONFIG` is unset."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "cassini" / "fleet.toml"


def config_path() -> Path:
    named = os.environ.get(CONFIG_ENV)
    return Path(named) if named else default_path()


def present(path: Path | None = None) -> bool:
    """Whether something is at the configuration path: False only when
    nothing is there. A path whose directory cannot be searched, or that
    names a directory, counts as present, so load() says why it cannot be
    read instead of the fleet reading as unconfigured. Path.is_file()
    answers False for both on Python 3.14, which made `cassini run` fall
    back to a single host and say the file did not exist."""
    try:
        os.stat(path or config_path())
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def load(path: Path | None = None) -> FleetConfig | None:
    """The configuration at `path`, or None when nothing is there.

    None means "no fleet configured", which is a normal answer: every
    command that consults the fleet falls back to single-host behavior.
    """
    path = path or config_path()
    if not present(path):
        return None
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        # PP-04: configured() said a file is there, so every caller expects
        # a configuration or FleetConfigError, never a traceback.
        raise FleetConfigError(f"{path} cannot be read: {type(exc).__name__}: {exc}") from None
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise FleetConfigError(f"{path}: not valid TOML: {exc}") from exc
    machines = _machines(path, raw)
    pools = _pools(path, raw)
    region, profile = _secrets(path, raw, pools)
    host = None
    if "controller_host" in raw:
        try:
            host = controller.validate_target(_text(path, "the top level", "controller_host", raw["controller_host"]))
        except controller.ControllerError as exc:
            raise FleetConfigError(f"{path}: {exc}") from None
    keep = raw.get("archive_keep_runs")
    if keep is not None and (type(keep) is not int or keep < 1):
        raise FleetConfigError(f"{path}: archive_keep_runs must be a positive whole number")
    identity = raw.get("billing_identity")
    try:
        if identity is not None:
            identity = _text(path, "the top level", "billing_identity", identity)
            initiator.of(identity)
    except ValueError as exc:
        raise FleetConfigError(f"{path}: {exc}") from None
    bucket = raw.get("journal_backup_bucket")
    prefix = raw.get("journal_backup_prefix")
    if bucket is not None and (
        not isinstance(bucket, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
    ):
        raise FleetConfigError(f"{path}: journal_backup_bucket must be an owner-provisioned S3 bucket name")
    if prefix is not None and (
        not isinstance(prefix, str)
        or not prefix
        or prefix.startswith("/")
        or ".." in prefix.split("/")
        or any(ord(c) < 32 for c in prefix)
    ):
        raise FleetConfigError(f"{path}: journal_backup_prefix must be a relative S3 object prefix")
    if (bucket is None) != (prefix is None):
        raise FleetConfigError(f"{path}: journal_backup_bucket and journal_backup_prefix must be set together")
    return FleetConfig(
        path=path,
        machines=machines,
        pools=pools,
        secrets_region=region,
        secrets_profile=profile,
        controller_host=host,
        archive_keep_runs=keep,
        billing_identity=identity,
        journal_backup_bucket=bucket,
        journal_backup_prefix=prefix,
        results_archive_root=(
            _text(path, "the top level", "results_archive_root", raw["results_archive_root"])
            if "results_archive_root" in raw
            else None
        ),
    )


def _secrets(path: Path, raw: dict[str, Any], pools: tuple[Pool, ...]) -> tuple[str | None, str | None]:
    """`secrets_region` and `secrets_profile`. The region is required once
    a credential reads ssm:, since a parameter read in the wrong region
    does not exist."""
    top = "the top level"
    region = _text(path, top, _SECRETS_REGION, raw[_SECRETS_REGION]) if _SECRETS_REGION in raw else None
    profile = _text(path, top, _SECRETS_PROFILE, raw[_SECRETS_PROFILE]) if _SECRETS_PROFILE in raw else None
    if region is None:
        for pool in pools:
            for key in CREDENTIAL_KEYS:
                value = getattr(pool, key)
                if value is not None and ssm_parameter(value) is not None:
                    raise FleetConfigError(
                        f"{path}: pool `{pool.name}` `{key}` reads ssm:, which needs the top-level "
                        f"`{_SECRETS_REGION}`: the AWS region its parameters are read in (there is no default)"
                    )
    return region, profile


def _source(path: Path, where: str, key: str, value: object) -> str:
    """A credential setting: a non-empty file path, or `ssm:<parameter
    name>`. Any other prefix is an error naming the key, never the value."""
    text = _text(path, where, key, value)
    parameter = ssm_parameter(text)
    if parameter is not None:
        if not _SSM_NAME.fullmatch(parameter):
            raise FleetConfigError(
                f"{path}: {where} `{key}` reads ssm: without a parameter name (letters, digits and _.-/ after ssm:)"
            )
    elif _PREFIX.match(text):
        raise FleetConfigError(
            f"{path}: {where} `{key}` starts with a prefix cassini does not read: a credential is a file "
            f"path or {SSM_PREFIX}<parameter name> (a path that starts with a word and a colon is written ./word:...)"
        )
    return text


def _machines(path: Path, raw: dict[str, Any]) -> tuple[Machine, ...]:
    _reject_unknown(path, "the top level", raw, _TOP_LEVEL_KEYS)
    entries = raw.get("machine", [])
    if not isinstance(entries, list):
        raise FleetConfigError(f"{path}: `machine` must be an array of tables ([[machine]])")
    machines: list[Machine] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries, start=1):
        where = f"machine #{index}"
        _reject_unknown(path, where, entry, _MACHINE_KEYS | {_ENV_KEY})
        name = _text(path, where, "name", entry.get("name"))
        if name in seen:
            raise FleetConfigError(f"{path}: machine `{name}` is declared twice")
        seen.add(name)
        named = f"machine `{name}`"
        max_runs = _whole(path, named, "max_runs", entry.get("max_runs"), 0)
        alias = _text(path, named, "ssh_alias", entry.get("ssh_alias", name))
        env = _env(path, named, entry)
        machines.append(Machine(name=name, kind=Kind.PERMANENT, ssh_alias=alias, max_runs=max_runs, env=env))
    return tuple(machines)


def _whole(path: Path, where: str, key: str, value: object, minimum: int) -> int:
    # bool is an int subclass; `max_servers = true` is a typo, not a 1.
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise FleetConfigError(f"{path}: {where} needs `{key}`, a whole number of {minimum} or more")
    return value


# The longest a pool's timeout may be, in minutes: a day (cassini-2i57.62).
# Past it a timeout is a typo, and one long enough that no date can hold its
# server's creation plus it would stop every look of the fleet, not just
# that server's.
_TIMEOUT_MAX_MINUTES = 24 * 60


def _timeout_minutes(path: Path, where: str, key: str, value: object) -> int:
    """A pool's `*_timeout_minutes`: a whole number from 1 to a day."""
    minutes = _whole(path, where, key, value, 1)
    if minutes > _TIMEOUT_MAX_MINUTES:
        raise FleetConfigError(
            f"{path}: {where} `{key}` is {minutes}, more than {_TIMEOUT_MAX_MINUTES} minutes (24 hours): a timeout "
            "past a day is a typo, and one long enough could time a server past what a date can hold"
        )
    return minutes


def _names(path: Path, where: str, key: str, value: object, *, required: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise FleetConfigError(f"{path}: {where} `{key}` must be a list of non-empty strings")
    if required and not value:
        raise FleetConfigError(f"{path}: {where} `{key}` must name at least one")
    return tuple(value)


def _text(path: Path, where: str, key: str, value: object) -> str:
    """`value`, a string with something in it, or the refusal that names
    `key`: the one check of every text setting, a machine's or a pool's
    name, an image, an archive_root and an ssh_alias included (the review's
    DRY-21)."""
    if not isinstance(value, str) or not value.strip():
        raise FleetConfigError(f"{path}: {where} needs a non-empty `{key}`")
    return value


def _pools(path: Path, raw: dict[str, Any]) -> tuple[Pool, ...]:
    """Every pool, in the order the file lists them. A single `[pool]`
    table is the one-element list it was before pools were a list."""
    entries = raw.get("pool")
    if entries is None:
        return ()
    if isinstance(entries, dict):
        return (_pool(path, "[pool]", entries),)
    if not isinstance(entries, list):
        raise FleetConfigError(f"{path}: `pool` must be a table ([pool]) or an array of tables ([[pool]])")
    pools: list[Pool] = []
    for index, entry in enumerate(entries, start=1):
        where = f"pool #{index}"
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            where = f"pool `{entry['name']}`"
        pool = _pool(path, where, entry)
        if any(p.name == pool.name for p in pools):
            raise FleetConfigError(
                f"{path}: pool `{pool.name}` is declared twice; a server's name and its cassini.pool label "
                "say which pool it belongs to, so each name may be used once"
            )
        pools.append(pool)
    return tuple(pools)


def _provider(path: Path, where: str, entry: dict[str, Any]) -> Provider:
    value = entry.get("provider", Provider.HETZNER.value)
    try:
        return Provider(value)
    except ValueError:
        allowed = ", ".join(p.value for p in Provider)
        raise FleetConfigError(f"{path}: {where} `provider` {value!r} is not one of {allowed}") from None


def _reject_other_providers_keys(path: Path, where: str, entry: dict[str, Any], provider: Provider) -> None:
    """A key that belongs to the other provider, named as such: `ssh_keys`
    on an AWS pool is a misunderstanding, not a typo."""
    for other, keys in _PROVIDER_KEYS.items():
        foreign = sorted(set(entry) & (keys - _PROVIDER_KEYS[provider]))
        if other is not provider and foreign:
            raise FleetConfigError(
                f"{path}: {where} is a {provider.value} pool, but {', '.join(foreign)} only a {other.value} pool takes"
            )


def _aws_options(path: Path, where: str, entry: dict[str, Any]) -> AwsOptions:
    missing = sorted(_AWS_REQUIRED - set(entry))
    if missing:
        raise FleetConfigError(
            f"{path}: {where} is an aws pool and is missing {', '.join(missing)}: "
            "the AWS profile its credentials come from, and whether it buys spot or on-demand"
        )
    try:
        market = Market(entry["market"])
    except ValueError:
        allowed = ", ".join(m.value for m in Market)
        raise FleetConfigError(f"{path}: {where} `market` {entry['market']!r} is not one of {allowed}") from None
    whole = {key: _whole(path, where, key, entry[key], 1) for key in _AWS_WHOLE if key in entry}
    return AwsOptions(
        profile=_text(path, where, "profile", entry["profile"]),
        market=market,
        region=_text(path, where, "region", entry["region"]) if "region" in entry else None,
        **whole,
    )


def _pool(path: Path, where: str, entry: object) -> Pool:
    if not isinstance(entry, dict):
        raise FleetConfigError(f"{path}: {where} must be a table")
    provider = _provider(path, where, entry)
    _reject_other_providers_keys(path, where, entry, provider)
    _reject_unknown(path, where, entry, _POOL_KEYS | _PROVIDER_KEYS[provider] | {_ENV_KEY})
    missing = sorted(_POOL_REQUIRED - set(entry))
    if missing:
        why = (
            "; archive_root is where a server's results are copied before it is deleted, "
            "and without it no such deletion can go ahead"
            if "archive_root" in missing
            else ""
        )
        raise FleetConfigError(f"{path}: {where} is missing {', '.join(missing)}{why}")
    name = _text(path, where, "name", entry["name"])
    if not _POOL_NAME.fullmatch(name):
        raise FleetConfigError(
            f"{path}: {where} `name` {name!r} must be a lowercase DNS label of at most 52 characters "
            "(a-z, 0-9 and inner hyphens): it becomes each server's name and Tailscale hostname"
        )
    image = _text(path, where, "image", entry["image"])
    # Only the keys the file sets, so an absent one takes Pool's default.
    optional: dict[str, Any] = {}
    for key in ("idle_timeout_minutes", "unreachable_timeout_minutes", "provision_timeout_minutes"):
        if key in entry:
            optional[key.replace("_minutes", "_s")] = _timeout_minutes(path, where, key, entry[key]) * 60
    for key in (*_POOL_TEXT, *_HETZNER_TEXT):
        if key in entry:
            read = _source if key in CREDENTIAL_KEYS else _text
            optional[key] = read(path, where, key, entry[key])
    if optional.get("ssh_user", FLEET_USER) != FLEET_USER:
        raise FleetConfigError(
            f"{path}: {where} `ssh_user` {optional['ssh_user']!r} is not the fleet image's user {FLEET_USER!r}: "
            "the servers' cloud-init creates that user alone and authorizes the fleet's key for it, so a server "
            "reached as anyone else lets nobody log in; leave `ssh_user` out"
        )
    if _POOL_PREPULL_KEY in entry:
        optional["prepull_images"] = _names(path, where, _POOL_PREPULL_KEY, entry[_POOL_PREPULL_KEY], required=False)
    if _POOL_RETENTION_KEY in entry:
        days = _whole(path, where, _POOL_RETENTION_KEY, entry[_POOL_RETENTION_KEY], 1)
        optional["snapshot_retention_s"] = days * _DAY_S
    if provider is Provider.AWS:
        optional["aws"] = _aws_options(path, where, entry)
    if _ENV_KEY in entry:
        optional["env"] = _env(path, where, entry)
    if _POOL_MIN_IDLE_KEY in entry:
        optional["min_idle_servers"] = _min_idle(path, where, entry)
    return Pool(
        name=name,
        max_servers=_whole(path, where, "max_servers", entry["max_servers"], 0),
        runs_per_server=_whole(path, where, "runs_per_server", entry["runs_per_server"], 1),
        server_types=_names(path, where, "server_types", entry["server_types"], required=True),
        locations=_names(path, where, "locations", entry["locations"], required=True),
        image=image,
        provider=provider,
        ssh_keys=_names(path, where, "ssh_keys", entry.get("ssh_keys", []), required=False),
        firewalls=_names(path, where, "firewalls", entry.get("firewalls", []), required=False),
        archive_root=_text(path, where, "archive_root", entry["archive_root"]),
        **optional,
    )


def _env(path: Path, where: str, entry: dict[str, Any]) -> dict[str, str]:
    """The entry's `env` table as the strings the run's shell will see; empty
    when it has none. The rules are the profile's too (runenv.parse_env_table,
    cassini-2i57.10), so a value reads the same from either file."""
    return runenv.parse_env_table(entry.get(_ENV_KEY, {}), error=FleetConfigError, where=f"{path}: {where}")


def _min_idle(path: Path, where: str, entry: dict[str, Any]) -> int:
    """`min_idle_servers`: a whole number, at most the pool's max_servers,
    since the pool can never hold more idle servers than servers."""
    count = _whole(path, where, _POOL_MIN_IDLE_KEY, entry[_POOL_MIN_IDLE_KEY], 0)
    ceiling = _whole(path, where, "max_servers", entry["max_servers"], 0)
    if count > ceiling:
        raise FleetConfigError(
            f"{path}: {where} `{_POOL_MIN_IDLE_KEY}` is {count}, more than its max_servers {ceiling}: "
            "a pool cannot keep more idle servers than it may hold"
        )
    return count


def _reject_unknown(path: Path, where: str, table: object, allowed: frozenset[str]) -> None:
    if not isinstance(table, dict):
        raise FleetConfigError(f"{path}: {where} must be a table")
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise FleetConfigError(
            f"{path}: {where} has unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}"
        )
