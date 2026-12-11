"""STRUCTURAL GUARD for cassini-afyh's disease: an unbounded `_cli(...,
stream=True)` call -- a client-side wait with no timeout, on a container that
can structurally never resolve (cassini-fmm's tls-gw3/proxy.adcp.test shape:
a replica health-checking a dependency whose own container is already gone).

`lifecycle.follow_supervisor` used to stream `docker logs -f <cid>` with no
bound at all, so an operator's `cassini follow` (and bin/salesagent-remote-
run's --nodetach / ATTACH paths) hung exactly as long as the box did -- 19 and
30+ minutes in the reports that split this bug out of cassini-fmm.

The disease is one exact kwarg shape (SYNTACTIC, per cassini-afyh's own
codebase-scan notes), not a re-implemented rule under different names, so an
AST match on the call site is the right tool -- there is nothing semantic to
chase.

Every `_cli(..., stream=True, ...)` call site outside the ALLOWLIST below
must carry an explicit `timeout=` keyword. `_cli` is daemon.py's private argv
entry point and the only one left: cassini-ry7g.1 moved docker's argv behind
that module's Observer/Mutator, and cassini-ry7g.5 deleted
`runtime.docker_cli`, the name this guard matched before. The allowlist holds today's
one deliberate exception -- a BOX-SIDE foreground work-holder, not a
client-side wait, and bounding it would mean killing the box's own work
container rather than merely giving up on watching it (a materially different,
riskier fix, flagged as a follow-up in cassini-afyh's trace-similar notes, not
taken here).

Allowlist may only SHRINK. A new entry is a decision, not a convenience: it
must say WHY an indefinite wait is safe there, here and at the call site.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, rel

# (filename, lineno) -> reason. A stale entry (naming a line that no longer
# offends) is caught by test_the_allowlist_only_shrinks below.
ALLOWLIST: dict[tuple[str, int], str] = {
    ("daemon.py", 1627): (
        "Mutator.run_slice(), run_slice_supervised's foreground work-holder -- "
        "'must not return until the work is done' (its own docstring). A "
        "BOX-SIDE slot holder, "
        "not a client-side wait: bounding it means killing the box's own work "
        "container on timeout, not just giving up on watching it. Deferred, "
        "not fixed, by cassini-afyh -- see its trace-similar notes. Line number "
        "shifted from 976 by cassini-dche's one added import in lifecycle.py, "
        "then to 990 by cassini-ksd2's comment on the run-scoped --junitxml "
        "name in the argv just above it, then to 991 by cassini-c5h1's one "
        "added `from typing import NamedTuple` import at the top of the file, "
        "then to 1102 by cassini-78ep's DEFAULT_STACK_MEM_GB constant, "
        "InsufficientBoxMemory exception and measured_available_gb helper "
        "above it, then to 1135 by cassini-s9p9's SliceExit NamedTuple and the "
        "try/finally inspect-then-rm wrapping this call, then to 1179 by "
        "cassini-fcfa's SliceExit TTL fields, reaped_at_ttl() helper and the "
        "kept slice_labels above it, then to 1219 by cassini-unok's SliceExit "
        "stdout/stderr fields, pytest_stopped_before_grading() and "
        "slice_logs_args() above it, then to 1188 by cassini-ry7g.1 moving "
        "the image and sidecar argv above it into cassini/daemon.py, then "
        "MOVED to daemon.py:688 when cassini-ry7g.1 put the slice's own "
        "`docker run` behind Mutator.run_slice() -- the same call, followed "
        "into the capability, not a new one, then to daemon.py:852 by "
        "cassini-ry7g.1's private reference classes and the answer types "
        "above it -- the same call again, then to daemon.py:881 by "
        "cassini-ry7g.1's Observer methods for a supervisor's output and exit "
        "above it, then to daemon.py:1198 by cassini-ry7g.1's ownership "
        "lookups, reaper listings, SupervisorSpec and run_supervisor() above "
        "it, then to daemon.py:1199 by cassini-ry7g.6's shlex import for the "
        "box-side build's command, then to daemon.py:1221 by cassini-ry7g.6's "
        "Observer.poll(), its POLL_SPLIT export and the imports its script "
        "needs above it -- the "
        "same call again, then to daemon.py:1288 by cassini-2i57.44's "
        "SupervisorRefused above it and run_supervisor()'s handler for a "
        "refused create -- the same call again, then to daemon.py:1316 by "
        "cassini-rmo4.2's OwnedNetwork.created, Observer.start_time() and "
        "SliceSpec.cidfile above it and the --cidfile word in this call's "
        "own argv -- the same call again, then to daemon.py:1340 by "
        "cassini-ud13's SupervisorSpec.settings, _cli(extra_env=) and "
        "SliceSpec.forwarded above it and the bare `-e NAME` words in this "
        "call's own argv -- the same call again, then to daemon.py:1507 by "
        "cassini-t5mr's framed log transport above it -- the same call again."
    ),
}


# daemon.py's private argv entry point, the only one left (cassini-ry7g.5).
RAW_ENTRY_POINTS = frozenset({"_cli"})


def _unbounded_stream_calls(path: Path) -> list[int]:
    """Line numbers of raw-entry-point calls with `stream=True` and no
    `timeout=` keyword, in `path`."""
    out: list[int] = []
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
        if name not in RAW_ENTRY_POINTS:
            continue
        kw = {k.arg: k.value for k in node.keywords if k.arg}
        stream = kw.get("stream")
        is_stream_true = isinstance(stream, ast.Constant) and stream.value is True
        if is_stream_true and "timeout" not in kw:
            out.append(node.lineno)
    return out


def test_every_unbounded_stream_call_is_allowlisted_with_a_reason():
    offenders: dict[str, list[int]] = {}
    for path in modules():
        unexplained = [ln for ln in _unbounded_stream_calls(path) if (rel(path), ln) not in ALLOWLIST]
        if unexplained:
            offenders[rel(path)] = unexplained
    assert offenders == {}, (
        f"{offenders} call _cli(stream=True, ...) with no timeout= and no ALLOWLIST entry "
        "here -- an unbounded client-side wait, cassini-afyh's disease. Either add timeout= at "
        "the call site, or add an ALLOWLIST entry here explaining why an indefinite wait is safe."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry documents debt already repaid -- the same ratchet
    tests/test_import_boundaries.py's ALLOWLIST enforces."""
    for filename, lineno in ALLOWLIST:
        assert lineno in _unbounded_stream_calls(PKG / filename), (
            f"{filename}:{lineno} is allowlisted but no longer offends -- remove the stale entry."
        )


class TestTheGuardWouldCatchANewUnboundedCall:
    """Meta-tests -- positive and negative. AST-based, not regex, so there is
    no regex-slip case to pin (non-regex guards need only these two)."""

    def test_positive_a_new_unbounded_stream_call_is_caught(self, tmp_path):
        """The call shape inside cassini/daemon.py, where the argv lives."""
        probe = tmp_path / "probe.py"
        probe.write_text("_cli(['logs', '-f', cid], stream=True, check=False)\n")
        assert _unbounded_stream_calls(probe) == [1]

    def test_negative_a_bounded_stream_call_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("_cli(['logs', '-f', cid], stream=True, check=False, timeout=30)\n")
        assert _unbounded_stream_calls(probe) == []

    def test_negative_a_non_streaming_call_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("_cli(['ps', '-q'], check=False)\n")
        assert _unbounded_stream_calls(probe) == []
