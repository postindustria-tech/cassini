"""cassini-5e24: sync.py's general rsync transport must not trust a resolved
REMOTE_TEST_HOST verbatim -- the same "corroborate a pointer with what
actually answers" precondition `push_box_copy()` already applies to its own
raw rsync call, extended to `_transport()` itself (the function
`rsync_push()`/`rsync_pull()` share, e.g. `results.pull_reports()`, the
call site `cassini status` reaches).

## The incident this guards against a SECOND time

The first attempt at this bug (ae8db75, reverted as e7a9417) gated this exact
function with a hardcoded hostname comparison
(`runtime.WORKLOAD_HOSTNAME == "cassini-vm"`, asked directly over ssh). That
broke production within the hour: `REMOTE_TEST_HOST=worker-a-vm cassini
status` refused, because `worker-a-vm` legitimately answers as itself, not
`cassini-vm` -- the user runs multiple, arbitrarily-named workload VMs on
purpose, and no static name (or allowlist, or toml config of "known VM
names") can keep up with that.

The correct signal is structural, not nominal: `runtime.verified_daemon()`
already proves -- for ANY `REMOTE_TEST_HOST` value, with zero hardcoded
names -- that the daemon answering over the ssh-pinned transport is genuinely
rootless and agrees with the CLI transport. A rootful daemon is evidence of
landing on the wrong (bare-metal) machine; a hostname string is not, and
breaks for every legitimately-differently-named VM.

Two tests below prove both halves:

* `TestLegitimateArbitraryVMIsNeverRefused` -- the literal regression test for
  tonight's incident. Parametrized over TWO differently-named, both-legitimate
  hosts (not just `worker-a-vm` alone) so a fix that merely swaps one hardcoded
  name for another cannot pass it by accident (hard constraint 3 of this
  ticket's own instructions: prove the fix generalizes, not just one hostname).
  This test ALREADY passes against e7a9417 (today's HEAD) -- there is no guard
  there at all yet -- but it is the one a WRONG fix (a hostname allowlist/
  comparison, exactly ae8db75's shape) fails immediately. It must keep passing
  through the real fix below.

* `TestPhysicalHostImposterIsStillRefused` -- the ORIGINAL cassini-5e24 threat
  (no validation at all): a REMOTE_TEST_HOST that resolves, via ssh, to a
  daemon `verified_daemon()` itself refuses (the structural signature of a
  ProxyJump landing on bare metal instead of the intended guest) must still
  block the transport. This one IS the reproduction: it fails against e7a9417
  (today's HEAD, no guard at all -- `_transport()` never calls
  `verified_daemon()`, so nothing refuses anything) and must pass once
  `_transport()` gains the guard.
"""

from __future__ import annotations

import pytest

from cassini import runtime, sync


def _reset_daemon_cache():
    runtime._VERIFIED_DAEMON = None


@pytest.fixture(autouse=True)
def _isolated_cache():
    _reset_daemon_cache()
    yield
    _reset_daemon_cache()


class TestLegitimateArbitraryVMIsNeverRefused:
    """cassini-5e24 regression: an arbitrary, legitimately-differently-named
    workload VM must never be refused by hostname alone -- only a
    `verified_daemon()` refusal (a real identity mismatch) may block it."""

    @pytest.mark.parametrize(
        "resolved_host",
        ["worker-a-vm", "some-other-operators-box-42"],
        ids=["worker-a-vm (tonight's incident)", "an arbitrary second name"],
    )
    def test_push_transport_is_built_when_the_daemon_verifies(self, monkeypatch, resolved_host):
        monkeypatch.setattr(runtime, "on_workload_host", lambda: False)
        monkeypatch.setattr(runtime, "host", lambda: resolved_host)
        monkeypatch.setattr(
            runtime,
            "verified_daemon",
            lambda: runtime.VerifiedDaemon(name="whatever-the-box-calls-itself", rootless=True, endpoint="stub"),
        )

        argv = sync._transport("local/", "remote/", push=True)

        assert argv == ["-e", sync._RSYNC_SSH, "local/", f"{resolved_host}:remote/"], (
            f"a legitimately different REMOTE_TEST_HOST ({resolved_host!r}) must still build a real "
            "rsync transport once verified_daemon() itself accepts it -- refusing by hostname alone is "
            "exactly tonight's incident (cassini-5e24, ae8db75)"
        )

    @pytest.mark.parametrize("resolved_host", ["worker-a-vm", "some-other-operators-box-42"])
    def test_pull_transport_is_built_when_the_daemon_verifies(self, monkeypatch, resolved_host):
        monkeypatch.setattr(runtime, "on_workload_host", lambda: False)
        monkeypatch.setattr(runtime, "host", lambda: resolved_host)
        monkeypatch.setattr(
            runtime,
            "verified_daemon",
            lambda: runtime.VerifiedDaemon(name="whatever-the-box-calls-itself", rootless=True, endpoint="stub"),
        )

        argv = sync._transport("local/", "remote/", push=False)

        assert argv == ["-e", sync._RSYNC_SSH, f"{resolved_host}:remote/", "local/"]


class TestPhysicalHostImposterIsStillRefused:
    """The ORIGINAL cassini-5e24 threat: no validation at all lets a
    poisoned/ProxyJumped REMOTE_TEST_HOST reach a daemon verified_daemon()
    itself would refuse (a rootful daemon -- the structural signature of
    landing on bare metal instead of the intended guest). This must still
    block the rsync transport from ever being constructed."""

    def test_a_daemon_refusal_blocks_the_transport(self, monkeypatch):
        monkeypatch.setattr(runtime, "on_workload_host", lambda: False)
        monkeypatch.setattr(runtime, "host", lambda: "controller-host")

        def _refuse():
            raise runtime.DaemonRefused(
                "refusing to proceed: the two transports named DIFFERENT daemons, or the daemon that "
                "answered is not rootless"
            )

        monkeypatch.setattr(runtime, "verified_daemon", _refuse)

        with pytest.raises(runtime.DaemonRefused):
            sync._transport("local/", "remote/", push=True)

    def test_pull_is_also_blocked(self, monkeypatch):
        monkeypatch.setattr(runtime, "on_workload_host", lambda: False)
        monkeypatch.setattr(runtime, "host", lambda: "controller-host")

        def _refuse():
            raise runtime.DaemonRefused("rootful daemon answered -- not the intended guest")

        monkeypatch.setattr(runtime, "verified_daemon", _refuse)

        with pytest.raises(runtime.DaemonRefused):
            sync._transport("local/", "remote/", push=False)


class TestOnWorkloadHostNeverConsultsTheDaemon:
    """The local branch (`on_workload_host()`) is a pre-existing, unrelated
    self-identity check (cassini-5e24's own hard constraint: do not touch it)
    -- it must stay cheap and never pay a verified_daemon() round trip, since
    there is no ssh hop to guard on that branch at all."""

    def test_local_transport_never_calls_verified_daemon(self, monkeypatch):
        monkeypatch.setattr(runtime, "on_workload_host", lambda: True)

        def _fail_if_called():
            raise AssertionError("verified_daemon() must not be consulted on the local (on_workload_host) branch")

        monkeypatch.setattr(runtime, "verified_daemon", _fail_if_called)

        argv = sync._transport("local/", "remote/", push=True)

        assert argv == ["local/", "remote/"]
