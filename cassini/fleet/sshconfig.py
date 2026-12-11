"""The generated SSH configuration for temporary servers.

A temporary server is reached by the alias `fleet-<name>`
(domain.EPHEMERAL_ALIAS_PREFIX), which is what REMOTE_TEST_HOST is set to
when cassini talks to it. `write()` turns the providers' listing into
`~/.ssh/cassini-fleet.conf` (or the file `CASSINI_FLEET_SSH_CONFIG` names),
one `Host` per server, and the owner pulls the file into `~/.ssh/config`
once, with the `Include` line `write()` returns. Every fleet command that
lists servers rewrites it (fleet/cli.py, cassini-9rx5.21). The file mirrors
the worker listing. Active builders have separate lifecycle-owned sections:
worker refreshes preserve them, and confirmed deletion removes their exact id.

Each pool's servers sit under a `# pool <name>` line and are reached the way
that pool says (`Pool.ssh_user`, `identity_file`, `tailnet_domain`). A pool
whose listing failed keeps the hosts the file already held for it: its
servers still exist, and a run on one is still followed over its alias.

A fleet server is reachable only over the tailnet (cassini-9rx5.11): its
Hetzner firewall lets no TCP in, so its public address refuses ssh. Its
cloud-init joins Tailscale under the server's name, so each Host's HostName is
that MagicDNS name, `<name>.<tailnet domain>`, or the bare name when no domain
is configured.

cassini's ssh calls are non-interactive (`ssh <host> <cmd>`, from cron on
example too), and every temporary server is new. So each Host accepts a new
host key without asking, keys it by the server's identity rather than its
name (`HostKeyAlias fleet-<name>-<id>`: the fleet hands out no name twice,
but nothing else stops a new server from meeting an old key), and keeps
those keys out of the owner's own known_hosts.

Each Host also multiplexes every call over one connection, the lines
docs/box-provisioning-checklist.md section 6 makes mandatory: without them
each remote call opens a new session, and with lingering enabled on the
server each one sticks in logind until the user's keyring quota runs out
(cassini-wzp6). The master's socket is keyed by the user and the server's id,
so a recycled name never rides a master to a deleted server.
"""

from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import os
import re
import shlex
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from cassini import fsutil
from cassini.fleet.domain import EPHEMERAL_ALIAS_PREFIX, FLEET_LABEL, CloudServer, FleetValue, Pool

FILE_NAME = "cassini-fleet.conf"
# The file to write instead of ~/.ssh/cassini-fleet.conf. The ssh client
# configuration checked for the Include line is the `config` beside it.
PATH_ENV = "CASSINI_FLEET_SSH_CONFIG"
# Fleet host keys, apart from the owner's known_hosts: they come and go with
# the servers.
KNOWN_HOSTS_FILE = "~/.ssh/cassini-fleet.known_hosts"

# One DNS label: a server name as Tailscale names the node after it (a dot
# would make MagicDNS name a different node), and the server id. Anything
# else could also end a line or start an option in the file.
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
# A tailnet domain: dot-separated labels ("tail1234.ts.net").
_DOMAIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*")
_USER = re.compile(r"[A-Za-z_][A-Za-z0-9._-]*")
# The line each pool's hosts follow, so a later write can find them again.
_SECTION = re.compile(r"# pool ([A-Za-z0-9-]+)")
_BUILDER_SECTION = re.compile(r"# builder ([A-Za-z0-9-]+) ([A-Za-z0-9-]+)")
# ssh_config(5): a keyword is case-insensitive and is followed by spaces or
# one `=`.
_INCLUDE = re.compile(r"\s*include(?:\s*=\s*|\s+)(.*)", re.IGNORECASE)


@dataclass(frozen=True)
class SshConfig:
    """What `write()` wrote."""

    path: Path
    # The line the owner adds to ~/.ssh/config, once, above any Host block
    # (a line after one would belong to that Host). The CLI prints it.
    include_line: str
    # The aliases written, sorted: one per server.
    hosts: tuple[str, ...]
    # Whether the ssh client configuration beside the file (~/.ssh/config)
    # already includes it.
    included: bool = False


def default_path() -> Path:
    """`CASSINI_FLEET_SSH_CONFIG` when set, else ~/.ssh/cassini-fleet.conf."""
    given = os.environ.get(PATH_ENV)
    return Path(given) if given else Path.home() / ".ssh" / FILE_NAME


def _arg(value: str, what: str) -> str:
    """One ssh_config argument. ssh_config(5) allows double quotes around an
    argument with spaces; a quote or a control character has no safe form."""
    if not value or '"' in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{what} {value!r} cannot be written to an ssh configuration file")
    return f'"{value}"' if any(ch.isspace() for ch in value) else value


def _checked(server: CloudServer) -> CloudServer:
    for what, value in (("server name", server.name), ("server id", server.id)):
        if not _LABEL.fullmatch(value):
            raise ValueError(f"{what} {value!r} is not a single DNS label")
    return server


def _hosts(servers: Iterable[CloudServer], pool: Pool) -> list[str]:
    """One pool's Host blocks, reached the way the pool says."""
    user, tailnet_domain = pool.ssh_user, pool.tailnet_domain
    if not _USER.fullmatch(user):
        raise ValueError(f"user {user!r} is not a valid login name")
    if tailnet_domain is not None and not _DOMAIN.fullmatch(tailnet_domain):
        raise ValueError(f"tailnet domain {tailnet_domain!r} is not a DNS name")
    key = _arg(pool.identity_file, "identity file")
    lines: list[str] = []
    for server in sorted((_checked(s) for s in servers), key=lambda s: (s.name, s.id)):
        alias = EPHEMERAL_ALIAS_PREFIX + server.name
        lines += [
            "",
            f"Host {alias}",
            f"    HostName {server.name}.{tailnet_domain}" if tailnet_domain else f"    HostName {server.name}",
            f"    User {user}",
            f"    IdentityFile {key}",
            "    IdentitiesOnly yes",
            f"    HostKeyAlias {alias}-{server.id}",
            "    StrictHostKeyChecking accept-new",
            f"    UserKnownHostsFile {KNOWN_HOSTS_FILE}",
            "    ControlMaster auto",
            f"    ControlPath ~/.ssh/cm-%r@{EPHEMERAL_ALIAS_PREFIX}{server.id}:%p",
            "    ControlPersist 10m",
            "    ServerAliveInterval 30",
            "    ServerAliveCountMax 3",
        ]
    return lines


def _sections(path: Path) -> dict[str, list[str]]:
    """Each pool's lines in the file already there, by pool name; {} when
    there is no file, or it holds no section (one written before pools had
    them)."""
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return {}
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        match = _SECTION.fullmatch(line)
        if match:
            current = sections.setdefault(match.group(1), [])
        elif _BUILDER_SECTION.fullmatch(line):
            current = None
        elif current is not None:
            current.append(line)
    return sections


def _trimmed(body: list[str]) -> list[str]:
    """A section's lines without the blank lines that end it."""
    body = list(body)
    while body and not body[-1].strip():
        body.pop()
    return body


def _builders(path: Path) -> dict[tuple[str, str], list[str]]:
    """Builder sections are owned by their bake, not by a worker listing."""
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return {}
    sections: dict[tuple[str, str], list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        match = _BUILDER_SECTION.fullmatch(line)
        if match:
            current = sections.setdefault((match.group(1), match.group(2)), [])
        elif _SECTION.fullmatch(line):
            current = None
        elif current is not None:
            current.append(line)
    return sections


def _render(
    listing: Iterable[tuple[Pool, Iterable[CloudServer] | None]], path: Path, deleted: frozenset[str]
) -> tuple[str, tuple[str, ...]]:
    lines = [
        "# Written by cassini from the fleet's server listing (cassini/fleet/sshconfig.py).",
        "# Rewritten whenever the fleet lists its servers; edits here are lost.",
    ]
    old = _sections(path)
    builders = {key: body for key, body in _builders(path).items() if key[1] not in deleted}
    named: set[str] = set()
    for pool, servers in listing:
        if not _LABEL.fullmatch(pool.name):
            raise ValueError(f"pool name {pool.name!r} is not a single DNS label")
        named.add(pool.name)
        if servers is None:
            # Not listed: what the file held for the pool is the best record
            # of its servers there is.
            body = _trimmed(old.get(pool.name, []))
        else:
            workers = []
            for server in servers:
                if server.id in deleted:
                    continue
                if server.labels.get(FLEET_LABEL) == FleetValue.BUILDER.value:
                    block = _hosts((server,), pool)
                    # A recycled name cannot retain a route or host key for
                    # its old incarnation, even if its provider id changed.
                    host_line = f"Host {EPHEMERAL_ALIAS_PREFIX}{server.name}"
                    builders = {key: old_body for key, old_body in builders.items() if host_line not in old_body}
                    builders[(pool.name, server.id)] = block
                else:
                    workers.append(server)
            body = _hosts(workers, pool)
        lines += ["", f"# pool {pool.name}", *body]
    # cassini-mkhr: one file serves every fleet configuration on this
    # machine, and a command lists only the pools of the configuration it
    # read. A pool it does not name belongs to another configuration, whose
    # placed runs still reach their machines through these hosts: keep them
    # as the file has them, until a command that lists that pool rewrites it.
    for name, body in old.items():
        if name not in named:
            lines += ["", f"# pool {name}", *_trimmed(body)]
    for (pool_name, server_id), body in sorted(builders.items()):
        lines += ["", f"# builder {pool_name} {server_id}", *_trimmed(body)]
    text = "\n".join(lines) + "\n"
    hosts = sorted(line.split()[1] for line in text.splitlines() if line.startswith("Host "))
    return text, tuple(hosts)


def _includes(config: Path, target: Path) -> bool:
    """Whether the ssh client configuration `config` has an Include line
    naming `target`: by its path, `~/`, relative to the configuration's own
    directory (ssh reads a relative user Include against ~/.ssh), or a glob."""
    try:
        text = config.read_text()
    except (OSError, UnicodeDecodeError):
        return False
    wanted = {str(target), os.path.realpath(target)}
    for line in text.splitlines():
        match = _INCLUDE.fullmatch(line)
        if match is None:
            continue
        try:
            args = shlex.split(match.group(1), comments=True)
        except ValueError:
            continue
        for arg in args:
            pattern = os.path.expanduser(arg)
            if not os.path.isabs(pattern):
                pattern = str(config.parent / pattern)
            if any(fnmatch.fnmatchcase(path, p) for path in wanted for p in (pattern, os.path.realpath(pattern))):
                return True
    return False


@contextlib.contextmanager
def _locked(lock: Path) -> Iterator[None]:
    """Hold an exclusive flock on `lock` (created owner-only if absent)."""
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write(
    listing: Iterable[tuple[Pool, Iterable[CloudServer] | None]],
    *,
    path: Path | None = None,
    deleted: frozenset[str] = frozenset(),
) -> SshConfig:
    """Rewrite the fleet's ssh configuration: one Host per listed server.

    `listing` holds each pool, in order, with its listed servers, or None
    when its listing failed: that pool keeps the hosts the file already had
    for it. A pool the listing does not name keeps its hosts too: it belongs
    to another fleet configuration on this machine (cassini-mkhr). Each
    pool's hosts use its own `ssh_user`, `identity_file`, and
    `tailnet_domain`. The file is replaced atomically (a temporary file in
    the same directory, then os.replace), so ssh reads the old file or the
    new one and never part of either; and it is owner-only, because it
    lists host names and key paths. A value that cannot be written safely
    raises ValueError before anything on disk changes.
    """
    path = path or default_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The write reads the file it replaces (the sections of pools this
    # listing does not name, and of a pool whose listing failed), so two
    # fleet commands writing at once would lose one's update: hold an
    # exclusive lock beside the file from the read to the replace.
    with _locked(path.parent / f".{path.name}.lock"):
        text, hosts = _render(listing, path, deleted)
        # The one atomic write (fsutil.write_atomically, cassini-2i57.18):
        # synced, so the file the replace publishes is the machine's last
        # word, and owner-only, because it lists host names and key paths.
        fsutil.write_atomically(path, text, fsync=True, mode=0o600)
    return SshConfig(
        path=path,
        include_line=f"Include {_arg(str(path), 'path')}",
        hosts=hosts,
        included=_includes(path.parent / "config", path),
    )
