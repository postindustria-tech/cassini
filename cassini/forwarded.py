"""What a launch forwards: the caller's shell first, then its profile's secrets file (cassini-ud13).

A profile's `forward_env` names variables a run needs but cassini must not
know, such as salesagent's GAM credentials. They were read only from the
caller's own environment, and an agent's shell has none of them, so every
salesagent full run recorded "GAM: not configured". The profile's secrets
file holds them on the machine the launch starts from:

    ~/.config/cassini/<profile name>.env     ($XDG_CONFIG_HOME/cassini/ when set)

`$CASSINI_SECRETS_DIR` names another directory, which is how the tests keep
every launch away from the owner's real files.

The file holds one `NAME=value` per line, NAME in capitals, digits and `_`
(`NAME` below says why not lower case). Blank lines and lines whose first
character other than spaces is `#` are skipped; a `#` later in a line is part
of the value. One pair of surrounding single or double quotes is stripped,
and nothing else is unescaped. A value is one line, so a JSON credential such
as GAM_SERVICE_ACCOUNT_JSON goes in minified, its own `\\n` escapes as they
are. A name set on two lines takes the later line's value. Only the names
the launch forwards are taken; any other name is ignored, and the caller is
told its name, never its value. One whose value is empty, or only `=`, is not
named but counted as a line: a base32 key fragment's `=` padding would
otherwise parse its text as a name.

The shell wins: the file fills only a name the shell leaves unset or empty,
and an empty value in the file fills nothing. What the file holds is a
secret, so it is refused, with a reason naming no value, unless it is a
regular file (not a symbolic link) owned by the caller with no permission
bit for its group or anyone else (mode 600 or stricter), and outside the
repository being launched, which the sync would copy to the box. No file is
a complete answer, and silent. A launch whose profile forwards no name of
its own does not read the file at all (main._forwarded()).

Pure, standard library only: `main` turns a refusal into its exit and
prints what this returns.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

# Names the directory the secrets files are read from, in place of the
# default; the tests point it at a directory of their own.
DIR_ENV = "CASSINI_SECRETS_DIR"

# A name in the file: capitals, digits and _, not starting with a digit.
# Narrower than runenv.ENV_NAME on purpose. A name the launch does not
# forward is printed, so a line that is not a pair must never parse as one:
# a key pasted across lines leaves a base64 or hex fragment such as
# `MIIEvQIBADANBg...kqhkiG9w0==`, which runenv.ENV_NAME would take for a
# name and which this does not.
NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


class Refused(Exception):
    """The secrets file cannot be used. `why` names no value it holds."""

    def __init__(self, path: Path, why: str) -> None:
        super().__init__(f"{path}: {why}")
        self.path = path
        self.why = why


@dataclass(frozen=True)
class Forwarded:
    """What one launch forwards, and where each value came from."""

    # Every forwarded name and its value: the shell's, else the file's. Not
    # in the repr, which a traceback or a debugger prints.
    values: dict[str, str] = field(default_factory=dict, repr=False)
    # The names whose value came from the file, sorted.
    from_file: tuple[str, ...] = ()
    # The file that was looked for, or None when the launch has no profile.
    path: Path | None = None
    # Whether that file was there, and passed every check (`cassini env`).
    found: bool = False
    # Names the file sets that this launch does not forward, sorted.
    ignored: tuple[str, ...] = ()
    # Lines setting such a name to no value (empty, or only `=`), not named.
    ignored_lines: int = 0

    @property
    def from_shell(self) -> dict[str, str]:
        """The values the caller's shell gave."""
        return {k: v for k, v in self.values.items() if k not in self.from_file}


def directory() -> Path:
    """Where the secrets files live, read when called."""
    named = os.environ.get(DIR_ENV)
    if named:
        return Path(named)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "cassini"


def path_for(profile_name: str | None) -> Path | None:
    """The secrets file of the profile named `profile_name`, or None for a
    launch with no profile, or a name that is not one file name."""
    if not profile_name or profile_name in (".", "..") or "/" in profile_name or os.sep in profile_name:
        return None
    return directory() / f"{profile_name}.env"


def _unquoted(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse(text: str, path: Path) -> list[tuple[str, str]]:
    """The file's pairs, one per line, in order; `Refused` naming the line
    by its number, never its text, for one that is not a pair."""
    pairs: list[tuple[str, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, equals, value = stripped.partition("=")
        name = name.strip()
        if not equals or not NAME.fullmatch(name):
            raise Refused(
                path,
                f"line {number} is not NAME=value (a name in capitals, digits and _, `=`, and the value "
                "on the same line)",
            )
        pairs.append((name, _unquoted(value.strip())))
    return pairs


def _read(path: Path) -> str | None:
    """The file's text, None when there is none, `Refused` when it cannot be
    trusted. Opened before it is checked, without following a link, so the
    file checked is the file read."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Refused(path, "it is a symbolic link; put the file itself there, mode 600") from None
        raise Refused(path, f"it cannot be opened ({exc.strerror})") from None
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Refused(path, "it is not a regular file")
        if info.st_uid != os.getuid():
            raise Refused(path, f"it is owned by uid {info.st_uid}, not by you (uid {os.getuid()})")
        if info.st_mode & 0o077:
            mode = stat.S_IMODE(info.st_mode)
            raise Refused(
                path,
                f"its mode is {mode:o}, so others may read or change it; it holds secrets: chmod 600 {path}",
            )
        try:
            return f.read()
        except UnicodeDecodeError:
            raise Refused(path, "it is not UTF-8 text") from None


def _inside(path: Path, root: str) -> bool:
    here, top = os.path.realpath(path), os.path.realpath(root)
    return here == top or here.startswith(top.rstrip(os.sep) + os.sep)


def read(
    names: Iterable[str],
    *,
    profile_name: str | None,
    repo_root: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Forwarded:
    """What a launch forwarding `names` gets: each name the shell (`environ`,
    the process's own by default) sets non-empty, then each the profile's
    secrets file sets non-empty. No file is read for `profile_name` None.
    `Refused` when the file cannot be used, or lies inside `repo_root`."""
    env = os.environ if environ is None else environ
    wanted = tuple(dict.fromkeys(names))
    values = {k: env[k] for k in wanted if env.get(k)}
    path = path_for(profile_name)
    if path is None:
        return Forwarded(values=values)
    text = _read(path)
    if text is None:
        return Forwarded(values=values, path=path)
    if repo_root is not None and _inside(path, repo_root):
        raise Refused(
            path,
            f"it is inside the repository {repo_root}, which the sync copies to the box; "
            "move it out (the default is ~/.config/cassini/)",
        )
    lines = parse(text, path)
    filed = dict(lines)
    taken = [k for k in wanted if k not in values and filed.get(k)]
    for k in taken:
        values[k] = filed[k]
    others = [(k, v) for k, v in lines if k not in wanted]
    named = sorted({k for k, v in others if v.strip("=")})
    return Forwarded(
        values=values,
        from_file=tuple(sorted(taken)),
        path=path,
        found=True,
        ignored=tuple(named),
        ignored_lines=sum(1 for k, v in others if k not in named),
    )
