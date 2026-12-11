"""The rule every fleet server installs against its runner reading the cloud metadata service (cassini-9rx5.38).

Every fleet server's metadata service, 169.254.169.254, answers whoever on
the server asks. On Hetzner it hands out the user_data, which holds the
fleet token and the Tailscale key, with no authentication; on AWS it hands
out the user_data and the cassini-fleet-server role's credentials. The IMDS
hop limit of 1 stops a container on a bridge network, but the runs here use
rootless Docker, whose network helper (rootlesskit's gvisor-tap-vsock,
slirp4netns, or pasta) ends each container connection in user space and
opens it again from the host's network namespace as sacirunner, uid 1003.
So the host refuses that uid the metadata address, IPv4 and AWS's IPv6
one, and keeps refusing it after every reboot and on every server booted
from a baked image. The idle guard reads the same service as root, which
the rule does not match.

The tests take the rendered cloud-init, exactly as a server receives it,
and run its block script against a fake iptables and ip6tables. The fakes
keep any rule they are given, so the tests show which rules the script
installs, and when, not that a rule stops anything. That a container on a
real server fails to reach 169.254.169.254 rests on rootless Docker's
helper opening its connections as uid 1003, and on the kernel's owner
match; only the live check in cassini-9rx5.38's acceptance shows it. A
container on the rootful daemon's bridge leaves through FORWARD, which no
rule here covers (docs/architecture/fleet.md, "Metadata block").

The questions, and the tests that answer them:

    which rules does the block install?       one per family, in OUTPUT: uid 1003 to the metadata address refused
    does a rule stop a container's request?   not shown here: the live check on a real server
    is the uid the runner's?                  the one useradd gives sacirunner, and its rootless socket's
    run again, by cloud-init or a reboot?     one rule each, never a second
    a rule that cannot be added?              the unit fails, loudly
    and cloud-init, after a failed block?     never reports the server done
    does it survive a reboot?                 an enabled unit, ordered before any network comes up
    and on first boot?                        on before sacirunner exists or can log in
    can the guard still read its tags?        it runs as root, which no rule matches
"""

from __future__ import annotations

import json
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from cassini.fleet import service
from tests.test_fleet_idle_guard import _aws_pool, _files, _pool, _runcmd

BLOCK_SCRIPT = "/usr/local/lib/cassini-fleet/metadata-block"
BLOCK_UNIT = "cassini-fleet-metadata-block"
GUARD_UNIT = "/etc/systemd/system/cassini-fleet-idle-guard.service"
# What a server touches once its cloud-init has done everything (the bake
# checks it before it seals: cassini/fleet/bake.sh).
DONE_MARKER = "/var/lib/cassini-fleet-cloud-init-done"

# What each tool must end up holding in its OUTPUT chain: the runner's
# traffic to the metadata address refused, and nothing else touched.
IPV4_RULE = "-d 169.254.169.254 -m owner --uid-owner 1003 -j REJECT"
IPV6_RULE = "-d fd00:ec2::254 -m owner --uid-owner 1003 -j REJECT"

# `iptables` or `ip6tables` with -C, -I, or -A on one chain, keeping each
# chain's rules in <state>/<tool>.json. -C answers 0 for a rule held and 1
# otherwise, as the real tool does; <state>/<tool>.fail makes every -I and
# -A fail with exit 4, as a kernel without the owner match would.
FAKE_NETFILTER = """
import json, os, sys

tool = os.path.basename(sys.argv[0])
state = os.environ["FAKE_NETFILTER"]
path = os.path.join(state, tool + ".json")
chains = json.load(open(path)) if os.path.exists(path) else {}
op, chain, rule = sys.argv[1], sys.argv[2], " ".join(sys.argv[3:])
held = chains.setdefault(chain, [])
if op == "-C":
    if rule not in held:
        print(f"{tool}: Bad rule (does a matching rule exist in that chain?).", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)
if op not in ("-I", "-A"):
    sys.exit(f"fake {tool}: unexpected {sys.argv[1:]}")
if os.path.exists(os.path.join(state, tool + ".fail")):
    sys.exit(4)
if op == "-I":
    held.insert(0, rule)
else:
    held.append(rule)
json.dump(chains, open(path, "w"))
"""


# `systemctl` and `touch`, by the name runcmd calls them. systemctl answers
# `is-active <unit>` as the real one does, the unit's state on stdout and
# exit 0 only for `active`, from <state>/<unit> ("active" when absent), and
# answers 0 to anything else; `touch` writes no file and records its
# operands in <state>/touched. Every call is recorded in <state>/calls.
FAKE_SYSTEMD = """
import os, sys

tool = os.path.basename(sys.argv[0])
state = os.environ["FAKE_SYSTEMD"]
with open(os.path.join(state, "calls"), "a") as calls:
    calls.write(" ".join([tool, *sys.argv[1:]]) + "\\n")
operands = [a for a in sys.argv[1:] if not a.startswith("-")]
if tool == "touch":
    with open(os.path.join(state, "touched"), "a") as touched:
        touched.writelines(f"{path}\\n" for path in operands)
    sys.exit(0)
if operands[:1] == ["is-active"]:
    worst = 0
    for unit in operands[1:]:
        path = os.path.join(state, unit.removesuffix(".service"))
        status = open(path).read().strip() if os.path.exists(path) else "active"
        if "--quiet" not in sys.argv and "-q" not in sys.argv:
            print(status)
        worst = worst if status == "active" else 3
    sys.exit(worst)
"""


def _rendered(tmp_path: Path, provider: str) -> str:
    pool = _pool(tmp_path) if provider == "hetzner" else _aws_pool(tmp_path)
    return service.user_data(pool, "burst-1" if provider == "hetzner" else "spot-1")


class Host:
    """The server's netfilter, as the block script sees it: the rendered
    script, and a fake iptables and ip6tables first on its PATH."""

    def __init__(self, tmp_path: Path, text: str) -> None:
        self.script = tmp_path / "metadata-block.sh"
        self.script.write_text(_files(text)[BLOCK_SCRIPT]["content"])
        self.state = tmp_path / "netfilter"
        self.state.mkdir()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for tool in ("iptables", "ip6tables"):
            fake = bin_dir / tool
            fake.write_text(f"#!{sys.executable} -I\n{FAKE_NETFILTER}")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_NETFILTER": str(self.state)}

    def boot(self) -> subprocess.CompletedProcess[str]:
        """The unit's ExecStart, as systemd runs it."""
        argv = ["/bin/sh", "-e", str(self.script)]
        return subprocess.run(argv, env=self.env, capture_output=True, text=True, timeout=60, check=False)

    def rules(self, tool: str) -> dict[str, list[str]]:
        path = self.state / f"{tool}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def reboot(self) -> None:
        """Netfilter's rules live in the kernel: a reboot starts with none."""
        for path in self.state.glob("*.json"):
            path.unlink()


@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_the_block_installs_one_owner_rule_per_family_refusing_the_runners_uid(tmp_path, provider):
    """Each tool holds one rule, in OUTPUT, where the helper's own
    connections leave from: the metadata address refused to uid 1003. A
    refusal, not a drop, so a library probing for a cloud fails at once
    instead of waiting out its timeout. No other chain or address is touched,
    so AWS's DNS (169.254.169.253) and time (169.254.169.123) still answer.
    The rules as the script installs them; whether they stop the runner's
    traffic is the live check's (module docstring)."""
    host = Host(tmp_path, _rendered(tmp_path, provider))

    done = host.boot()

    assert done.returncode == 0, done.stderr
    assert host.rules("iptables") == {"OUTPUT": [IPV4_RULE]}
    assert host.rules("ip6tables") == {"OUTPUT": [IPV6_RULE]}


@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_the_refused_uid_is_the_one_the_runner_is_given(tmp_path, provider):
    """The rule names the uid, not the user: on first boot it is applied
    before sacirunner exists. So every rule the block installs must refuse
    the uid useradd gives sacirunner, which its rootless Docker socket is
    also named after, and no other."""
    text = _rendered(tmp_path, provider)
    host = Host(tmp_path, text)
    assert host.boot().returncode == 0
    installed = [rule for tool in ("iptables", "ip6tables") for rules in host.rules(tool).values() for rule in rules]
    [useradd] = [c for c in _runcmd(text) if "useradd" in c]
    given = re.search(r" -u (\d+) ", useradd)
    socket = re.search(r"/run/user/(\d+)/docker\.sock", _files(text)["/etc/cron.d/cassini-reap"]["content"])

    assert useradd.endswith(" sacirunner") and given and socket
    refused = [found.group(1) if (found := re.search(r"--uid-owner (\d+) ", rule)) else rule for rule in installed]
    assert len(installed) == 2
    assert refused == [given.group(1)] * 2 == [socket.group(1)] * 2


def test_the_block_is_applied_once_however_often_it_runs(tmp_path):
    """A server booted from a baked image applies it at boot and again when
    cloud-init enables the unit; neither adds a second rule. A reboot
    starts with no rules, and the unit puts them back."""
    host = Host(tmp_path, _rendered(tmp_path, "hetzner"))

    assert host.boot().returncode == 0
    second = host.boot()

    assert second.returncode == 0, second.stderr
    assert host.rules("iptables") == {"OUTPUT": [IPV4_RULE]}
    assert host.rules("ip6tables") == {"OUTPUT": [IPV6_RULE]}

    host.reboot()
    assert host.boot().returncode == 0
    assert host.rules("iptables") == {"OUTPUT": [IPV4_RULE]}
    assert host.rules("ip6tables") == {"OUTPUT": [IPV6_RULE]}


@pytest.mark.parametrize("tool", ["iptables", "ip6tables"])
def test_a_rule_that_cannot_be_added_fails_the_unit(tmp_path, tool):
    """A block that silently did nothing would leave the metadata service
    open while every check looked fine; the unit fails instead, so systemctl
    --failed shows it, and cloud-init never reports the server done (the
    test below)."""
    host = Host(tmp_path, _rendered(tmp_path, "aws"))
    (host.state / f"{tool}.fail").touch()

    done = host.boot()

    assert done.returncode != 0
    assert host.rules(tool).get("OUTPUT", []) == []


def _finish(tmp_path: Path, text: str, block: str | None) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Every runcmd step that names the done marker, run as cloud-init runs
    runcmd: one `#!/bin/sh` script, a line per item, no -e (cloud-init 24.4
    util.shellify, util.py:2323-2357). systemctl and touch are fakes, so
    nothing under /var/lib is written; `block` is the metadata block unit's
    state, None for active."""
    state = tmp_path / "systemd"
    state.mkdir()
    if block is not None:
        (state / BLOCK_UNIT).write_text(block + "\n")
    bin_dir = tmp_path / "systemd-bin"
    bin_dir.mkdir()
    for tool in ("systemctl", "touch"):
        fake = bin_dir / tool
        fake.write_text(f"#!{sys.executable} -I\n{FAKE_SYSTEMD}")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    steps = [c for c in _runcmd(text) if DONE_MARKER in c]
    assert steps, "no runcmd step writes the done marker"
    script = tmp_path / "runcmd"
    script.write_text("#!/bin/sh\n" + "".join(f"{step}\n" for step in steps))
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_SYSTEMD": str(state)}
    done = subprocess.run(["/bin/sh", str(script)], env=env, capture_output=True, text=True, timeout=60, check=False)
    return done, state


@pytest.mark.parametrize("block", ["failed", "inactive"])
@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_a_server_whose_block_is_not_active_never_reports_done(tmp_path, provider, block):
    """runcmd does not stop at a failing step, so a block that failed would
    leave the rest of provisioning going on without it, the done marker
    included. The marker waits for the block's unit to be active. Its step
    is runcmd's last, so the script cloud-init runs ends failed, and its
    scripts_user module fails, logging "Failed to run module %s (%s in %s)"
    (cloud-init 24.4 cc_scripts_user.py:32-46; subp.py:385-389, runparts
    raising for a script that failed). A builder
    whose block failed is never sealed: the bake's own step starts with
    `test -f` on the marker."""
    text = _rendered(tmp_path, provider)

    done, state = _finish(tmp_path, text, block)

    assert done.returncode != 0
    assert not (state / "touched").exists()
    assert f"systemctl is-active {BLOCK_UNIT}" in (state / "calls").read_text()
    assert DONE_MARKER in _runcmd(text)[-1]


@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_a_server_whose_block_is_active_reports_done(tmp_path, provider):
    done, state = _finish(tmp_path, _rendered(tmp_path, provider), None)

    assert done.returncode == 0, done.stderr
    assert (state / "touched").read_text().splitlines() == [DONE_MARKER]


@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_the_block_is_restored_at_every_boot_before_any_network_comes_up(tmp_path, provider):
    """Rules in the kernel do not outlive a reboot, and a baked image boots
    with sacirunner, its keys, and its lingering rootless Docker already in
    place. So an enabled unit applies the block early in every boot: pulled
    in by sysinit.target, before network-pre.target, which comes before
    Tailscale, sshd, Docker, and sacirunner's own systemd. Default
    dependencies would order it after sysinit.target, which cloud-init's
    network stage comes before: a cycle, so it opts out of them."""
    text = _rendered(tmp_path, provider)
    unit = _files(text)[f"/etc/systemd/system/{BLOCK_UNIT}.service"]["content"].splitlines()

    assert "DefaultDependencies=no" in unit
    assert "Wants=network-pre.target" in unit
    assert "Before=network-pre.target" in unit
    assert "WantedBy=sysinit.target" in unit
    assert "Type=oneshot" in unit and "RemainAfterExit=yes" in unit
    assert f"ExecStart=/bin/sh -e {BLOCK_SCRIPT}" in unit
    assert f"systemctl enable --now {BLOCK_UNIT}" in _runcmd(text)


@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_on_first_boot_the_block_is_on_before_the_runner_exists_or_can_log_in(tmp_path, provider):
    """No run can start before sacirunner exists, holds the fleet's key,
    and has its rootless Docker; the block is on before the first of them.
    It comes after the tailnet join and the guard, which both run as root:
    neither is held up by it, and a server whose block failed is still
    reachable and still deletes itself."""
    commands = _runcmd(_rendered(tmp_path, provider))

    def first(part: str) -> int:
        return next(i for i, c in enumerate(commands) if part in c)

    block = commands.index(f"systemctl enable --now {BLOCK_UNIT}")
    assert first("tailscale up") < block
    assert commands.index("systemctl enable --now cassini-fleet-idle-guard.timer") < block
    assert block < first("id -u sacirunner >/dev/null 2>&1 || useradd")
    assert block < first("> /home/sacirunner/.ssh/authorized_keys") < first("test -x /home/sacirunner/bin/dockerd")


@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_the_guard_still_reads_the_metadata_service_as_root(tmp_path, provider):
    """The guard reads this server's id (Hetzner) or its tags (AWS, IMDSv2)
    from the metadata service. Its unit names no User=, so systemd runs it
    as root, uid 0, and every rule the block installs matches one owner
    uid, not root's: a rule without the owner match, or one that negates
    it, would refuse the guard too."""
    text = _rendered(tmp_path, provider)
    host = Host(tmp_path, text)
    assert host.boot().returncode == 0
    installed = [rule for tool in ("iptables", "ip6tables") for rules in host.rules(tool).values() for rule in rules]
    unit = _files(text)[GUARD_UNIT]["content"]

    assert not [line for line in unit.splitlines() if line.startswith(("User=", "DynamicUser="))]
    assert installed
    owners = [re.search(r"-m owner --uid-owner (\d+) ", rule) for rule in installed]
    assert [found.group(1) != "0" if found else rule for found, rule in zip(owners, installed, strict=True)] == [
        True
    ] * len(installed)
