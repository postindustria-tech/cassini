"""Where the workloads run is not the same question as where this process runs.

Until the KVM rebuild (Aug 2026) those were one question: `saci` ran on the Mac
or on `example`, and `example` was both the machine you might be sitting on AND
the machine with the docker daemon, the mirrored tree and the test results. One
predicate, `is_on_box()`, answered all of it correctly.

The VM split them. Workloads moved to `cassini-vm`, a KVM guest with its own
kernel — that separation is the entire point, because heavy pytest/xdist load
panicked the host's kernel three times in one night. The host stayed exactly
where it was, still called `example`, still running caddy/authelia/argilla and
the `code-server@claudeuser` sessions a person might launch `saci` from.

So from the host, `is_on_box()` still answers True — and every consumer that
took it to mean "the daemon, the tree and the results are local" now reaches
for the wrong machine. The worst case is not a wrong reading: it is
`salesagent-remote-run` executing a full heavy run on the bare metal, which is
precisely the workload the VM exists to contain.

These tests pin the distinction so it cannot silently collapse again.
"""

import ast
import re
import subprocess
from pathlib import Path

import pytest

from cassini import runtime
from tests.package_scan import PKG, modules, plant, rel

BIN = Path(__file__).resolve().parent.parent / "bin"

# The guest that runs workloads. Confirmed live: `ssh worker-vm hostname`.
VM_HOSTNAME = "cassini-vm"
# The physical host. Confirmed live: `ssh controller-host hostname` -> example.example.invalid
HOST_HOSTNAME = "example"


class TestTheTwoQuestionsAreAskedSeparately:
    """`is_on_box()` and `on_workload_host()` must be able to disagree."""

    def test_on_the_physical_host_workloads_are_not_local(self, monkeypatch):
        """The case that broke: sitting on example, daemon and tree are in the VM.

        A box-native session (code-server@claudeuser runs on the HOST, per
        docs/architecture/topology.md) must treat the workload machine as
        remote, exactly as the Mac does.
        """
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "example.example.invalid")

        assert runtime.is_on_box() is True, "still genuinely on the physical host"
        assert runtime.on_workload_host() is False, (
            "workloads live in the VM — treating them as local puts test load "
            "back on the bare-metal kernel the VM exists to protect"
        )

    def test_inside_the_vm_workloads_are_local(self, monkeypatch):
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: VM_HOSTNAME)

        assert runtime.on_workload_host() is True
        assert runtime.is_on_box() is False, "the VM is not the physical host"

    def test_from_the_mac_neither_is_local(self, monkeypatch):
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "maintainers-mbp.local")

        assert runtime.is_on_box() is False
        assert runtime.on_workload_host() is False

    def test_saci_local_override_still_forces_the_workload_answer(self, monkeypatch):
        """The existing escape hatch must keep working, or testing gets harder."""
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "maintainers-mbp.local")
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert runtime.on_workload_host() is True
        monkeypatch.setenv("CASSINI_LOCAL", "0")
        assert runtime.on_workload_host() is False


class TestDaemonAddressingFollowsTheWorkloadHost:
    """docker_env() and client() must ask 'where is the daemon', not 'where am I'."""

    def test_on_the_host_the_daemon_is_still_addressed_over_ssh(self, monkeypatch):
        """The live P0: popping DOCKER_HOST here talks to the host's own daemon.

        That daemon runs vikunja/authelia/argilla — and would run the test
        containers too, on the kernel that kept panicking.
        """
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "example.example.invalid")
        # docker_env() -> _box_docker_endpoint() would otherwise probe the
        # real socket path over ssh via the resolver conftest.py registers
        # session-wide (identity.docker_socket) -- this test only cares about
        # DOCKER_HOST addressing, not the resolved socket path, so give it a
        # fixed local answer (cassini-ufr).
        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", lambda: "/var/run/docker.sock")

        env = runtime.docker_env()

        # UPDATED to the identity roadmap's step 2 mechanism (cassini-i388):
        # DOCKER_HOST=ssh://{host}, set directly, not a docker context name.
        # Deliberately NOT loosened. This asserted `DOCKER_HOST == ssh://
        # {host()}` literally — the mechanism — while the PROPERTY it exists
        # to protect is that a physical-host invocation never reaches that
        # host's own daemon. cassini-03k.40 warns against deleting or
        # weakening this test to make a migration green, so the property is
        # asserted directly and in both halves: something addresses the VM,
        # and nothing addresses a local socket.
        addressed = env.get("DOCKER_HOST")
        assert addressed, "nothing addresses a daemon at all — docker would use the default context"
        assert env["DOCKER_HOST"] == f"ssh://{runtime.host()}", (
            "on the physical host the daemon is in the VM, one ssh hop away — the same as from the Mac"
        )
        assert not env["DOCKER_HOST"].startswith("unix://"), (
            "a local socket here is the physical host's own daemon — vikunja, authelia, and the test "
            "containers too, on the kernel that kept panicking"
        )

    def test_the_address_follows_remote_test_host(self, monkeypatch):
        """cassini-03k.40's naming requirement, inherited: one fixed address
        that ignores REMOTE_TEST_HOST would point at a machine the caller did
        not ask for -- the exact addressing bug the identity roadmap exists
        to end. `context_name()` used to carry this; the derived DOCKER_HOST
        does now."""
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "example.example.invalid")
        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", lambda: "/var/run/docker.sock")
        monkeypatch.setenv("REMOTE_TEST_HOST", "some-other-box")

        assert runtime.docker_env()["DOCKER_HOST"] == "ssh://some-other-box"

    def test_inside_the_vm_the_local_socket_is_used(self, monkeypatch):
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: VM_HOSTNAME)

        assert "DOCKER_HOST" not in runtime.docker_env()

    def test_a_deliberately_set_unix_socket_survives_on_the_workload_host(self, monkeypatch):
        """cassini-dh6: the supervisor is TOLD which socket to use. Obey it.

        lifecycle.launch starts the supervisor with `-e DOCKER_HOST=unix://{sock}`
        because a rootless daemon listens on /run/user/<uid>/docker.sock and the
        docker CLI's compiled-in default, /var/run/docker.sock, is not there.
        Inside that container on_workload_host() is True (--network host, hostname
        cassini-vm), so this branch is the one every docker_cli() call takes — and
        it popped the variable outright. Every `cassini test <suite>` slice died
        with "Cannot connect to the Docker daemon at unix:///var/run/docker.sock".

        The pop's premise ("the daemon IS local, so the default is right") was
        true only while local meant ROOTFUL. Under rootless "local" and
        "/var/run/docker.sock" are different facts, and the resolved one is the
        one that was handed to us.
        """
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: VM_HOSTNAME)
        monkeypatch.setenv("DOCKER_HOST", "unix:///run/user/1003/docker.sock")

        assert runtime.docker_env().get("DOCKER_HOST") == "unix:///run/user/1003/docker.sock", (
            "the supervisor's own launch resolved this socket; discarding it points "
            "the CLI back at a rootful default that does not exist under rootless"
        )

    def test_an_inherited_ssh_hop_is_still_dropped_on_the_workload_host(self, monkeypatch):
        """The half of the pop that was always right, and must stay.

        The VM does not ssh to itself. An ssh:// address reaching this branch is
        an inherited leftover from the client that dispatched the run, and obeying
        it would send the supervisor's docker calls back out over the network to
        the machine it is already running on.
        """
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: VM_HOSTNAME)
        monkeypatch.setenv("DOCKER_HOST", "ssh://worker-vm")

        assert "DOCKER_HOST" not in runtime.docker_env()

    def test_an_ambient_docker_host_is_not_discarded_on_the_physical_host(self, monkeypatch):
        """The old code popped DOCKER_HOST outright. That is the destructive half.

        A wrong address fails loudly; discarding a correct one that someone set
        deliberately fails by quietly doing the wrong thing instead.
        """
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "example.example.invalid")
        monkeypatch.setenv("DOCKER_HOST", "ssh://somewhere-else")

        # STRENGTHENED. This asserted only `is not None`, which passed while the
        # code SUBSTITUTED its own address — so the very thing the docstring
        # above calls "the destructive half" was what happened, and the test
        # written to prevent it agreed. Verified by hand:
        # DOCKER_HOST=ssh://somewhere-deliberate came back as ssh://worker-vm.
        #
        # cassini-03k.40 cites THIS test as what would catch a naive migration
        # to docker contexts. It would not have.
        assert runtime.docker_env().get("DOCKER_HOST") == "ssh://somewhere-else"

    def test_a_local_socket_override_is_still_refused_off_box(self, monkeypatch):
        """The limit of honouring an override, and the reason it has one.

        Respecting a deliberate remote address is right. Respecting
        unix:///var/run/docker.sock from the PHYSICAL HOST is the crash boundary
        failing open — that daemon runs vikunja/authelia/argilla and would run
        the test containers too, on the kernel that kept panicking.

        So the rule is not "always obey" but "obey another BOX"; a local socket
        off-box is the one address that cannot be what the caller meant.
        """
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "example.example.invalid")
        monkeypatch.setattr(runtime, "_SOCKET_RESOLVER", lambda: "/var/run/docker.sock")
        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")

        env = runtime.docker_env()
        assert not env["DOCKER_HOST"].startswith("unix://"), (
            "a local socket override off-box survived into the derived address -- the physical "
            "host's own daemon is the crash boundary, not a value to honour"
        )
        assert env["DOCKER_HOST"] == f"ssh://{runtime.host()}", (
            "the crash-boundary override should fall through to the SAME derived ssh:// address "
            "docker_cli() uses when nothing overrides it at all"
        )


class TestCommandExecutionFollowsTheWorkloadHost:
    def test_on_the_physical_host_commands_are_sent_to_the_vm(self, monkeypatch):
        """`docker compose build` must run where the tree and daemon are.

        Executed locally on the host it would build against the host's daemon,
        from a tree the host does not have.

        Deliberately calls the REAL `runtime.run_remote()` rather than mocking
        it away (cassini-ufr): the ssh-vs-local branch this pins IS run_remote's
        own body (`["bash", "-c", cmd] if on_workload_host() else ["ssh", ...]`),
        so a mock standing in for run_remote here would only assert that the
        mock does what the mock was told to do. Only `subprocess.run` is faked,
        one layer below -- zero network reach either way, but this is the one
        test in the fast batch where the call to run_remote() itself, not just
        what is beneath it, is the fact under test.
        """
        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(runtime.socket, "gethostname", lambda: "example.example.invalid")
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(runtime.subprocess, "run", fake_run)
        runtime.read_box_file("/nonexistent", expand_tilde=False)

        assert seen["argv"][0] == "ssh", f"expected an ssh hop to the VM, got {seen['argv'][0]}"
        assert seen["argv"][-2] == runtime.host()


class TestTheShellToolsAgreeWithThePackage:
    """Three tools, one fact. They disagreed once already — see the HOST defaults."""

    # sa-top dropped out of this list in cassini-03k.3.7 — it became
    # cassini/top.py, so the AST scan below (which walks the whole package)
    # now covers it with a real check instead of a text match.
    @pytest.mark.parametrize("tool", ["salesagent-remote-run"])
    def test_no_shell_tool_treats_the_physical_host_as_the_workload_machine(self, tool):
        """Grep-level, deliberately: these are a python script and a bash script
        that cannot import runtime.py until cassini-03k.3.7 / cassini-03k.1.8.

        Until then a text assertion is the only gate available, and no gate at
        all is how salesagent-remote-run came to be able to run a full heavy
        suite on the bare metal.
        """
        src = (BIN / tool).read_text()
        offenders = [
            line.strip()
            for line in src.splitlines()
            if re.search(r'(nodename|hostname)[^\n]*==?[^\n]*"?example"?', line)
        ]
        assert not offenders, (
            f"{tool} still decides 'am I local' by comparing against the physical host:\n  "
            + "\n  ".join(offenders)
            + f"\nWorkloads live on {VM_HOSTNAME}; matching {HOST_HOSTNAME} makes a "
            "box-native session run test load on the bare-metal kernel."
        )

    @pytest.mark.parametrize("tool", ["salesagent-remote-run"])
    def test_shell_tools_target_the_vm(self, tool):
        """STRENGTHENED, not relaxed.

        This asserted the literal `worker-vm` appeared in the script — which
        was satisfied by a copy of the default sitting beside cassini's own, and
        that copy is the hazard. The script's own header documented the default
        as `controller-host`, the BARE-METAL host, right above a line that said
        otherwise; either could have been the one someone edited.

        The tool asks `cassini host` now, so it cannot name a box at all. That
        is a stronger guarantee than naming the right one: there is one
        definition, and cassini-03k.12's rule is enforced at it.
        """
        src = (BIN / tool).read_text()
        code = "\n".join(ln for ln in src.splitlines() if not ln.strip().startswith("#"))
        assert HOST_HOSTNAME not in code, f"{tool} names the bare-metal host"
        assert "cassini host" in code, f"{tool} must resolve the box through cassini, not name one"


class TestFileTransportFollowsTheWorkloadHost:
    @staticmethod
    def _bare_is_on_box_calls(root: Path = PKG) -> list[str]:
        uses = []
        for mod in modules(root):
            if rel(mod, root) == "runtime.py":
                continue  # legitimately DEFINES both predicates
            tree = ast.parse(mod.read_text())
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                    continue
                if node.func.id != "is_on_box":
                    continue
                src_line = mod.read_text().splitlines()[node.lineno - 1]
                if "geteuid" in src_line:
                    continue  # the su-elevation: the one legitimate caller
                uses.append(f"{rel(mod, root)}:{node.lineno}: {src_line.strip()}")
        return uses

    def test_a_bare_is_on_box_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2). Only the package's own
        runtime.py is exempt, not a fleet module of the same name."""
        source = "def pull():\n    if is_on_box():\n        pass\n"
        root = plant(tmp_path, {"runtime.py": source, "fleet/runtime.py": source, "fleet/archive.py": source})

        assert self._bare_is_on_box_calls(root) == [
            "fleet/archive.py:2: if is_on_box():",
            "fleet/runtime.py:2: if is_on_box():",
        ]

    def test_sync_and_pull_do_not_use_the_bare_is_on_box(self):
        """main.py's rsync branches decide WHERE THE TREE IS, not where I am.

        From the host, taking the local branch mirrors the worktree host-to-host
        and the VM that actually runs the tests never receives it.
        """
        # Scans the WHOLE package, not just main.py. Scoped to one file this
        # would go vacuous the moment the rsync branches move into sync.py:
        # it would pass by finding nothing and silently stop guarding
        # cassini-03k.12 (a P0). A guard that survives its subject moving is
        # the only kind worth having.
        # AST rather than grep: sync.py's docstring explains WHY it asks
        # on_workload_host() instead of is_on_box(), and a text scan flags that
        # explanation as a violation of itself.
        uses = self._bare_is_on_box_calls()
        assert not uses, (
            "these still ask 'am I on the physical host' when they mean "
            "'is the tree/result local':\n  " + "\n  ".join(uses)
        )


class TheSelfReferentialContextClassOfBugIsStructurallyGone:
    """cassini-79hj (a leaked `cassini-worker-vm` -> `ssh://worker-vm`
    context, unreachable from itself) and cassini-7o09 (the prune that fixed
    it trusting `on_workload_host()`'s overridable boolean instead of
    dialing out first) both lived in `_prune_self_referential_context()`,
    which existed only because `docker_env()` wrote a NAMED, PERSISTENT
    docker context to reach the box. The identity roadmap's step 2
    (cassini-i388) deletes that function along with `ensure_context()` and
    the context file it wrote: `docker_env()` now sets `DOCKER_HOST` directly
    and persists nothing, so there is no context left to leak, half-delete,
    or misjudge self-referential — see
    tests/test_runtime_context.py::TestNoDockerContextSubprocessIsEverInvoked
    for the direct proof that no `docker context` subprocess call happens at
    all anymore, on or off the workload host. This class is a marker, not a
    test suite: the two prior classes it replaces (one per bead) are retired
    WITH the code they pinned, per the roadmap's own bead disposition table.
    """


class TheDockerContextProvisioningClassOfBugIsStructurallyGone:
    """cassini-03k.40 (the context did not exist on the one machine that had
    cassini installed) lived in `ensure_context()`, which is deleted along
    with `context_name()` by the identity roadmap's step 2 (cassini-i388).
    There is no context to provision, so there is nothing to fail to
    provision. The naming invariant that test class also carried --
    `REMOTE_TEST_HOST` must reach the intended box, not a fixed name -- is
    carried forward in the new mechanism's own terms by
    `TestDaemonAddressingFollowsTheWorkloadHost::test_the_address_follows_remote_test_host`
    above.
    """
