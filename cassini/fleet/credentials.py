"""The one reader of the fleet's credentials (cassini-2i57.5).

A credential setting names where its secret is, never the secret
(fleet/config.py): a file path, or `ssm:<parameter name>` in AWS SSM
Parameter Store, where the controller keeps them. `Credentials.read` serves
every credential the fleet reads, the Hetzner token, the Tailscale auth key
and the ssh public key, and the fake provider calls it too, to know what to
cut out of the cloud-init it records. Before it, each was read by its own
copy, and the fake kept a fifth "as service.py reads it" (DRY-14).

Each secret is read when the command first uses it, and held in memory, in
this object, for the command that built it (fleet/context.py builds one per
command): the Hetzner token when its pool is listed, the ssh key before a
server is read and before a create authorizes it, the Tailscale auth key
when a create renders its cloud-init (cassini-2i57.31). A command that uses
none of them reads none: `fleet status`, `kill` and the cron reconcile go on
when only the auth key cannot be read. Before, every command read every
ssm: value when it started, and stopped when any one could not be.

An ssm: parameter that cannot be read, or holds nothing, is
ParameterUnreadable: it stops the command that uses it with exit 2, naming
the parameter (cassini-2i57.5's E2), so a layer that reports a failure as
one pool's or one create's lets it through. The one exception is below: the
ssh key, when SSM cannot be read and an earlier command left it in RAM. A
file that cannot be read is the CredentialUnreadable its reader turns into
that pool's or that create's error, as before.

A value read from SSM is written nowhere, with one exception: an ssm:
identity_file. ssh reads its key from a file, and the fleet's ssh
configuration (fleet/sshconfig.py) names that file for every process, cron's
reconcile and a run alike. So the key goes to one stable per-user file in
RAM, `<RAM>/cassini-fleet-<uid>/<parameter, its / as +>.key`, the directory
0700 and the file 0600, replaced (atomically) only when what SSM holds
differs, and never removed at exit, since another process's ssh may be using
it; RAM is gone at reboot. Its path is chosen when the context is built,
since the ssh configuration names it before anything is read
(`ssh_identity`); the key is written at its first use (`write_identity`).

RAM is /dev/shm. The directory there is used only when it is a real
directory of this user's, never a link, since anyone can write to /dev/shm.
When /dev/shm is missing, or its directory cannot be made or is a link, a
file or another user's, the key goes to $XDG_RUNTIME_DIR under the same
rule; with neither, an ssm: identity is refused, saying why each was.
Beside the key goes `<file>.pub`, the public key every new server authorizes
(fleet/cloudinit.py reads the .pub beside identity_file), taken from the
key's own OpenSSH header.

That file is also how a rotated key is noticed, and what a command reads
servers with while SSM cannot be (cassini-2i57.34). Every read SSM answers
is compared with the file, which is replaced when they differ, so the file
holds the newest key this machine was given. When SSM does not answer with
the parameter at all (ParameterNotRead: AWS refused the read or could not be
reached), the key in the file is used instead, and one line on stderr says
so, naming the parameter, AWS's error and the file. Only a file as this
module writes it counts: a regular file, not a link, 0600 and this user's,
not empty; with none, the command stops with exit 2 as above. A parameter
SSM answers with nothing, or answers does not exist (ParameterNotFound),
was read: exit 2 even with a key held, since the key may have been taken
away on purpose. A key
rotated away since this machine last read SSM authenticates on no server
that authorizes only the new one, and ssh reports that as a transport
failure, so those servers read incomplete (fleet/policy.py says what a look
of incomplete readings deletes).

No error shows what a file or a parameter holds.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import stat
import struct
import sys
from collections.abc import Callable
from pathlib import Path

from cassini import fsutil
from cassini.fleet.config import FleetConfigError, ssm_parameter
from cassini.fleet.domain import Pool
from cassini.fleet.ports import ParameterAbsent, ProviderError

# Linux's RAM filesystem. A module constant, so a test names its own.
SHM_DIR = Path("/dev/shm")
_RUNTIME_ENV = "XDG_RUNTIME_DIR"

# Reads one SSM parameter's value by name (aws.ParameterStore.read).
ParameterReader = Callable[[str], str]

# A private key in OpenSSH's own format, the one ssh-keygen writes by default.
_OPENSSH_KEY = re.compile(r"-----BEGIN OPENSSH PRIVATE KEY-----\s+(.+?)\s+-----END OPENSSH PRIVATE KEY-----", re.DOTALL)
_OPENSSH_MAGIC = b"openssh-key-v1\x00"


def credential_label(pool: Pool, key: str) -> str:
    """How an error names the credential setting `key` of `pool`."""
    return {
        "token_file": f"pool {pool.name}: the Hetzner token",
        "tailscale_authkey_file": "the Tailscale auth key",
        "identity_file": f"pool {pool.name}: the ssh identity",
    }[key]


class CredentialUnreadable(FleetConfigError):
    """A credential's file or parameter cannot be read, or holds nothing.
    The message names where it was looked for, never what it holds."""


class ParameterUnreadable(CredentialUnreadable):
    """An ssm: parameter cannot be read, or holds nothing. It stops the
    command that uses it (exit 2, cassini-2i57.5's E2) wherever that first
    use is: a layer that reports one pool's or one create's failure and goes
    on lets this through."""


class ParameterNotRead(ParameterUnreadable):
    """SSM did not answer with the parameter: AWS refused the read or could
    not be reached. The one failure a key held in RAM answers (cassini-2i57.34)."""


class Credentials:
    """Every credential one command reads, through one reader.

    `region` and `profile` are the configuration's secrets_region and
    secrets_profile; `store` builds the SSM reader, once, on the first ssm:
    value (fleet/context.py hands in aws.parameter_store's). Without a
    store, an ssm: value is refused.
    """

    def __init__(
        self,
        *,
        region: str | None = None,
        profile: str | None = None,
        store: Callable[[], ParameterReader] | None = None,
    ) -> None:
        self._region = region
        self._profile = profile
        self._store = store
        self._reader: ParameterReader | None = None
        self._parameters: dict[str, str] = {}
        # Each ssm: identity's RAM file, by path: its source and how an
        # error names it; and the ones this command has written.
        self._identities: dict[str, tuple[str, str]] = {}
        self._written: set[str] = set()

    @staticmethod
    def where(source: str) -> str:
        """Where `source` is, as an error names it: `file <path>`, or `in
        the SSM parameter <name>`."""
        parameter = ssm_parameter(source)
        return f"file {Path(source).expanduser()}" if parameter is None else f"in the SSM parameter {parameter}"

    def read(self, source: str, what: str, *, required: bool = True) -> str:
        """What `source` holds, stripped: a file's contents, or an SSM
        parameter's value, read once per command, the first time it is
        asked for. `what` names the credential in an error ("the Tailscale
        auth key").

        Raises CredentialUnreadable naming the file or the parameter: one
        that does not exist or cannot be read, or, when `required`, holds
        nothing but whitespace; for a parameter, ParameterUnreadable.
        """
        parameter = ssm_parameter(source)
        value = self._file(source, what) if parameter is None else self._parameter(parameter, what)
        value = value.strip()
        if required and not value:
            empty = CredentialUnreadable if parameter is None else ParameterUnreadable
            raise empty(f"{what} {self.where(source)} is empty")
        return value

    def ssh_identity(self, source: str, what: str) -> str:
        """The path ssh reads the key `source` names from: `source` itself
        for a file; for ssm:, its RAM file (module docstring), named now and
        written by write_identity() at the key's first use. Reads no
        parameter. Raises CredentialUnreadable when no RAM directory can
        hold the key."""
        parameter = ssm_parameter(source)
        if parameter is None:
            return source
        path = str(_ram_directory() / (parameter.replace("/", "+") + ".key"))
        self._identities[path] = (source, what)
        return path

    def write_identity(self, identity_file: str) -> None:
        """Put the key in the RAM file `identity_file` (ssh_identity's path
        for an ssm: identity), with its .pub, unless this command has
        already: the first use of the key, before ssh reads a server with it
        or a new server's cloud-init authorizes it. Nothing for a key file.

        When SSM cannot be read (ParameterNotRead), the key an earlier
        command left in that file is used, and said so on stderr, once
        (cassini-2i57.34): _held_key() says which file is one.

        Raises ParameterUnreadable for a parameter that cannot be read with
        no key held, or that SSM answers with nothing, and
        CredentialUnreadable for a RAM file that cannot be written.
        """
        pending = self._identities.get(identity_file)
        if pending is None or identity_file in self._written:
            return
        source, what = pending
        target = Path(identity_file)
        try:
            key = self.read(source, what) + "\n"
        except ParameterNotRead as unread:
            held = _held_key(target)
            if held is None:
                raise
            _say(f"{unread}; using the key an earlier command read from it, held in RAM at {target}")
            key = held
        public = target.with_name(target.name + ".pub")
        authorized = public_key(key)
        refused = _claim(target.parent)
        if refused is not None:
            raise CredentialUnreadable(f"{what} {self.where(source)} cannot be written: {refused}")
        try:
            _replace_if_differs(target, key)
            if authorized is None:
                # Never leave an older key's .pub to be authorized.
                public.unlink(missing_ok=True)
            else:
                _replace_if_differs(public, authorized + "\n")
        except OSError as exc:
            raise CredentialUnreadable(
                f"{what} {self.where(source)} cannot be written to {target}: {type(exc).__name__}"
            ) from None
        self._written.add(identity_file)

    def _file(self, source: str, what: str) -> str:
        path = Path(source).expanduser()
        try:
            return path.read_text()
        except FileNotFoundError:
            raise CredentialUnreadable(f"{what} file {path} does not exist") from None
        except (OSError, UnicodeDecodeError) as exc:
            raise CredentialUnreadable(f"{what} file {path} cannot be read: {type(exc).__name__}") from None

    def _parameter(self, name: str, what: str) -> str:
        if name in self._parameters:
            return self._parameters[name]
        if self._region is None or self._store is None:
            raise ParameterUnreadable(
                f"{what} is read from the SSM parameter {name}, and no secrets_region says where to read it"
            )
        detail = f"AWS profile {self._profile or 'default'}, region {self._region}"
        try:
            if self._reader is None:
                self._reader = self._store()
            value = self._reader(name)
        except ParameterAbsent as exc:
            # SSM was read and says the parameter is gone: exit 2 even with a
            # key held, like an emptied one.
            raise ParameterUnreadable(_unread(what, name, detail, exc)) from None
        except ProviderError as exc:
            raise ParameterNotRead(_unread(what, name, detail, exc)) from None
        self._parameters[name] = value
        return value


def _unread(what: str, name: str, detail: str, exc: Exception) -> str:
    return f"{what} cannot be read from the SSM parameter {name} ({detail}): {exc}"


def _ram_directory() -> Path:
    """`/dev/shm/cassini-fleet-<uid>`, or `$XDG_RUNTIME_DIR/cassini-fleet-<uid>`
    when /dev/shm is missing or its directory cannot hold a key (_claim):
    the first that can, made 0700 when missing. Raises CredentialUnreadable
    saying why each was refused."""
    runtime = os.environ.get(_RUNTIME_ENV)
    refused: list[str] = []
    # The XDG Base Directory spec: a relative $XDG_RUNTIME_DIR is ignored, so
    # it is never resolved against the working directory.
    relative = bool(runtime) and not os.path.isabs(runtime or "")
    runtime_missing = (
        f"${_RUNTIME_ENV} is relative ({runtime!r}), which the XDG spec says to ignore"
        if relative
        else f"${_RUNTIME_ENV} names none"
    )
    for base, missing in (
        (SHM_DIR, f"there is no {SHM_DIR}"),
        (Path(runtime) if runtime and not relative else None, runtime_missing),
    ):
        if base is None or not base.is_dir():
            refused.append(missing)
            continue
        directory = base / f"cassini-fleet-{os.getuid()}"
        why = _claim(directory)
        if why is None:
            return directory
        refused.append(why)
    raise CredentialUnreadable(
        "an ssm: identity_file needs a RAM directory to hold the key ssh reads, a directory of this user's "
        f"and never a link: {'; '.join(refused)}"
    )


def _claim(directory: Path) -> str | None:
    """Make `directory` 0700 when it is missing. None when it is then a
    directory (not a link) this user owns; else why it cannot hold a key."""
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        return f"{directory} cannot be made: {type(exc).__name__}"
    try:
        found = os.lstat(directory)
        if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
            return f"{directory} is not a directory of this user's (a link, a file, or another user's); remove it"
        if stat.S_IMODE(found.st_mode) != 0o700:
            os.chmod(directory, 0o700)
    except OSError as exc:
        return f"{directory} cannot be used: {type(exc).__name__}"
    return None


def _held_key(path: Path) -> str | None:
    """The key an earlier command left in the RAM file `path`, when it is
    one _replace_if_differs() wrote: in a directory _claim() accepts, a
    regular file (never followed if a link), 0600 and this user's, holding
    text. Else None: a link may name anything, ssh refuses a private key
    others can read, and an empty file is no key."""
    if _claim(path.parent) is not None:
        return None
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
            found = os.fstat(handle.fileno())
            if not stat.S_ISREG(found.st_mode) or stat.S_IMODE(found.st_mode) != 0o600 or found.st_uid != os.getuid():
                return None
            data = handle.read()
    except OSError:
        return None
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return None
    return text if text.strip() else None


def _say(line: str) -> None:
    """`line` on stderr, as one line. sys.stderr is looked up at each call:
    it is the command's own (cron sends it to its log; a test runner swaps
    it per command)."""
    print(" ".join(line.splitlines()), file=sys.stderr)


def _replace_if_differs(path: Path, text: str) -> None:
    """Make `path` a 0600 file holding `text`, by atomic replace, unless it
    is one already: a reader sees the old file or the new, whole."""
    data = text.encode()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        current = None
    else:
        with os.fdopen(fd, "rb") as handle:
            found = os.fstat(handle.fileno())
            usable = stat.S_ISREG(found.st_mode) and stat.S_IMODE(found.st_mode) == 0o600
            current = handle.read() if usable else None
    if current == data:
        return
    # The one atomic write (fsutil.write_atomically, cassini-2i57.18):
    # synced, so the file the replace publishes is the machine's last word.
    fsutil.write_atomically(path, data, fsync=True)


def public_key(private_key: str) -> str | None:
    """The authorized_keys line (`<type> <base64>`) of an OpenSSH private
    key, or None for a key in another format.

    OpenSSH's key format (PROTOCOL.key in OpenSSH's source) is the magic
    `openssh-key-v1\\0`, then the cipher name, the kdf name and the kdf
    options, the number of keys, and each key's public blob, all in the
    clear, even for a key whose private part is encrypted. A blob is ssh's
    wire format, its key type first. Read here because ssh-keygen -y is a
    process, which fleet code other than probe.py may not start
    (tests/test_import_boundaries.py).
    """
    match = _OPENSSH_KEY.search(private_key)
    if match is None:
        return None
    try:
        blob = base64.b64decode("".join(match.group(1).split()), validate=True)
    except (binascii.Error, ValueError):
        return None
    if not blob.startswith(_OPENSSH_MAGIC):
        return None
    at = len(_OPENSSH_MAGIC)

    def field(data: bytes, offset: int) -> tuple[bytes, int]:
        (size,) = struct.unpack_from(">I", data, offset)
        start = offset + 4
        if start + size > len(data):
            raise ValueError("a field runs past the end")
        return data[start : start + size], start + size

    try:
        for _ in range(3):  # cipher, kdf, kdf options
            _, at = field(blob, at)
        (count,) = struct.unpack_from(">I", blob, at)
        if count != 1:
            return None
        public, _ = field(blob, at + 4)
        key_type, _ = field(public, 0)
        name = key_type.decode("ascii")
    except (struct.error, ValueError, UnicodeDecodeError):
        return None
    if not re.fullmatch(r"[a-z0-9@.-]+", name):
        return None
    return f"{name} {base64.b64encode(public).decode('ascii')}"
