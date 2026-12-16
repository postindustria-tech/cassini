"""Each fleet secret is read at first use; an ssm: key falls back to $XDG_RUNTIME_DIR, and to RAM in an SSM outage.

The controller keeps the fleet's secrets in AWS SSM (cassini-2i57.5). Until
this change every command read every ssm: parameter of every pool when it
started, so `fleet status`, `kill` and the cron `reconcile` exited 2 when the
Tailscale auth key alone could not be read, although only a create uses it:
an operator could not kill a runaway server, and reconcile could not reap
idle ones. Now each secret is read at its first use: the Hetzner token when
a Hetzner pool is listed, the ssh identity before a server is read and
before a create authorizes its public half, the auth key when a create
renders its cloud-init. A parameter that cannot be read still stops the
command that uses it with exit 2, naming it and never a value.

An ssm: identity is written to `/dev/shm/cassini-fleet-<uid>/`. When /dev/shm
is there but that directory is not one this user can use (a link, a file,
another user's directory, or /dev/shm itself not writable), the key goes to
`$XDG_RUNTIME_DIR/cassini-fleet-<uid>/` instead of the command exiting 2.

That key file stays after the command (cassini-2i57.31), and the next
command that reads SSM replaces it when the parameter changed: that is how
a rotated key is noticed. Until cassini-2i57.34 an SSM outage still stopped
`fleet status`, `kill` and the cron `reconcile` at the key, although ssh
could have read every server with the one an earlier command left in RAM.
Now, when the parameter cannot be read, a command uses the key held there
and says so in one line on stderr; with none held, or one ssh would not use
(a link, readable by others, empty), it exits 2 naming the parameter, as
before. A parameter SSM answered with nothing is no outage: exit 2 even
with a key held.

Every test drives the real CLI. SSM is a real botocore client answered by
`botocore.stub.Stubber` (tests/test_fleet_secrets_from_ssm.py's `ssm`
fixture): botocore validates each request and answer against the SSM model,
a parameter read the Stubber was not told about fails the test, and
`ssm.stores == []` says the command never built an SSM client at all. The
fleet is tests/fleet_world.py's World; `cassini run` is
tests/test_fleet_burst.py's harness on it. /dev/shm is the test's own
directory (the `ram` fixture).

The questions, and the tests that answer them:

    the auth key unreadable: fleet status, kill, reconcile?   they succeed and never ask SSM
    and fleet up?                                              a dry run plans the create; --apply exits 2 naming it
    and a bake?                                                another pool's bake succeeds; its own pool's exits 2
    and cassini run with room?                                 placed, SSM never asked
    and cassini run that must grow?                            exit 2 naming it; nothing created, nothing launched
    every secret in SSM, as on the controller?                 status, kill and reconcile read the key alone
    a Hetzner pool's token in SSM?                             read for its listing, and nothing else is
    an ssm: identity and no server to read?                    never read
    and a server to read, with the key unreadable?             exit 2 naming it
    and a create in an empty pool?                             written, and its public half authorized
    /dev/shm's directory unusable?                             the key goes to $XDG_RUNTIME_DIR
    and $XDG_RUNTIME_DIR's unusable too?                       exit 2 naming both
    a key file in the RAM directory that is a link?            replaced by the key, the link's target untouched
    two commands writing one key at once?                      one whole 0600 key, its .pub, nothing else
    SSM unreadable, a key in RAM: status, kill, reconcile?     they go on with it, saying so once on stderr
    the key rotated, then SSM unreadable?                      the newer key, which the read before replaced
    and a create?                                              the new server authorizes the held key's public half
    a held key ssh would not use (a link, 0644, empty)?        exit 2 naming the parameter, nothing acted on
    SSM answers the parameter empty, a key held?               exit 2 naming it: SSM was read
"""

from __future__ import annotations

import base64
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cassini.fleet import fake
from cassini.fleet.domain import FleetValue, Selector
from tests.fleet_world import IDLE, World, busy, paid_hour_ending, server
from tests.test_fleet_bake import BOOTS_AND_POWERS_OFF
from tests.test_fleet_burst import burst  # noqa: F401 -- the cassini run harness
from tests.test_fleet_hetzner import api  # noqa: F401 -- the FakeHetzner fixture
from tests.test_fleet_secrets_from_ssm import (
    AUTHKEY_PARAMETER,
    HETZNER_POOL,
    KEY_PARAMETER,
    PUBLIC_LINE,
    REGION,
    SSM_TOKEN,
    TOKEN_PARAMETER,
    _cli,
    _hetzner_config,
    _identity_file_named_by_the_ssh_file,
    _string,
    openssh_key,
    ram,  # noqa: F401 -- /dev/shm, as the test's own directory
    ssm,  # noqa: F401 -- SSM through botocore's Stubber
)

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
# What the RAM file of KEY_PARAMETER is called: the parameter, its / as +.
KEY_FILE = KEY_PARAMETER.replace("/", "+") + ".key"
EXAMPLE = """
[[machine]]
name = "worker-a-vm"
max_runs = 2
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _reading_ssm(world: World, pool: str = "burst", **parameters: str) -> str:
    """The configuration of this world's pool `pool` with each credential
    setting in `parameters` (token_file, tailscale_authkey_file,
    identity_file) read from that SSM parameter; the rest are the world's
    placeholder files."""
    return f'secrets_region = "{REGION}"\n' + world.pool(
        pool, **{key: f"ssm:{name}" for key, name in parameters.items()}
    )


def _ram_directory(base: Path) -> Path:
    return base / f"cassini-fleet-{os.getuid()}"


def _idle_server(now: datetime) -> dict:
    """burst-1, idle well past the pool's 120-minute idle timeout."""
    return server("101", "burst-1", created=paid_hour_ending(now), busy_at=now - 3 * HOUR)


def _assert_names_it(result, parameter: str, code: str) -> None:
    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert parameter in result.output and code in result.output, result.output
    assert "Traceback" not in result.output


# --- the auth key, read by a create alone (the acceptance) --------------------------


def test_with_the_auth_key_unreadable_fleet_status_reads_the_fleet_and_never_asks_ssm(ssm, ram, world):  # noqa: F811
    now = _now()
    world.make(
        _reading_ssm(world, tailscale_authkey_file=AUTHKEY_PARAMETER),
        {"fleet-burst-1": IDLE},
        [server("101", "burst-1", created=now - HOUR, busy_at=now - 5 * MINUTE)],
    )
    ssm.refuses(AUTHKEY_PARAMETER, "AccessDeniedException")

    result = world.cli("status", "--json")

    assert result.exit_code == 0, result.output
    machines = {m["name"]: m["state"] for m in json.loads(result.stdout)["machines"]}
    assert machines == {"burst-1": "idle"}, machines
    assert ssm.stores == [], "status creates nothing, so it never reads the auth key"


def test_with_the_auth_key_unreadable_fleet_kill_deletes_the_server(ssm, ram, world):  # noqa: F811
    now = _now()
    world.make(
        _reading_ssm(world, tailscale_authkey_file=AUTHKEY_PARAMETER),
        {"fleet-burst-1": IDLE},
        # busy-at past the 15-minute window a placed run may take to go live,
        # so the kill's own refusal (cassini-2i57.9) is not what is tested.
        [server("101", "burst-1", created=now - HOUR, busy_at=now - 20 * MINUTE)],
    )
    ssm.refuses(AUTHKEY_PARAMETER, "AccessDeniedException")

    result = world.cli("kill", "burst-1")

    assert result.exit_code == 0, result.output
    assert world.deleted() == ["101"]
    assert ssm.stores == [], "a kill creates nothing, so it never reads the auth key"


def test_with_the_auth_key_unreadable_reconcile_deletes_the_idle_server(ssm, ram, world):  # noqa: F811
    world.make(
        _reading_ssm(world, tailscale_authkey_file=AUTHKEY_PARAMETER), {"fleet-burst-1": IDLE}, [_idle_server(_now())]
    )
    ssm.refuses(AUTHKEY_PARAMETER, "ThrottlingException")

    result = world.cli("reconcile", "--apply")

    assert result.exit_code == 0, result.output
    assert world.deleted() == ["101"]
    assert ssm.stores == [], "reconcile creates nothing, so it never reads the auth key"


def test_with_the_auth_key_unreadable_fleet_up_exits_2_naming_it_and_creates_nothing(ssm, ram, world):  # noqa: F811
    """A dry run creates nothing, so it reads no auth key (as it finds no
    missing auth key file either); --apply reads it for the create."""
    world.make(_reading_ssm(world, tailscale_authkey_file=AUTHKEY_PARAMETER))
    ssm.refuses(AUTHKEY_PARAMETER, "ParameterNotFound")

    dry = world.cli("up")

    assert dry.exit_code == 0, dry.output
    assert "burst-" in dry.output, dry.output
    assert ssm.stores == []

    applied = world.cli("up", "--apply")

    _assert_names_it(applied, AUTHKEY_PARAMETER, "ParameterNotFound")
    assert world.created() == []
    ssm.asked_everything()


def test_with_one_pools_auth_key_unreadable_another_pool_bakes_and_its_own_exits_2(ssm, ram, world):  # noqa: F811
    world.make(
        f'secrets_region = "{REGION}"\n'
        + world.pool("burst", table="[[pool]]")
        + world.pool("other", table="[[pool]]", tailscale_authkey_file=f"ssm:{AUTHKEY_PARAMETER}"),
        boot_statuses=BOOTS_AND_POWERS_OFF,
    )
    ssm.refuses(AUTHKEY_PARAMETER, "AccessDeniedException")
    world.salesagent()

    baked = world.cli("bake", "--pool", "burst", "--apply")

    assert baked.exit_code == 0, baked.output
    [builder] = world.created()
    assert builder["pool"] == "burst"
    assert ssm.stores == [], "burst's builder carries no secret of pool other"

    refused = world.cli("bake", "--pool", "other", "--apply")

    _assert_names_it(refused, AUTHKEY_PARAMETER, "AccessDeniedException")
    assert [c["pool"] for c in world.created()] == ["burst"], "no builder for pool other"


def test_with_the_auth_key_unreadable_cassini_run_is_placed_where_there_is_room(ssm, ram, burst):  # noqa: F811
    burst.write(
        f'secrets_region = "{REGION}"\n'
        + EXAMPLE
        + burst.fleet.pool(table="[[pool]]", tailscale_authkey_file=f"ssm:{AUTHKEY_PARAMETER}"),
        {"worker-a-vm": IDLE},
    )
    ssm.refuses(AUTHKEY_PARAMETER, "AccessDeniedException")

    result = burst.run()

    assert result.exit_code == 0, result.output
    assert burst.seen["launch"] == "worker-a-vm", burst.seen
    assert ssm.stores == [], "nothing was created, so the auth key was never read"


def test_with_the_auth_key_unreadable_cassini_run_that_must_grow_exits_2_naming_it(ssm, ram, burst):  # noqa: F811
    burst.write(
        f'secrets_region = "{REGION}"\n'
        + EXAMPLE
        + burst.fleet.pool(table="[[pool]]", tailscale_authkey_file=f"ssm:{AUTHKEY_PARAMETER}"),
        {"worker-a-vm": busy(2)},
    )
    ssm.refuses(AUTHKEY_PARAMETER, "AccessDeniedException")
    clock = burst.boots()

    result = burst.run()

    _assert_names_it(result, AUTHKEY_PARAMETER, "AccessDeniedException")
    assert "invalid fleet configuration" in result.output, result.output
    assert burst.created() == []
    assert "launch" not in burst.seen and "sync" not in burst.seen, burst.seen
    assert clock.sleeps == [], "the run stops at the create; it does not wait for a slot"


# --- every secret in SSM, as the controller keeps them ------------------------------


@pytest.mark.parametrize(
    "command", [("status",), ("kill", "burst-1"), ("reconcile", "--apply")], ids=["status", "kill", "reconcile"]
)
def test_with_every_secret_in_ssm_status_kill_and_reconcile_read_the_ssh_key_alone(ssm, ram, world, command):  # noqa: F811
    """The controller's own shape. The fake world's provider lists without
    a token, so the one secret these commands use is the key the probe
    reads the server with. Only it is answered: reading the auth key or the
    token would be a call the Stubber was not told about, and fail."""
    world.make(
        _reading_ssm(
            world,
            token_file=TOKEN_PARAMETER,
            tailscale_authkey_file=AUTHKEY_PARAMETER,
            identity_file=KEY_PARAMETER,
        ),
        {"fleet-burst-1": IDLE},
        [_idle_server(_now())],
    )
    key = openssh_key()
    ssm.holds(KEY_PARAMETER, key)

    result = world.cli(*command)

    assert result.exit_code == 0, result.output
    ssm.asked_everything()
    assert (_ram_directory(ram) / KEY_FILE).read_text() == key


def test_a_hetzner_listing_reads_the_pools_token_and_nothing_else(api, ssm, ram, tmp_path, monkeypatch):  # noqa: F811
    """The real Hetzner adapter: listing the pool takes its token, so the
    token is read; the auth key, in SSM too, is not."""
    _hetzner_config(tmp_path, monkeypatch, HETZNER_POOL + f'tailscale_authkey_file = "ssm:{AUTHKEY_PARAMETER}"\n')
    ssm.holds(TOKEN_PARAMETER, SSM_TOKEN)

    result = _cli("status", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["pools"][0]["error"] is None
    listings = api.calls("GET", "/servers")
    assert [listing["query"]["label_selector"] for listing in listings] == [
        [Selector.of(FleetValue.EPHEMERAL, "burst")],
        [Selector.of(FleetValue.EPHEMERAL)],
    ]
    assert all(listing["authorization"] == f"Bearer {SSM_TOKEN}" for listing in listings)
    ssm.asked_everything()


# --- an ssh identity, read for a probe or a create -----------------------------------


def test_an_ssm_identity_is_read_only_when_a_server_is_read_and_stops_the_command_when_unreadable(
    ssm,  # noqa: F811
    ram,  # noqa: F811
    world,
):
    """No server, no probe, no key. With a server to read, a key that
    cannot be read stops the command (exit 2) rather than reading the
    server incomplete: reconcile deletes a server unreadable past its
    unreachable timeout."""
    config = _reading_ssm(world, identity_file=KEY_PARAMETER)
    world.make(config)

    quiet = world.cli("status")

    assert quiet.exit_code == 0, quiet.output
    assert ssm.stores == [], "no server to read, so no key to read it with"
    assert not (_ram_directory(ram) / KEY_FILE).exists()

    world.make(config, {"fleet-burst-1": IDLE}, [_idle_server(_now())])
    ssm.refuses(KEY_PARAMETER, "AccessDeniedException")

    probed = world.cli("reconcile", "--apply")

    _assert_names_it(probed, KEY_PARAMETER, "AccessDeniedException")
    assert world.deleted() == [], "nothing is acted on without the key to read it"


def test_a_create_in_an_empty_pool_writes_an_ssm_identity_and_authorizes_its_public_half(ssm, ram, world):  # noqa: F811
    world.make(_reading_ssm(world, identity_file=KEY_PARAMETER))
    key = openssh_key()
    ssm.holds(KEY_PARAMETER, key)

    result = world.cli("up", "--apply")

    assert result.exit_code == 0, result.output
    ssm.asked_everything()
    written = _ram_directory(ram) / KEY_FILE
    assert written.read_text() == key and stat.S_IMODE(written.stat().st_mode) == 0o600
    [created] = world.created()
    assert PUBLIC_LINE.split()[1] in created["user_data"], "the new server authorizes the key's public half"
    assert fake.REDACTED in created["user_data"]


# --- where the key goes: /dev/shm, or $XDG_RUNTIME_DIR --------------------------------


def _reported_as_another_users(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """`directory` is reported owned by another user, by every stat of it.
    An unprivileged test cannot chown a directory away; every other path is
    stat-ed as it is."""
    real_stat, real_lstat = os.stat, os.lstat

    def foreign(found: os.stat_result) -> os.stat_result:
        fields = list(found[:10])
        fields[stat.ST_UID] = found.st_uid + 1
        return os.stat_result(fields)

    def stat_(path, *args, **kwargs):
        found = real_stat(path, *args, **kwargs)
        return foreign(found) if os.fspath(path) == str(directory) else found

    def lstat_(path, *args, **kwargs):
        found = real_lstat(path, *args, **kwargs)
        return foreign(found) if os.fspath(path) == str(directory) else found

    monkeypatch.setattr(os, "stat", stat_)
    monkeypatch.setattr(os, "lstat", lstat_)


def _identity_world(world: World) -> str:
    """A server to read with an ssm: identity, and the key SSM holds."""
    world.make(_reading_ssm(world, identity_file=KEY_PARAMETER), {"fleet-burst-1": IDLE}, [_idle_server(_now())])
    return openssh_key()


@pytest.mark.parametrize("unusable", ["a link", "a file", "another user's", "dev-shm not writable"])
def test_when_dev_shm_cannot_hold_the_key_it_goes_to_xdg_runtime_dir(
    ssm,  # noqa: F811
    ram,  # noqa: F811
    world,
    tmp_path,
    monkeypatch,
    unusable,
):
    runtime_dir = tmp_path / "run-user"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    in_shm = _ram_directory(ram)
    if unusable == "a link":
        in_shm.symlink_to(elsewhere)
    elif unusable == "a file":
        in_shm.write_text("not a directory\n")
    elif unusable == "another user's":
        in_shm.mkdir(mode=0o700)
        _reported_as_another_users(monkeypatch, in_shm)
    else:
        ram.chmod(0o500)
    key = _identity_world(world)
    ssm.holds(KEY_PARAMETER, key)
    try:
        result = world.cli("status")
    finally:
        ram.chmod(0o700)

    assert result.exit_code == 0, result.output
    written = _identity_file_named_by_the_ssh_file()
    assert written == _ram_directory(runtime_dir) / KEY_FILE
    assert written.read_text() == key and stat.S_IMODE(written.stat().st_mode) == 0o600
    assert Path(str(written) + ".pub").read_text().split() == PUBLIC_LINE.split()
    assert list(elsewhere.iterdir()) == [], "nothing is written through a link"
    if unusable == "a file":
        assert in_shm.read_text() == "not a directory\n"
    if unusable == "another user's":
        assert list(in_shm.iterdir()) == [], "nothing is written into another user's directory"


def test_when_neither_ram_directory_can_hold_the_key_the_command_exits_2_naming_both(
    ssm,  # noqa: F811
    ram,  # noqa: F811
    world,
    tmp_path,
    monkeypatch,
):
    runtime_dir = tmp_path / "run-user"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _ram_directory(ram).symlink_to(elsewhere)
    _ram_directory(runtime_dir).symlink_to(elsewhere)
    ssm.holds(KEY_PARAMETER, _identity_world(world))

    result = world.cli("status")

    assert result.exit_code == 2, result.output
    assert "Traceback" not in result.output
    assert str(_ram_directory(ram)) in result.output and str(_ram_directory(runtime_dir)) in result.output
    assert "identity_file" in result.output, result.output
    assert list(elsewhere.iterdir()) == []


def test_a_relative_xdg_runtime_dir_is_ignored_never_resolved_against_the_working_directory(
    ssm,  # noqa: F811
    ram,  # noqa: F811
    world,
    tmp_path,
    monkeypatch,
):
    """The XDG Base Directory spec says a relative $XDG_RUNTIME_DIR is to be
    ignored. Taken as given, it resolves against the working directory, so
    the key would land in a project's tree and the ssh file would name a
    relative IdentityFile."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel-run").mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "rel-run")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _ram_directory(ram).symlink_to(elsewhere)
    ssm.holds(KEY_PARAMETER, _identity_world(world))

    result = world.cli("status")

    assert result.exit_code == 2, result.output
    assert "relative" in result.output and "rel-run" in result.output, result.output
    assert list((tmp_path / "rel-run").iterdir()) == [], "the key was written under the working directory"


# --- the key file itself ---------------------------------------------------------------


def test_a_key_file_in_the_ram_directory_that_is_a_link_is_replaced_and_its_target_left_alone(
    ssm,  # noqa: F811
    ram,  # noqa: F811
    world,
    tmp_path,
):
    directory = _ram_directory(ram)
    directory.mkdir(mode=0o700)
    decoy = tmp_path / "someone-elses-file"
    decoy.write_text("not yours\n")
    (directory / KEY_FILE).symlink_to(decoy)
    (directory / (KEY_FILE + ".pub")).symlink_to(decoy)
    key = _identity_world(world)
    ssm.holds(KEY_PARAMETER, key)

    result = world.cli("status")

    assert result.exit_code == 0, result.output
    written = directory / KEY_FILE
    public = directory / (KEY_FILE + ".pub")
    assert not written.is_symlink() and not public.is_symlink()
    assert written.read_text() == key and stat.S_IMODE(written.stat().st_mode) == 0o600
    assert public.read_text().split() == PUBLIC_LINE.split()
    assert decoy.read_text() == "not yours\n"


def test_two_commands_writing_one_key_at_once_leave_one_whole_private_key(ssm, ram, world, monkeypatch):  # noqa: F811
    """cron's reconcile and a run share the key file. The worst order: one
    command has written its new key aside and is about to put it in place
    when a second command writes the same key first. Both succeed, and the
    file is the whole key, private, beside its .pub, with nothing left
    over."""
    key = _identity_world(world)
    ssm.holds(KEY_PARAMETER, key)
    directory = _ram_directory(ram)
    real_replace = os.replace
    started: list[bool] = []
    second = []

    def replace(src, dst, *args, **kwargs):
        if not started and Path(dst) == directory / KEY_FILE:
            started.append(True)
            second.append(world.cli("status"))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)

    first = world.cli("status")

    assert started, "the first command never put a key in place"
    assert first.exit_code == 0, first.output
    assert second[0].exit_code == 0, second[0].output
    written = directory / KEY_FILE
    assert written.read_text() == key and stat.S_IMODE(written.stat().st_mode) == 0o600
    assert sorted(p.name for p in directory.iterdir()) == sorted([KEY_FILE, KEY_FILE + ".pub"])
    ssm.asked_everything()


# --- a key held in RAM, when SSM cannot be read (cassini-2i57.34) --------------------


def _held_by_an_earlier_command(world: World, ssm) -> tuple[str, Path]:  # noqa: F811
    """A server to read with an ssm: identity, and the key an earlier
    `fleet status` read from SSM and left in RAM: the key, and its file
    (the one the ssh file names). SSM's answers are then the test's again."""
    key = _identity_world(world)
    ssm.holds(KEY_PARAMETER, key)
    earlier = world.cli("status")
    assert earlier.exit_code == 0, earlier.output
    ssm.asked_everything()
    ssm.answers.clear()
    held = _identity_file_named_by_the_ssh_file()
    assert held.read_text() == key
    return key, held


def _said_from_ram(result) -> list[str]:
    """The lines on stderr that say the key came from RAM."""
    return [line for line in result.stderr.splitlines() if "RAM" in line]


def _shows_no_key(result, key: str) -> None:
    for text in (result.stdout, result.stderr):
        assert "PRIVATE KEY" not in text and key.splitlines()[1] not in text, "a key's text was printed"


@pytest.mark.parametrize(
    ("command", "code"),
    [
        (("status", "--json"), "ThrottlingException"),
        (("kill", "burst-1"), "AccessDeniedException"),
        (("reconcile", "--apply"), "InternalServerError"),
    ],
    ids=["status", "kill", "reconcile"],
)
def test_with_ssm_unreadable_a_key_held_in_ram_reads_the_fleet_and_says_so_once(ssm, ram, world, command, code):  # noqa: F811
    """The outage cassini-2i57.31 left: the key's parameter cannot be read,
    and the key an earlier command wrote is still in RAM. The command reads
    the servers with it and acts, saying once, on stderr, that the key came
    from RAM because SSM could not be read. kill's second listing and
    reconcile's acting on what it read say nothing more."""
    key, held = _held_by_an_earlier_command(world, ssm)
    ssm.refuses(KEY_PARAMETER, code)

    result = world.cli(*command)

    assert result.exit_code == 0, result.output
    ssm.asked_everything()
    [said] = _said_from_ram(result)
    assert KEY_PARAMETER in said and code in said and str(held) in said, said
    assert "SSM" in said, said
    _shows_no_key(result, key)
    assert held.read_text() == key and stat.S_IMODE(held.stat().st_mode) == 0o600
    if command[0] == "status":
        machines = {m["name"]: m["state"] for m in json.loads(result.stdout)["machines"]}
        assert machines == {"burst-1": "idle"}, "read with the held key, and stdout is still one JSON document"
    else:
        assert world.deleted() == ["101"]


def test_a_rotated_key_replaces_the_one_in_ram_and_an_outage_after_it_uses_the_newer(ssm, ram, world):  # noqa: F811
    """How a rotation is noticed: every read SSM answers is compared with
    the RAM file, which is replaced when they differ. So the key held when
    SSM then cannot be read is the newest one SSM gave, and its .pub too."""
    _, held = _held_by_an_earlier_command(world, ssm)
    newer_public = _string(b"ssh-ed25519") + _string(bytes(range(32, 64)))
    newer = openssh_key(newer_public)
    ssm.holds(KEY_PARAMETER, newer)
    rotated = world.cli("status")
    assert rotated.exit_code == 0, rotated.output
    assert _said_from_ram(rotated) == [], "SSM answered, so nothing came from RAM"
    ssm.asked_everything()
    ssm.answers.clear()
    ssm.refuses(KEY_PARAMETER, "ThrottlingException")

    result = world.cli("reconcile", "--apply")

    assert result.exit_code == 0, result.output
    assert len(_said_from_ram(result)) == 1, result.stderr
    assert held.read_text() == newer
    assert Path(str(held) + ".pub").read_text().split()[1] == base64.b64encode(newer_public).decode()
    assert world.deleted() == ["101"]
    _shows_no_key(result, newer)


def test_with_ssm_unreadable_a_create_authorizes_the_public_half_of_the_key_held_in_ram(ssm, ram, world):  # noqa: F811
    """A create is the key's other use: the new server authorizes the .pub
    beside the key ssh logs in with. With the auth key a file, a create
    goes on during the outage and authorizes the held key's public half,
    and the key is said to come from RAM once, for the probe and the
    create together."""
    key, _ = _held_by_an_earlier_command(world, ssm)
    ssm.refuses(KEY_PARAMETER, "AccessDeniedException")

    result = world.cli("up", "--count", "1", "--apply")

    assert result.exit_code == 0, result.output
    assert len(_said_from_ram(result)) == 1, result.stderr
    [created] = world.created()
    assert PUBLIC_LINE.split()[1] in created["user_data"], "the new server authorizes the held key"
    assert key.splitlines()[1] not in created["user_data"], "the private key went into a cloud-init"
    _shows_no_key(result, key)


@pytest.mark.parametrize("unusable", ["a link", "readable by others", "empty"])
def test_a_held_key_ssh_would_not_use_is_not_used_and_the_command_exits_2_naming_the_parameter(
    ssm,  # noqa: F811
    ram,  # noqa: F811
    world,
    tmp_path,
    unusable,
):
    """Only the file cassini itself writes is a held key: a regular file,
    not a link, readable by this user alone, holding something. A link may
    name anything, ssh refuses a private key others can read, and an empty
    file is no key. Without a held key the outage stops the command, as it
    did before, and reconcile acts on nothing."""
    key, held = _held_by_an_earlier_command(world, ssm)
    copy = tmp_path / "a-copy-of-the-key"
    if unusable == "a link":
        copy.write_text(key)
        copy.chmod(0o600)
        held.unlink()
        held.symlink_to(copy)
    elif unusable == "readable by others":
        held.chmod(0o644)
    else:
        held.write_text("")
    ssm.refuses(KEY_PARAMETER, "AccessDeniedException")

    result = world.cli("reconcile", "--apply")

    _assert_names_it(result, KEY_PARAMETER, "AccessDeniedException")
    assert _said_from_ram(result) == [], result.stderr
    assert world.deleted() == [], "nothing is acted on without a key to read it"
    if unusable == "a link":
        assert held.is_symlink() and copy.read_text() == key, "the link and its target are left as they were"


def test_a_parameter_ssm_says_does_not_exist_exits_2_with_a_key_held_in_ram(ssm, ram, world):  # noqa: F811
    """SSM was read and says the parameter is gone: no outage, and maybe a
    key taken away on purpose, so the key an earlier command left is not
    used (the thin review of cassini-2i57.34)."""
    key, held = _held_by_an_earlier_command(world, ssm)
    ssm.refuses(KEY_PARAMETER, "ParameterNotFound")

    result = world.cli("reconcile", "--apply")

    _assert_names_it(result, KEY_PARAMETER, "ParameterNotFound")
    assert _said_from_ram(result) == [], result.stderr
    assert world.deleted() == []
    assert held.read_text() == key


def test_a_parameter_ssm_answers_empty_exits_2_with_a_key_held_in_ram(ssm, ram, world):  # noqa: F811
    """SSM was read: an emptied parameter is no outage, and may be the
    operator taking the key away, so the key an earlier command left is not
    used."""
    key, held = _held_by_an_earlier_command(world, ssm)
    ssm.holds(KEY_PARAMETER, "")

    result = world.cli("reconcile", "--apply")

    _assert_names_it(result, KEY_PARAMETER, "empty")
    assert _said_from_ram(result) == [], result.stderr
    assert world.deleted() == []
    assert held.read_text() == key, "an empty answer replaces nothing"
