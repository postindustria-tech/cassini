"""A rootless daemon's death takes its containers' processes with it (cassini-tjzo).

Measured on worker-a-vm. Rootless dockerd runs in docker.service, a unit of
the identity's own user manager, and that unit's cgroup holds rootlesskit,
dockerd, containerd and one containerd shim per container. A container's own
processes are not there: runc asks the same user manager for a transient
unit, docker-<id>.scope in its user.slice, so they run beside docker.service
rather than inside it. When the kernel's OOM killer took dockerd on
2026-11-22 at 14:28:52Z, systemd killed docker.service's cgroup, the shims
included, and nothing reached the scopes: 117 processes in 25 of them held
42.6 GB until someone killed them by hand, and on 2026-11-25 another 13 of
that day's scopes still held 19.4 GB, parented by the user manager, with no
shim anywhere. KillMode=control-group would not have changed that: it acts on
the same cgroup KillMode=mixed already emptied.

So every path that provisions rootless Docker installs one drop-in for
docker.service, box-wide under /etc/systemd/user so that it covers every
identity's daemon, whose ExecStopPost kills every docker-*.scope of that user
manager. systemd.service(5) runs ExecStopPost once the service has stopped,
"including cases ... where the service exited unexpectedly", and Restart=
starts the daemon again only after it, so a new dockerd never starts beside
its predecessor's containers. systemctl(1): a glob that matches no unit "is
not considered an error".

The questions, and the tests that answer them:

    what does a fleet server boot with?                the drop-in, in its rendered cloud-init
    does it kill every container scope, and only them? docker-<id>.scope, never another unit
    can the sweep keep dockerd from coming back?       no: its failure is ignored, its wait bounded
    is it in place before the daemon first starts?     write_files, outside any home directory
    does a manager that already loaded dockerd read it? the fleet reloads sacirunner's, never restarts
    does the VM template carry it?                     byte for byte the fleet's
    does setup-rootless-docker.sh install it?          the same file; every running manager reloads
"""

from __future__ import annotations

import fnmatch
import shlex
import subprocess
from pathlib import Path

import pytest

from cassini.fleet import service
from tests.test_fleet_idle_guard import _aws_pool, _files, _pool, _runcmd

ROOT = Path(__file__).resolve().parent.parent
VM_TEMPLATE = ROOT / "docs" / "vm-cloud-init.yaml"
SETUP_SCRIPT = ROOT / "scripts" / "setup-rootless-docker.sh"

# Where a user manager reads drop-ins for a unit of its own (systemd.unit(5),
# "Load path when running in user mode": /etc/systemd/user), for every
# identity on the box at once.
DROP_IN_DIR = "/etc/systemd/user/docker.service.d"
DROP_IN = f"{DROP_IN_DIR}/50-cassini-stop-containers.conf"

# A container's own unit, as runc names it: one of the scopes found on
# worker-a-vm holding a dead daemon's postgres.
CONTAINER_SCOPE = "docker-08a21236538490e4e9db1e44da06734962af1990788cc04dc87ce0b03951f419.scope"
# Every other unit a rootless identity's user manager held there, the daemon's
# own unit first. The sweep runs after it has stopped, but a glob that also
# took a user's dbus or its init scope would be a box-wide outage.
OTHER_UNITS = ("docker.service", "dbus.socket", "gpg-agent-ssh.socket", "init.scope", "app.slice", "user.slice")


def _fleet_drop_in(tmp_path: Path, provider: str = "hetzner") -> str:
    pool = _pool(tmp_path) if provider == "hetzner" else _aws_pool(tmp_path)
    files = _files(service.user_data(pool, "burst-1"))
    assert DROP_IN in files, f"a fleet server boots without {DROP_IN}: {sorted(files)}"
    return files[DROP_IN]["content"]


def _stop_post(drop_in: str) -> str:
    """The one ExecStopPost= the drop-in sets, read as systemd reads a unit
    file: `#` and `;` lines are comments, and the file has one section,
    [Service]. A list setting may repeat, so every line of it is counted."""
    lines = [line.strip() for line in drop_in.splitlines() if line.strip() and not line.lstrip().startswith(("#", ";"))]
    assert lines[0] == "[Service]" and not [line for line in lines[1:] if line.startswith("[")], drop_in
    commands = [line.split("=", 1)[1] for line in lines[1:] if line.split("=", 1)[0].strip() == "ExecStopPost"]
    assert len(commands) == 1, drop_in
    return commands[0]


def _sweep(command: str) -> tuple[list[str], list[str]]:
    """(the bound around it, the systemctl argv): `-` stripped, the command
    split as systemd splits it."""
    argv = shlex.split(command.removeprefix("-"))
    at = next(i for i, word in enumerate(argv) if word.rsplit("/", 1)[-1] == "systemctl")
    return argv[:at], argv[at:]


@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_a_fleet_server_boots_with_the_drop_in(tmp_path, provider):
    """The server's own user manager reads it for sacirunner's docker.service,
    whatever the provider."""
    drop_in = _fleet_drop_in(tmp_path, provider)

    assert _stop_post(drop_in)


def test_the_sweep_kills_every_container_scope_and_no_other_unit(tmp_path):
    """systemctl --user, so it asks the user manager the daemon ran under,
    which is the one that made the scopes; SIGKILL, because these containers
    have no daemon to stop them gracefully and the box may be out of memory
    already; the glob, because their names are their ids."""
    _, systemctl = _sweep(_stop_post(_fleet_drop_in(tmp_path)))

    assert "--user" in systemctl and "kill" in systemctl, systemctl
    assert "--signal=SIGKILL" in systemctl or "--signal=KILL" in systemctl, systemctl
    patterns = [word for word in systemctl[systemctl.index("kill") + 1 :] if not word.startswith("-")]
    assert patterns and any(fnmatch.fnmatchcase(CONTAINER_SCOPE, p) for p in patterns), patterns
    hit = [(unit, p) for unit in OTHER_UNITS for p in patterns if fnmatch.fnmatchcase(unit, p)]
    assert hit == [], hit


def test_the_sweep_cannot_keep_the_daemon_from_coming_back(tmp_path):
    """A failing ExecStopPost without `-` marks the service failed, and the
    rootless unit sets TimeoutSec=0, so a sweep that hung would hold
    docker.service in its stop for good. Ignored on failure, bounded in time."""
    command = _stop_post(_fleet_drop_in(tmp_path))
    bound, _ = _sweep(command)

    assert command.startswith("-"), command
    assert [Path(word).name for word in bound[:1]] == ["timeout"], bound
    assert 0 < int(bound[1]) <= 120, bound


def test_the_drop_in_is_in_place_before_the_daemon_first_starts(tmp_path):
    """write_files runs before runcmd, where the rootless installer starts
    docker.service, and before runcmd creates sacirunner, so a file under
    /home would make root own a home useradd then refuses to populate."""
    text = service.user_data(_pool(tmp_path), "burst-1")

    assert DROP_IN in _files(text)
    assert not DROP_IN.startswith("/home/")
    assert any("get.docker.com/rootless" in command for command in _runcmd(text))


def _stand_ins(tmp_path: Path, running: tuple[int, ...]) -> tuple[dict[str, str], Path]:
    """`systemctl` and `sudo` for a root shell on a box whose running user
    managers are `running`, by uid. systemctl answers `list-units` as systemd
    does and `is-active` for them, and refuses anything else, so a restart
    could not pass unseen; sudo records what it was asked to run and runs
    nothing. Each call lands in the log, one per line."""
    bin_dir = tmp_path / "root-bin"
    bin_dir.mkdir()
    log = tmp_path / "root-calls"
    units = "".join(f"user@{uid}.service loaded active running User Manager for UID {uid}\\n" for uid in running)
    active = " ".join(f"user@{uid}.service" for uid in running)
    (bin_dir / "systemctl").write_text(
        "#!/bin/sh\n"
        f'echo "systemctl $*" >> "{log}"\n'
        'case "$*" in\n'
        f"  \"list-units --plain --no-legend --state=running user@*.service\") printf '{units}' ;;\n"
        '  "is-active --quiet "*) case " ' + active + ' " in *" $3 "*) exit 0 ;; esac; exit 3 ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n"
    )
    (bin_dir / "sudo").write_text(f'#!/bin/sh\necho "sudo $*" >> "{log}"\n')
    for name in ("systemctl", "sudo"):
        (bin_dir / name).chmod(0o755)
    return {"PATH": f"{bin_dir}:/usr/bin:/bin"}, log


def _calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def _reload_of(uid: int, user: str) -> str:
    """How a root shell asks one user's manager to reload: as that user, at
    its runtime directory, where `systemctl --user` finds its manager."""
    return f"sudo -u {user} XDG_RUNTIME_DIR=/run/user/{uid} systemctl --user daemon-reload"


@pytest.mark.parametrize("running", [True, False], ids=["manager-running", "manager-not-yet-started"])
def test_a_fleet_server_reloads_sacirunners_manager_and_never_restarts_dockerd(tmp_path, running):
    """A server booted from an image baked before the drop-in existed: its
    lingering sacirunner manager may have loaded docker.service before
    write_files wrote the file, and reads it only on a reload. One whose
    manager has not started reads it when it loads the unit, and the step
    asks nothing. The step comes after the rootless install."""
    commands = _runcmd(service.user_data(_pool(tmp_path), "burst-1"))
    [step] = [c for c in commands if "systemctl --user daemon-reload" in c]
    install = next(i for i, c in enumerate(commands) if "get.docker.com/rootless" in c)
    env, log = _stand_ins(tmp_path, (1003,) if running else ())

    done = subprocess.run(["/bin/sh", "-c", step], env=env, capture_output=True, text=True, timeout=60, check=False)

    assert done.returncode == 0, done.stderr
    assert commands.index(step) > install
    reloads = [c for c in _calls(log) if c.startswith("sudo ")]
    assert reloads == ([_reload_of(1003, "sacirunner")] if running else [])
    assert not [c for c in commands if "restart" in c and "docker" in c]


def test_the_vm_template_carries_the_fleets_drop_in_byte_for_byte(tmp_path):
    """docs/vm-cloud-init.yaml is the template the fleet's was adapted from. A
    VM booted from it gets the same drop-in, so the two cannot drift."""
    files = _files(VM_TEMPLATE.read_text())

    assert DROP_IN in files, sorted(files)
    assert files[DROP_IN]["content"] == _fleet_drop_in(tmp_path)


def _setup_rootless_docker(tmp_path: Path) -> list[tuple[list[str], str | None]]:
    """Run scripts/setup-rootless-docker.sh against a box whose ssh records
    each call and answers every one with success and no output, as a box
    already provisioned would. Every call, in order: its argv, and the
    script it piped to root's shell when it did."""
    log = tmp_path / "ssh-log"
    log.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(
        "#!/bin/sh\n"
        'i=$(cat "$SSH_LOG/n" 2>/dev/null || echo 0); echo $((i + 1)) > "$SSH_LOG/n"\n'
        'printf \'%s\\n\' "$@" > "$SSH_LOG/$i.args"\n'
        'case "$*" in *"bash -s"*) cat > "$SSH_LOG/$i.stdin" ;; esac\n'
        "exit 0\n"
    )
    ssh.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "SSH_LOG": str(log)}
    done = subprocess.run(
        ["bash", str(SETUP_SCRIPT), "box.test"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    calls = []
    for i in range(int((log / "n").read_text())):
        stdin = log / f"{i}.stdin"
        calls.append(((log / f"{i}.args").read_text().splitlines(), stdin.read_text() if stdin.exists() else None))
    return calls


def test_setup_rootless_docker_installs_the_same_drop_in_and_reloads_every_running_manager(tmp_path):
    """The script that set up worker-a-vm and worker-vm. What it pipes to
    root's shell runs here with /etc/systemd/user moved under tmp_path, on a
    box where sacirunner's manager and a colleague's are running, and must
    write the fleet's drop-in exactly. The file is box-wide, so every running
    manager reloads, not only sacirunner's: each has docker.service loaded
    already and reads the file only then. Nothing restarts: a restart would
    end every run on a shared box."""
    calls = _setup_rootless_docker(tmp_path)

    writes = [i for i, (_, stdin) in enumerate(calls) if stdin is not None and DROP_IN in stdin]
    assert len(writes) == 1, [stdin for _, stdin in calls]
    etc = tmp_path / "etc-systemd-user"
    script = calls[writes[0]][1]
    assert script is not None
    env, log = _stand_ins(tmp_path, (1003, 1004))
    done = subprocess.run(
        ["bash", "-c", script.replace("/etc/systemd/user", str(etc))],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert (etc / "docker.service.d" / Path(DROP_IN).name).read_text() == _fleet_drop_in(tmp_path)

    asked = _calls(log)
    assert [c for c in asked if c.startswith("sudo ")] == [_reload_of(1003, "#1003"), _reload_of(1004, "#1004")]
    remote = [" ".join(argv) for argv, _ in calls] + [stdin for _, stdin in calls if stdin is not None] + asked
    restarts = [command for command in remote if "restart" in command and "docker" in command]
    assert restarts == [], restarts
