"""The suite's answer must not depend on the order pytest happened to pick.

There are no LLM calls here and nothing probabilistic in the domain: every
input is a file on disk or a container we started ourselves. So any run-to-run
disagreement is state WE left lying around, not a property of the system under
test.

Two knobs redraw "which test ran earlier in this OS process" on every single
invocation -- `pytest-randomly` (order) and `-n auto --dist loadscope` (which
module lands in which of N workers). That makes process-global mutable state a
coin flip, and a gate over a coin flip certifies a draw rather than the tree.
That is exactly how cassini-5qh reached main underneath a pre-commit hook that
runs the entire suite: the hook was green, the tree was not.

This test is deterministic by construction -- it drives the REAL poisoning
tests and the REAL victim, in one process, in a forced order, with
randomisation switched off. No synthetic fixture stands in for either side.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Measured, not guessed: these six tests exercise `cassini reap`, which resolves
# the box's daemon socket over a real SSH probe and gets back worker-vm's
# ROOTLESS path, /run/user/1003/docker.sock.
POISONER = "tests/test_main_pure.py::TestTheReapCommandExists"

# ...and this class asserts the supervisor bind-mounts /var/run/docker.sock,
# which is what the rootful default resolves to. Nothing connects the two files
# except one lru_cache living in the process both share.
VICTIM = "tests/test_supervisor.py::TestItCanCreateTheRunsOwnContainers"


def _run_nested(*selectors: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:randomly", "-q", "--no-header", *selectors],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )


class TestOneTestCannotDecideAnothersAnswer:
    def test_resolving_the_daemon_socket_does_not_poison_a_later_test(self):
        """The whole bug in one assertion.

        Run alone, VICTIM passes. Run after POISONER in the same process, it
        fails -- with no code change in between, and with monkeypatch having
        dutifully restored every environment variable it touched. monkeypatch
        cannot restore an lru_cache, which is the point.
        """
        proc = _run_nested(POISONER, VICTIM)
        assert proc.returncode == 0, (
            f"a test that resolved the daemon socket changed a later test's answer:\n{proc.stdout}\n{proc.stderr}"
        )

    def test_the_victim_passes_on_its_own(self):
        """Guards the guard.

        Without this, the test above could go green because VICTIM broke
        outright rather than because the leak was closed.
        """
        proc = _run_nested(VICTIM)
        assert proc.returncode == 0, (
            f"the victim no longer passes in isolation, so the leak test proves nothing:\n{proc.stdout}\n{proc.stderr}"
        )
