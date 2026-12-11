"""push_box_copy() must route through the same workload-host detection
`rsync_push`/`rsync_pull` already use, not re-derive its own remote target.

cassini-e5hy: `push_box_copy()` built its rsync destination as
`f"{runtime.host()}:~/cassini/"` unconditionally, never consulting
`on_workload_host()`/`_transport()`. On the workload host itself that still
addresses `host()` (worker-vm) over ssh -- an ssh round trip to the machine
the process is already running on -- instead of the local path `_transport()`
would give every other rsync caller in this module.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from cassini import runtime, sync

# cassini-98u1: push_box_copy()'s root now resolves via srccache (a real git
# fetch) rather than __file__ -- pointed at this real, local checkout instead,
# to stay offline while this file's own subject (the rsync destination) is
# unaffected by which valid root is used.
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _stub_run_remote(cmd: str, *, check: bool = True, **kw) -> subprocess.CompletedProcess:
    """Stand in for runtime.run_remote's post-push reinstall step.

    push_box_copy() shells `uv tool install --reinstall --editable ...` after
    a successful rsync; on the workload host that resolves to a real local
    `bash -c` invocation. This test's subject is the rsync argv, not that
    reinstall, so it is stubbed out rather than left to actually execute.
    """
    return subprocess.CompletedProcess(["bash", "-c", cmd], 0, "", "")


class TestPushBoxCopyFollowsTheWorkloadHost:
    def test_on_the_workload_host_the_rsync_target_is_local(self, monkeypatch, tmp_path):
        """The bug itself: on_workload_host()==True must not still address
        `host():~/cassini/` over ssh -- that is a round trip to itself."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert runtime.on_workload_host() is True, "test setup: CASSINI_LOCAL=1 must force the local branch"

        # Never let the stamp-file skip short-circuit the rsync this test exists
        # to inspect.
        monkeypatch.setattr(sync, "_box_stamp_path", lambda: str(tmp_path / "box-fingerprint"))
        monkeypatch.setattr(sync, "source_fingerprint", lambda root=None: "deadbeef")
        monkeypatch.setattr(sync.srccache, "resolved_source_root", lambda: str(_REPO_ROOT))
        monkeypatch.setattr(runtime, "_run_remote", _stub_run_remote)

        calls: list[list[str]] = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(sync.subprocess, "run", fake_run)

        sync.push_box_copy()

        assert calls, "push_box_copy() never invoked rsync -- the stamp skip fired unexpectedly"
        argv = calls[0]
        assert argv[0] == "rsync"
        dest = argv[-1]
        assert ":" not in dest, (
            f"on the workload host the rsync destination must be a local path, not {dest!r} -- "
            "this addresses the box over ssh even though we ARE the box"
        )

    def test_off_the_workload_host_the_rsync_target_is_still_addressed_remotely(self, monkeypatch, tmp_path):
        """The other half: the fix must not flip this into a no-op everywhere."""
        monkeypatch.setenv("CASSINI_LOCAL", "0")
        assert runtime.on_workload_host() is False

        monkeypatch.setattr(sync, "_box_stamp_path", lambda: str(tmp_path / "box-fingerprint"))
        monkeypatch.setattr(sync, "source_fingerprint", lambda root=None: "deadbeef")
        monkeypatch.setattr(sync.srccache, "resolved_source_root", lambda: str(_REPO_ROOT))
        monkeypatch.setattr(runtime, "_run_remote", _stub_run_remote)

        calls: list[list[str]] = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(sync.subprocess, "run", fake_run)

        sync.push_box_copy()

        assert calls, "push_box_copy() never invoked rsync -- the stamp skip fired unexpectedly"
        argv = calls[0]
        assert argv[0] == "rsync"
        dest = argv[-1]
        assert dest.startswith(f"{runtime.host()}:"), (
            f"off the workload host the rsync destination must still address {runtime.host()}, got {dest!r}"
        )
