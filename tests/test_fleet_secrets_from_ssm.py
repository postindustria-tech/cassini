"""The fleet's credentials come from AWS SSM Parameter Store (cassini-2i57.5).

The owner's rule: the controller's secrets live in SSM, never in files. A
credential setting (`token_file`, `tailscale_authkey_file`, `identity_file`)
names its source: a file path, or `ssm:<parameter name>`, read with the
configuration's `secrets_profile` (absent: boto3's default credentials) in
its `secrets_region` (required once any value reads SSM; no default). A
token and an auth key are held in memory and written nowhere. ssh needs its
key in a file, so an ssm: identity is written to one stable per-user file
in RAM, `<RAM>/cassini-fleet-<uid>/`, the directory 0700 and the file 0600,
replaced only when what SSM holds differs, and never removed at exit: cron's
reconcile and a run share the ssh file that names it (the lead's D2).

Every test drives the real CLI. SSM is a real botocore client whose calls
`botocore.stub.Stubber` answers, so botocore validates each request and
answer against the SSM model and nothing reaches AWS; a parameter read that
the Stubber was not told about fails the test, so each test also proves the
command read each parameter once. The Hetzner pool is served by the real
adapter against tests/test_fleet_hetzner.py's FakeHetzner; the others by a
`CASSINI_FLEET_FAKE` world. The AWS configuration lives in the test's own
directory.

The questions, and the tests that answer them:

    fleet status, a pool whose token is ssm:?          listed with that token; no file holds it
    a parameter that cannot be read?                    exit 2 naming it
    a value cassini cannot use?                         refused naming the parameter, never the value
    the fake provider and an ssm: auth key?             it cuts the key out through the same reader
    ssm: with no secrets_region?                        exit 2 naming the key
    an ssm: identity?                                   one 0600 file in a 0700 RAM directory, the ssh file names it
    the same key again, then a new one?                 left alone, then replaced
    no /dev/shm?                                        $XDG_RUNTIME_DIR; with neither, exit 2 saying so
    a RAM directory that is a symlink?                  refused, nothing written through it
"""

from __future__ import annotations

import base64
import json
import os
import stat
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from botocore.stub import Stubber
from typer.testing import CliRunner

from cassini import main
from cassini.fleet import aws, fake
from cassini.fleet.domain import FLEET_LABEL, FleetValue, Selector
from tests.fleet_world import IDLE, World, why
from tests.test_fleet_hetzner import api  # noqa: F401 -- the FakeHetzner fixture

REGION = "us-east-1"
PROFILE = "cassini-secrets"
TOKEN_PARAMETER = "/example/cassini-fleet/hcloud-token"
AUTHKEY_PARAMETER = "/example/cassini-fleet/tailscale-authkey"
KEY_PARAMETER = "/example/cassini-fleet/ssh-private-key"
# Placeholders, shaped like the real thing so a leak leaks nothing.
SSM_TOKEN = "ssm-hcloud-token-PLACEHOLDER-not-a-real-token-0000"
SSM_AUTHKEY = "tskey-auth-SSMPLACEHOLDER-NOTAREALKEY0000"


def _string(value: bytes) -> bytes:
    return struct.pack(">I", len(value)) + value


# A public key in ssh's wire format: its type, then 32 bytes of key.
_PUBLIC_BLOB = _string(b"ssh-ed25519") + _string(bytes(range(32)))
PUBLIC_LINE = "ssh-ed25519 " + base64.b64encode(_PUBLIC_BLOB).decode()


def openssh_key(public_blob: bytes = _PUBLIC_BLOB, filler: bytes = b"\x00" * 16) -> str:
    """A private key file in OpenSSH's own format (PROTOCOL.key): the magic,
    cipher, kdf and kdf options, one public key in the clear, then the
    private section. Built here from the format, so no real key material is
    in the repository; nothing but its public half is ever read."""
    body = (
        b"openssh-key-v1\0"
        + _string(b"none")
        + _string(b"none")
        + _string(b"")
        + struct.pack(">I", 1)
        + _string(public_blob)
        + _string(filler)
    )
    text = base64.b64encode(body).decode()
    armor = "OPENSSH PRIVATE KEY-----"
    lines = [text[i : i + 70] for i in range(0, len(text), 70)]
    return "\n".join(["-----BEGIN " + armor, *lines, "-----END " + armor]) + "\n"


class Ssm:
    """What each test's parameters answer, and what the command asked."""

    def __init__(self) -> None:
        # Parameter name -> its value, or ("error", code) for an error answer.
        self.answers: list[tuple[str, Any]] = []
        self.stores: list[tuple[str | None, str, str]] = []
        self.stubbers: list[Stubber] = []

    def holds(self, name: str, value: str) -> None:
        self.answers.append((name, value))

    def refuses(self, name: str, code: str) -> None:
        self.answers.append((name, ("error", code)))

    def asked_everything(self) -> None:
        for stubber in self.stubbers:
            stubber.assert_no_pending_responses()


@pytest.fixture
def ssm(tmp_path, monkeypatch) -> Iterator[Ssm]:
    """Real SSM clients built by aws.parameter_store, answered by a Stubber
    that holds `Ssm.answers` in the order they are given. The AWS
    configuration and credentials files are the test's own."""
    aws_dir = tmp_path / "aws"
    aws_dir.mkdir()
    (aws_dir / "config").write_text(f"[profile {PROFILE}]\nregion = eu-west-1\n\n[default]\nregion = eu-west-1\n")
    (aws_dir / "credentials").write_text(
        f"[{PROFILE}]\naws_access_key_id = AKIATESTSECRETS\naws_secret_access_key = testing\n\n"
        "[default]\naws_access_key_id = AKIATESTDEFAULT\naws_secret_access_key = testing\n"
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(aws_dir / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(aws_dir / "credentials"))
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ACCESS_KEY_ID"):
        monkeypatch.delenv(name, raising=False)
    state = Ssm()
    real = aws.parameter_store

    def parameter_store(profile: str | None, region: str) -> Any:
        store = real(profile, region)
        state.stores.append((profile, region, store.client.meta.region_name))
        stubber = Stubber(store.client)
        for name, answer in state.answers:
            expected = {"Name": name, "WithDecryption": True}
            if isinstance(answer, tuple):
                stubber.add_client_error(
                    "get_parameter",
                    service_error_code=answer[1],
                    service_message=f"{answer[1]} for {name}: the AWS message",
                    http_status_code=400,
                    expected_params=expected,
                )
            else:
                stubber.add_response(
                    "get_parameter",
                    {"Parameter": {"Name": name, "Type": "SecureString", "Value": answer, "Version": 1}},
                    expected,
                )
        stubber.activate()
        state.stubbers.append(stubber)
        return store

    monkeypatch.setattr(aws, "parameter_store", parameter_store)
    yield state


@pytest.fixture
def ram(tmp_path, monkeypatch) -> Path:
    """/dev/shm, as the test's own directory: no test writes the real one."""
    shm = tmp_path / "shm"
    shm.mkdir()
    monkeypatch.setattr("cassini.fleet.credentials.SHM_DIR", shm)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    return shm


def _files_holding(text: str, *roots: Path) -> list[str]:
    needle = text.encode()
    found = []
    for root in roots:
        for dirpath, _, names in os.walk(root):
            for name in names:
                path = Path(dirpath) / name
                if path.is_file() and not path.is_symlink() and needle in path.read_bytes():
                    found.append(str(path))
    return found


def _ssh_file() -> Path:
    return Path(os.environ["CASSINI_FLEET_SSH_CONFIG"])


def _cli(*args: str):
    return CliRunner().invoke(main.app, ["fleet", *args])


# --- a token from SSM -------------------------------------------------------------

HETZNER_POOL = """
secrets_region = "{region}"
secrets_profile = "{profile}"

[[pool]]
name = "burst"
max_servers = 2
runs_per_server = 2
server_types = ["ccx63"]
locations = ["hel1"]
image = "cassini-box"
archive_root = "{archive}"
token_file = "ssm:{token}"
"""


def _hetzner_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str = HETZNER_POOL) -> Path:
    cfg = tmp_path / "fleet.toml"
    cfg.write_text(text.format(region=REGION, profile=PROFILE, archive=tmp_path / "archive", token=TOKEN_PARAMETER))
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HCLOUD_TOKEN", raising=False)
    return cfg


def test_fleet_status_lists_a_pool_whose_token_is_an_ssm_parameter_and_writes_it_nowhere(
    api,  # noqa: F811
    ssm,
    ram,
    tmp_path,
    monkeypatch,
):
    _hetzner_config(tmp_path, monkeypatch)
    ssm.holds(TOKEN_PARAMETER, SSM_TOKEN)
    api.add_server("unassigned", {FLEET_LABEL: FleetValue.EPHEMERAL.value})

    result = _cli("status", "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["pools"][0]["error"] is None, payload["pools"]
    assert payload["pools"][0]["token_file"] == f"ssm:{TOKEN_PARAMETER}", "the source is named, never its value"
    listings = api.calls("GET", "/servers")
    assert [listing["query"]["label_selector"] for listing in listings] == [
        [Selector.of(FleetValue.EPHEMERAL, "burst")],
        [Selector.of(FleetValue.EPHEMERAL)],
    ]
    assert all(listing["authorization"] == f"Bearer {SSM_TOKEN}" for listing in listings)
    [orphan] = payload["anomalies"]
    assert (orphan["name"], orphan["pool"], orphan["anomaly"], orphan["listed"]) == (
        "unassigned",
        None,
        "orphaned",
        True,
    )
    assert ssm.stores == [(PROFILE, REGION, REGION)], "read with secrets_profile in secrets_region"
    ssm.asked_everything()
    assert SSM_TOKEN not in result.output
    assert _files_holding(SSM_TOKEN, tmp_path, _ssh_file().parent) == [], "the token reached a file"
    assert list(ram.iterdir()) == [], "a token is held in memory; only an ssh identity is written to RAM"


@pytest.mark.parametrize("code", ["ParameterNotFound", "AccessDeniedException"])
def test_an_ssm_parameter_that_cannot_be_read_exits_2_naming_it(api, ssm, ram, tmp_path, monkeypatch, code):  # noqa: F811
    _hetzner_config(tmp_path, monkeypatch)
    ssm.refuses(TOKEN_PARAMETER, code)

    result = _cli("status")

    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert TOKEN_PARAMETER in result.output and code in result.output, result.output
    assert "Traceback" not in result.output
    assert api.calls("GET", "/servers") == [], "nothing is listed with a token that was never read"


def test_ssm_without_secrets_region_exits_2_naming_the_key(api, ssm, ram, tmp_path, monkeypatch):  # noqa: F811
    _hetzner_config(tmp_path, monkeypatch, HETZNER_POOL.replace('secrets_region = "{region}"\n', ""))

    result = _cli("status")

    assert result.exit_code == 2, result.output
    assert "secrets_region" in result.output and "token_file" in result.output, result.output
    assert ssm.stores == [], "no region is guessed"


# --- a credential is a file path or ssm:<name>, and nothing else -------------------


@pytest.mark.parametrize("key", ["token_file", "tailscale_authkey_file", "identity_file"])
def test_any_other_prefix_exits_2_naming_the_key_never_the_value(ssm, ram, tmp_path, monkeypatch, key):
    """The fleet's secrets live in SSM for every provider. A value with
    another prefix is refused by the key that holds it, never mistaken for
    a file, and never echoed."""
    world = World(tmp_path, monkeypatch)
    pool = "\n".join(line for line in world.pool().splitlines() if not line.startswith(f"{key} ="))
    world.make(f'secrets_region = "{REGION}"\n' + pool + f'\n{key} = "vault:fleet-store/secret-name"\n')

    result = world.cli("status")

    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert key in result.output and "ssm:" in result.output, result.output
    for part in ("vault", "fleet-store", "secret-name"):
        assert part not in result.output, result.output
    assert ssm.stores == []


def test_an_ssm_source_that_names_no_parameter_exits_2_naming_the_key(ssm, ram, tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    _fake_world_with_ssm(world, authkey="ssm:")

    result = world.cli("status")

    assert result.exit_code == 2, result.output
    assert "tailscale_authkey_file" in result.output and "ssm" in result.output, result.output
    assert ssm.stores == []


def test_a_path_is_a_path_whatever_it_holds(ssm, ram, tmp_path, monkeypatch):
    """Negative: an absolute path with a colon in it is a file, read as one,
    not a scheme."""
    odd = tmp_path / "keys:fleet"
    odd.mkdir()
    (odd / "authkey").write_text("tskey-auth-PLACEHOLDER0-NOTAREALKEY0000\n")
    world = World(tmp_path, monkeypatch)
    _fake_world_with_ssm(world, authkey=str(odd / "authkey"))

    result = world.cli("up", "--apply")

    assert result.exit_code == 0, result.output
    assert ssm.stores == []
    [created] = world.read()["created"]
    assert fake.REDACTED in created["user_data"]


def test_without_secrets_profile_ssm_is_read_with_the_default_credentials(api, ssm, ram, tmp_path, monkeypatch):  # noqa: F811
    _hetzner_config(tmp_path, monkeypatch, HETZNER_POOL.replace('secrets_profile = "{profile}"\n', ""))
    ssm.holds(TOKEN_PARAMETER, SSM_TOKEN)

    result = _cli("status")

    assert result.exit_code == 0, result.output
    assert ssm.stores == [(None, REGION, REGION)]
    ssm.asked_everything()


# --- an auth key from SSM, through the create path and the fake provider -----------


def _fake_world_with_ssm(world: World, authkey: str = f"ssm:{AUTHKEY_PARAMETER}") -> None:
    pool = world.pool().replace(
        f'tailscale_authkey_file = "{world.tmp / "authkey"}"', f'tailscale_authkey_file = "{authkey}"'
    )
    world.make(f'secrets_region = "{REGION}"\n' + pool)


def test_the_fake_provider_cuts_an_ssm_auth_key_out_through_the_same_reader(ssm, ram, tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    _fake_world_with_ssm(world)
    ssm.holds(AUTHKEY_PARAMETER, SSM_AUTHKEY)

    result = world.cli("up", "--apply")

    assert result.exit_code == 0, result.output
    ssm.asked_everything()
    [created] = world.read()["created"]
    assert fake.REDACTED in created["user_data"] and SSM_AUTHKEY not in created["user_data"]
    assert _files_holding(SSM_AUTHKEY, tmp_path, _ssh_file().parent) == []


def test_an_ssm_value_cassini_cannot_use_is_refused_naming_the_parameter_never_the_value(
    ssm, ram, tmp_path, monkeypatch
):
    world = World(tmp_path, monkeypatch)
    _fake_world_with_ssm(world)
    unusable = 'tskey-auth-SSM"QUOTED-NOTAREALKEY0000'
    ssm.holds(AUTHKEY_PARAMETER, unusable)

    result = world.cli("up", "--apply", "--json")

    assert result.exit_code == 1, result.output
    [creation] = json.loads(result.stdout)["servers"]
    assert AUTHKEY_PARAMETER in why(creation) and "one line" in why(creation), creation
    assert "QUOTED" not in result.output
    assert world.read().get("created", []) == []


# --- an ssh identity from SSM -------------------------------------------------------


def _identity_world(world: World, extra: str = "") -> None:
    pool = world.pool().replace(
        f'identity_file = "{world.tmp / "fleet-key"}"', f'identity_file = "ssm:{KEY_PARAMETER}"'
    )
    server = {
        "id": "101",
        "name": "burst-1",
        "server_type": "cpx62",
        "location": "hel1",
        "status": "running",
        "created_at": "2026-11-23T09:00:00+00:00",
        "labels": {"cassini.fleet": "ephemeral", "cassini.pool": "burst"},
    }
    world.make(f'secrets_region = "{REGION}"\n{extra}' + pool, servers=[server])
    state = world.read()
    state["machines"] = {"fleet-burst-1": IDLE}
    world.path.write_text(json.dumps(state))


def _identity_file_named_by_the_ssh_file() -> Path:
    lines = [line.split(None, 1)[1] for line in _ssh_file().read_text().splitlines() if "IdentityFile" in line]
    assert len(set(lines)) == 1, lines
    return Path(lines[0])


def test_an_ssm_identity_is_one_private_file_in_ram_that_the_ssh_file_names(ssm, ram, tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    _identity_world(world)
    key = openssh_key()
    ssm.holds(KEY_PARAMETER, key)

    result = world.cli("status")

    assert result.exit_code == 0, result.output
    ssm.asked_everything()
    directory = ram / f"cassini-fleet-{os.getuid()}"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    written = _identity_file_named_by_the_ssh_file()
    assert written.parent == directory
    assert written.read_text() == key
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    public = Path(str(written) + ".pub")
    assert public.read_text().split()[:2] == PUBLIC_LINE.split(), "the .pub a server authorizes, from the key"
    assert sorted(p.name for p in directory.iterdir()) == sorted([written.name, public.name])
    assert _files_holding("OPENSSH PRIVATE KEY", tmp_path) == [str(written)], "the key is in RAM alone"


def test_the_same_key_again_is_left_alone_and_a_new_one_replaces_it(ssm, ram, tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    _identity_world(world)
    first = openssh_key()
    ssm.holds(KEY_PARAMETER, first)
    assert world.cli("status").exit_code == 0
    written = _identity_file_named_by_the_ssh_file()
    before = written.stat()

    again = world.cli("status")

    assert again.exit_code == 0, again.output
    after = written.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns), "rewritten with the same key"

    second = openssh_key(_string(b"ssh-ed25519") + _string(bytes(range(32, 64))))
    ssm.answers[:] = [(KEY_PARAMETER, second)]
    replaced = world.cli("status")

    assert replaced.exit_code == 0, replaced.output
    assert written.read_text() == second and stat.S_IMODE(written.stat().st_mode) == 0o600
    assert (
        Path(str(written) + ".pub").read_text().split()[1]
        == base64.b64encode(_string(b"ssh-ed25519") + _string(bytes(range(32, 64)))).decode()
    )
    ssm.asked_everything()


def test_without_dev_shm_the_identity_goes_to_xdg_runtime_dir(ssm, tmp_path, monkeypatch):
    runtime_dir = tmp_path / "run-user"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setattr("cassini.fleet.credentials.SHM_DIR", tmp_path / "no-dev-shm")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    world = World(tmp_path, monkeypatch)
    _identity_world(world)
    ssm.holds(KEY_PARAMETER, openssh_key())

    result = world.cli("status")

    assert result.exit_code == 0, result.output
    assert _identity_file_named_by_the_ssh_file().parent == runtime_dir / f"cassini-fleet-{os.getuid()}"


def test_with_no_ram_directory_an_ssm_identity_exits_2_saying_so(ssm, tmp_path, monkeypatch):
    monkeypatch.setattr("cassini.fleet.credentials.SHM_DIR", tmp_path / "no-dev-shm")
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    world = World(tmp_path, monkeypatch)
    _identity_world(world)
    ssm.holds(KEY_PARAMETER, openssh_key())

    result = world.cli("status")

    assert result.exit_code == 2, result.output
    assert "RAM directory" in result.output and "identity_file" in result.output, result.output
    assert _files_holding("OPENSSH PRIVATE KEY", tmp_path) == []


def test_a_ram_directory_that_is_a_symlink_is_refused_and_nothing_is_written_through_it(
    ssm, ram, tmp_path, monkeypatch
):
    elsewhere = tmp_path / "someone-elses"
    elsewhere.mkdir()
    (ram / f"cassini-fleet-{os.getuid()}").symlink_to(elsewhere)
    world = World(tmp_path, monkeypatch)
    _identity_world(world)
    ssm.holds(KEY_PARAMETER, openssh_key())

    result = world.cli("status")

    assert result.exit_code == 2, result.output
    assert f"cassini-fleet-{os.getuid()}" in result.output, result.output
    assert list(elsewhere.iterdir()) == []


def test_a_key_file_identity_is_named_as_it_is_and_nothing_goes_to_ram(ram, tmp_path, monkeypatch):
    """Negative: a file path stays the path the ssh file names, and SSM is
    not asked (no secrets_region is needed)."""
    world = World(tmp_path, monkeypatch)
    world.make(
        servers=[
            {
                "id": "101",
                "name": "burst-1",
                "server_type": "cpx62",
                "location": "hel1",
                "status": "running",
                "created_at": "2026-11-23T09:00:00+00:00",
                "labels": {"cassini.fleet": "ephemeral", "cassini.pool": "burst"},
            }
        ]
    )

    result = world.cli("status")

    assert result.exit_code == 0, result.output
    assert _identity_file_named_by_the_ssh_file() == tmp_path / "fleet-key"
    assert list(ram.iterdir()) == []
