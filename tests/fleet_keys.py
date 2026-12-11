"""Placeholder key files for fleet tests that create a server.

A create renders the pool's cloud-init (cassini-9rx5.21), and the render
refuses a pool that names no Tailscale auth key file, no ssh identity whose
`.pub` it can authorize, or, for a Hetzner pool, no token file for the
server's idle guard (cassini-9rx5.23). A test that creates a server names
all three, as placeholders in its own directory: never a path in the
owner's home, whose files would be read and rendered into the fake world.
tests/conftest.py's `_no_reads_of_the_owners_home` refuses one.

The refusals themselves are proven where nothing is supplied:
tests/test_fleet_cloud_init.py and tests/test_fleet_server_creation.py
(no auth key), tests/test_fleet_idle_guard.py and
tests/test_fleet_server_creation.py (no Hetzner token).
"""

from __future__ import annotations

import re
from pathlib import Path

# Placeholders, shaped like the real thing so a leak leaks nothing.
AUTHKEY = "tskey-auth-PLACEHOLDER0-NOTAREALKEY0000"
PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPLACEHOLDERPLACEHOLDERPLACEHOLDER0000 cassini-fleet"
HCLOUD_TOKEN = "hcloud-token-placeholder"

_POOL_HEADER = re.compile(r"\[\[?pool\]\]?")
_TABLE_HEADER = re.compile(r"\[")
_AWS = re.compile(r'provider\s*=\s*"aws"')


def write_placeholders(directory: Path) -> Path:
    """The three placeholder files in `directory`, which is returned."""
    (directory / "authkey").write_text(AUTHKEY + "\n")
    (directory / "fleet-key").write_text("private key placeholder\n")
    (directory / "fleet-key.pub").write_text(PUBKEY + "\n")
    (directory / "hcloud-token").write_text(HCLOUD_TOKEN + "\n")
    return directory


def _sets(block: list[str], key: str) -> bool:
    return any(re.match(rf"{key}\s*=", line.strip()) for line in block)


def _keys_for(block: list[str], directory: Path) -> list[str]:
    """The key lines `block` (one pool table, header first) lacks. An AWS
    pool gets no token_file: its servers carry no credential, and the
    configuration refuses one."""
    wanted = [
        ("identity_file", directory / "fleet-key"),
        ("tailscale_authkey_file", directory / "authkey"),
    ]
    if not any(_AWS.match(line.strip()) for line in block):
        wanted.append(("token_file", directory / "hcloud-token"))
    return [f'{key} = "{path}"' for key, path in wanted if not _sets(block, key)]


def with_cloud_init_keys(config: str, directory: Path) -> str:
    """`config` with every pool table naming the placeholder files in
    `directory` (see write_placeholders) that it does not name itself. A
    key a test sets on purpose, a bad one included, is left as written."""
    out: list[str] = []
    block: list[str] | None = None

    def close() -> None:
        if block is not None:
            out.append(block[0])
            out.extend(_keys_for(block, directory))
            out.extend(block[1:])

    for line in config.split("\n"):
        if _POOL_HEADER.fullmatch(line.strip()):
            close()
            block = [line]
        elif _TABLE_HEADER.match(line.strip()):
            close()
            block = None
            out.append(line)
        elif block is not None:
            block.append(line)
        else:
            out.append(line)
    close()
    return "\n".join(out)
