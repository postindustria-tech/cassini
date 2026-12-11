"""The cloud-init every fleet server boots with (cassini-9rx5.11).

A fleet server is reachable only over the tailnet. The cloud-init cassini
ships joins it to Tailscale at boot, under the server's own name, with the
auth key read from the file `[pool] tailscale_authkey_file` names. The
Hetzner firewall attached at creation lets no TCP in, so a server whose
cloud-init did not join it is unreachable to everyone, its owner included.

The key is a credential. It must reach the user_data Hetzner receives and
nothing else: not a repr, not an error message, not the fake world file.
Every key below is a placeholder.

The questions, and the tests that answer them:

    does the server join the tailnet as itself?    hostname and key substituted, once each
    will a wheel install have the template?        rendered from a real built wheel
    a key file that is missing, empty, or odd?     refused by path, content never shown
    a name MagicDNS cannot carry?                  refused before anything is created
    can the key leak through the request?          not in repr, not in the fake world
    how many runs does the server take?            the pool's runs_per_server (cassini-9rx5.6)
    who can log in?                                every key in <identity_file>.pub, nothing else
    does it fit each provider's user-data limit?   server and builder, counted as sent, with room
    the two scripts that are most of it?           packed where the user data is text, landing as written
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import main
from cassini.fleet import aws, bake, service
from cassini.fleet.domain import Pool, ServerRequest
from tests import fleet_cassini, fleet_salesagent
from tests.test_fleet_idle_guard import _aws_pool, _files
from tests.test_fleet_idle_guard import _pool as _guard_pool

# A placeholder, shaped like a Tailscale auth key, so a test that leaks it
# leaks nothing.
KEY = "tskey-auth-PLACEHOLDER0-NOTAREALKEY0000"


# The fleet's public key, as `<identity_file>.pub` holds it. A placeholder.
PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPLACEHOLDERPLACEHOLDERPLACEHOLDER0000 cassini-fleet"


def _identity(tmp_path: Path, pub: str | None = PUBKEY + "\n") -> str:
    """A private key path whose `.pub` holds `pub` (absent when None)."""
    private = tmp_path / "fleet-key"
    private.write_text("private key placeholder\n")
    if pub is not None:
        (tmp_path / "fleet-key.pub").write_text(pub)
    return str(private)


def _pool(tmp_path: Path, key: str | None = KEY, **overrides) -> Pool:
    fields: dict = {
        "name": "burst",
        "max_servers": 2,
        "runs_per_server": 2,
        "server_types": ("cpx62",),
        "locations": ("hel1",),
        "image": "ubuntu-24.04",
    }
    if "identity_file" not in overrides:
        fields["identity_file"] = _identity(tmp_path)
    # The fleet project's API token, which the server's idle guard deletes
    # it with (cassini-9rx5.23). A placeholder.
    token_file = tmp_path / "hcloud-token"
    token_file.write_text("hcloud-token-placeholder\n")
    fields["token_file"] = str(token_file)
    if key is not None:
        key_file = tmp_path / "tailscale-authkey"
        key_file.write_text(key)
        fields["tailscale_authkey_file"] = str(key_file)
    fields.update(overrides)
    return Pool(**fields)


def _assert_joins_as(text: str, name: str) -> None:
    """The rendered file names the server and carries the key, once each,
    with no placeholder left for cloud-init to take literally."""
    lines = text.splitlines()
    assert lines[0] == "#cloud-config"
    assert f"hostname: {name}" in lines
    assert text.count(KEY) == 1
    assert f'content: "{KEY}"' in text
    assert not re.search(r"__[A-Z_]+__", text), "a placeholder was left unsubstituted"
    # The key is handed to tailscale as a file, never on a command line a
    # process listing would show.
    assert "tailscale up --auth-key=file:" in text


def test_the_server_joins_the_tailnet_under_its_own_name(tmp_path):
    text = service.user_data(_pool(tmp_path), "burst-7")
    _assert_joins_as(text, "burst-7")


@pytest.mark.parametrize("runs", [1, 3])
def test_the_slot_cap_is_the_pools_runs_per_server(tmp_path, runs):
    """cassini's supervisor admits as many full runs as the cap file says.
    A cap of 2 on a server the pool sized for 3 leaves a slot placement
    counts on and the server refuses (cassini-9rx5.11's note)."""
    lines = service.user_data(_pool(tmp_path, runs_per_server=runs), "burst-1").splitlines()
    caps = [line for line in lines if line.endswith("/srv/sa-runs/.slots/.cap")]
    assert caps == [f"  - echo {runs} > /srv/sa-runs/.slots/.cap"]


def _authorized(text: str) -> str:
    """The runcmd line that writes sacirunner's authorized_keys."""
    [line] = [line for line in text.splitlines() if "authorized_keys" in line and "printf" in line]
    return line


def test_the_server_authorizes_every_key_in_the_pools_public_key_file(tmp_path):
    """The key cassini logs in with is the pool's identity_file; the server
    authorizes its .pub, every key in it, and no key baked into the
    template."""
    second = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQPLACEHOLDER= owner's laptop"
    pool = _pool(tmp_path, identity_file=_identity(tmp_path, f"{PUBKEY}\n\n# a comment\n{second}\n"))
    line = _authorized(service.user_data(pool, "burst-1"))
    assert PUBKEY in line and "AAAAB3NzaC1yc2EAAAADAQABAAABAQPLACEHOLDER=" in line
    assert "a comment" not in line
    assert "AAAAC3NzaC1lZDI1NTE5AAAAIN4hu0NYGB4usWNMzYEOKwU9Adw4" not in service.user_data(pool, "burst-1")
    # One YAML string, so the quote in the comment cannot end it early.
    assert line.startswith('  - "') and line.endswith('"')


def test_a_substituted_value_is_never_read_as_a_placeholder(tmp_path):
    """A key comment that happens to spell a placeholder stays text: the
    auth key still lands once, in its 0600 file."""
    pool = _pool(tmp_path, identity_file=_identity(tmp_path, PUBKEY + " __TAILSCALE_AUTHKEY__\n"))
    text = service.user_data(pool, "burst-1")
    assert text.count(KEY) == 1
    assert "__TAILSCALE_AUTHKEY__" in _authorized(text)


@pytest.mark.parametrize(
    "pub, why",
    [
        (None, "does not exist"),
        ("", "no public key"),
        ("# only a comment\n", "no public key"),
        ("not a key at all\n", "not an ssh public key"),
        (PUBKEY + "\x07\n", "not an ssh public key"),
    ],
    ids=["missing", "empty", "comment-only", "garbage", "control-character"],
)
def test_a_public_key_file_cassini_cannot_use_is_refused_by_path(tmp_path, pub, why):
    """A server that authorizes no key is one nobody can log in to, and its
    firewall lets nothing else in."""
    pool = _pool(tmp_path, identity_file=_identity(tmp_path, pub))
    with pytest.raises(service.FleetConfigError) as caught:
        service.user_data(pool, "burst-1")
    assert str(tmp_path / "fleet-key.pub") in str(caught.value) and why in str(caught.value)


def test_a_key_file_path_with_a_tilde_is_the_owners_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "fleet-authkey").write_text(KEY + "\n")
    pool = _pool(tmp_path, key=None, tailscale_authkey_file="~/.config/fleet-authkey")
    _assert_joins_as(service.user_data(pool, "burst-1"), "burst-1")


# Each provider's user-data limit, counted as that provider receives it.
# Hetzner takes the cloud-init as text. The Cloud API reference,
# https://docs.hetzner.cloud/reference/cloud (Servers, Create a Server; its
# spec https://docs.hetzner.cloud/cloud.spec.json, POST /servers, request
# body `user_data`, read 2026-11-23): "Cloud-Init user data to use during
# Server creation. This field is limited to 32KiB." hcloud 2.27.0 says the
# same (servers/client.py:649-650). EC2 takes what aws.py sends, the
# gzip-compressed text (`_compressed`), and counts that against
# `_USER_DATA_LIMIT`, from the EC2 model: "User data is limited to 16 KB, in
# raw form, before it is base64-encoded."
_HETZNER_USER_DATA_LIMIT = 32 * 1024
# The room every render keeps under its limit: a real pool's .pub may hold
# several keys where the test's holds one short one, a pool may pre-pull
# more images, and the bake's steps grow (cassini-9rx5.41).
_ROOM = 4 * 1024


@pytest.mark.parametrize("render", ["server", "builder"])
@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_every_cloud_init_cassini_sends_fits_its_providers_user_data_limit_with_room(tmp_path, provider, render):
    """A template or a bake step that grew past its provider's limit would
    fail every create on that provider: Hetzner's API refuses the request,
    and aws.py refuses it before EC2 is asked. Each is counted the way its
    provider counts it, a server's and a builder's (the fleet's cloud-init
    plus the bake's steps, bake.builder_user_data) alike."""
    pool = (
        _guard_pool(tmp_path, min_idle_servers=1) if provider == "hetzner" else _aws_pool(tmp_path, min_idle_servers=1)
    )
    text = (
        service.user_data(pool, "burst-1")
        if render == "server"
        else bake.builder_user_data(
            pool, "burst-1", fleet_salesagent.source("a" * 40, "b" * 40), fleet_cassini.source()
        )
    )

    if provider == "hetzner":
        size, limit = len(text.encode()), _HETZNER_USER_DATA_LIMIT
    else:
        size, limit = len(aws._compressed(text)), aws._USER_DATA_LIMIT
    assert size <= limit - _ROOM, f"{size} bytes as {provider} counts them, {limit} the limit"


# The idle guard's and the reclaim watcher's scripts: most of what a server
# receives (cassini-2i57.60).
_SCRIPTS = ("/usr/local/lib/cassini-fleet/idle-guard.py", "/usr/local/lib/cassini-fleet/reclaim-watch.py")


def test_each_script_is_sent_packed_where_the_user_data_is_text_and_lands_as_written(tmp_path):
    """Hetzner counts the user data as text, so each script goes gzip-
    compressed and base64-encoded, marked `encoding: gz+b64`, which
    cloud-init's write_files decodes before it writes the file
    (cloudinit._packed cites the source). EC2 compresses the whole user
    data, where base64 would only grow it, so there each goes as text.
    Either way the server writes the same script, and two renders are
    one: the packing carries no timestamp."""
    hetzner = service.user_data(_guard_pool(tmp_path), "burst-1")
    sent, plain = _files(hetzner), _files(service.user_data(_aws_pool(tmp_path), "burst-1"))

    for path in _SCRIPTS:
        assert f'  - path: {path}\n    permissions: "0755"\n    encoding: gz+b64\n    content: "' in hetzner
        assert "encoding" not in plain[path], path
        assert sent[path]["content"] == plain[path]["content"], path
        assert sent[path]["content"].startswith("#!/usr/bin/env python3\n")
    assert service.user_data(_guard_pool(tmp_path), "burst-1") == hetzner


def test_a_wheel_install_renders_the_template(tmp_path):
    """The template is package data, not a repo file: a `uv tool install`
    wheel has no docs/ directory, and a create from it must still carry the
    cloud-init that puts the server on the tailnet."""
    from tests.test_wheel_packaging import _build_wheel

    wheel = _build_wheel(tmp_path)
    site = tmp_path / "site"
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(site)
    pool = _pool(tmp_path)
    script = (
        "import sys, cassini\n"
        "from cassini.fleet import service\n"
        "from cassini.fleet.domain import Pool\n"
        f"assert cassini.__file__.startswith({str(site)!r}), cassini.__file__\n"
        f"pool = Pool(name='burst', max_servers=1, runs_per_server=1, server_types=('cpx62',), "
        f"locations=('hel1',), image='x', tailscale_authkey_file={pool.tailscale_authkey_file!r}, "
        f"token_file={pool.token_file!r}, "
        f"identity_file={pool.identity_file!r})\n"
        "sys.stdout.write(service.user_data(pool, 'burst-3'))\n"
    )
    # Run outside the checkout: `python -c` puts the current directory first
    # on sys.path, which would import the repo's cassini instead.
    env = {**os.environ, "PYTHONPATH": str(site)}
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60
    )
    assert result.returncode == 0, result.stderr
    _assert_joins_as(result.stdout, "burst-3")


@pytest.mark.parametrize(
    "content, why",
    [
        (None, "does not exist"),
        ("", "empty"),
        ("   \n", "empty"),
        (KEY + "\n" + KEY + "\n", "one line"),
        (KEY[:10] + '"' + KEY[10:], "one line"),
        (KEY[:10] + " " + KEY[10:], "one line"),
    ],
    ids=["missing", "empty", "blank", "two-lines", "quote", "space"],
)
def test_a_key_file_cassini_cannot_use_is_refused_by_path_never_by_content(tmp_path, content, why):
    """Every refusal names the file, so the owner knows what to fix, and none
    shows what is in it: a key pasted with a stray quote is still a key."""
    key_file = tmp_path / "authkey"
    if content is not None:
        key_file.write_text(content)
    pool = _pool(tmp_path, key=None, tailscale_authkey_file=str(key_file))
    with pytest.raises(service.FleetConfigError) as caught:
        service.user_data(pool, "burst-1")
    message = str(caught.value)
    assert str(key_file) in message and why in message
    assert KEY[:10] not in message and KEY[11:] not in message


def test_a_pool_with_no_key_file_says_which_setting_is_missing(tmp_path):
    with pytest.raises(service.FleetConfigError, match="tailscale_authkey_file"):
        service.user_data(_pool(tmp_path, key=None), "burst-1")


@pytest.mark.parametrize("name", ["Burst-1", "burst.1", "burst_1", "-burst", "b" * 64, ""])
def test_a_name_magicdns_cannot_carry_is_refused(tmp_path, name):
    """Tailscale names the node after the hostname, lowercased, one DNS
    label. A server named otherwise would join under a name the generated ssh
    alias does not point at, and nobody could reach it."""
    with pytest.raises(ValueError, match="DNS label"):
        service.user_data(_pool(tmp_path), name)


def test_the_key_stays_out_of_the_requests_repr(tmp_path):
    """A traceback or a log line that prints the request must not print the
    key it carries."""
    request = ServerRequest(
        name="burst-1",
        server_types=("cpx62",),
        locations=("hel1",),
        image="ubuntu-24.04",
        labels={},
        user_data=service.user_data(_pool(tmp_path), "burst-1"),
    )
    assert KEY not in repr(request) and KEY not in str(request)
    assert request.ipv6 is False


POOL_WITH_KEY = """
[pool]
name = "burst"
max_servers = 2
runs_per_server = 2
server_types = ["cpx62"]
locations = ["hel1"]
image = "ubuntu-24.04"
tailscale_authkey_file = "{key_file}"
archive_root = "/srv/fleet-archive"
"""


def test_fleet_status_never_shows_the_key(tmp_path, monkeypatch):
    """The status JSON is what agents read and paste. The pool's key file is
    configuration; its content is not."""
    key_file = tmp_path / "authkey"
    key_file.write_text(KEY)
    cfg = tmp_path / "fleet.toml"
    cfg.write_text(POOL_WITH_KEY.format(key_file=key_file))
    world = tmp_path / "world.json"
    world.write_text(json.dumps({"machines": {}}))
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.setenv("CASSINI_FLEET_FAKE", str(world))
    for args in (["fleet", "status", "--json"], ["fleet", "status"]):
        result = CliRunner().invoke(main.app, args)
        assert result.exit_code == 0, result.output
        assert KEY not in result.output
