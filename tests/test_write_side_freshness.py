"""Re-run the write-side capture against a live daemon, and fail when reality moves.

The other half of cassini-qay.1's acceptance ("every captured command has a
freshness test that re-records against a live daemon and diffs"), for the
write side. test_write_side_queries.py's replay compares the argv cassini
issues today with the recorded argv -- it notices the code moving away from
the recording, never Docker moving underneath it. This is that second check
(cassini-qay.8.1 closed the write side; this closes cassini-qay.1 on top of
it). A file-age check that once stood beside the replay was deleted by
cassini-5zqh: a recording is stale when what it answers changes, not when a
checkout's timestamps say so.

## Why this asserts SHAPE, not bytes — same reasoning as the read side

A fresh recording's ids, timestamps and container hashes are new every run.
Only whether each driver still gets a real, non-empty result is comparable
across two different recordings — which is exactly the property a broken
`--format`/`--filter` would break first: a template that errors on some
containers, or a filter that stops matching, does not usually crash outright,
it quietly returns FEWER calls or an empty one. That is what a dropped driver
or a zero-call driver would mean here.

## Why this is the FULL record_write_side(), unlike the read side's lighter probe

The read side's `live` fixture creates two containers directly, because
POLL_CMD is one bash string safe to run against any daemon. The write side
drives real lifecycle functions, several of them destructive — the whole
reason record_write_side() already runs inside its own throwaway isolated
daemon (tests/capture.py's own module docstring). Reusing it here rather than
building a second, lighter mechanism keeps ONE definition of "how the write
side gets recorded" — a second one that drifted from the first would be
exactly this epic's own disease, aimed at itself.

Marked slow/capture: this spins up a real dind container and a real image
build, unlike the read side's two-alpine-container probe.
"""

from __future__ import annotations

import json
import tempfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests import capture

pytestmark = pytest.mark.capture


def _daemon_available() -> bool:
    return bool(capture.daemon_name())


requires_daemon = pytest.mark.skipif(not _daemon_available(), reason="no local Docker daemon")


@pytest.fixture(scope="module")
def fresh() -> Iterator[dict]:
    """One real recording, shared by every test below.

    record_write_side() is expensive — a real isolated dind daemon plus a
    real image build, unlike the read side's two-alpine-container probe — so
    this runs it ONCE per test session rather than once per assertion.
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = capture.record_write_side(out_dir=Path(tmp))
        yield json.loads(path.read_text())


@requires_daemon
def test_every_committed_driver_still_gets_a_real_result(fresh: dict) -> None:
    """The committed fixture's own drivers, re-issued live, none silently empty.

    Not a byte-diff (ids/timestamps/build hashes are new every run) — a
    presence-and-count check, which is the property a broken --format or
    --filter breaks: not a crash, a quietly SMALLER result.
    """
    committed = json.loads((capture.DATA / capture.WRITE_SIDE).read_text())
    committed_drivers = {c["driver"] for c in committed["calls"]}
    fresh_counts = Counter(c["driver"] for c in fresh["calls"])

    missing = sorted(committed_drivers - set(fresh_counts))
    assert not missing, (
        f"drivers present in the committed fixture but silent in a fresh live recording: {missing}. "
        "A driver that issues zero calls today is indistinguishable from one whose query stopped "
        "matching anything — re-record with `python tests/capture.py --write-side` and inspect why."
    )
    zeroed = sorted(name for name, n in fresh_counts.items() if n == 0)
    assert not zeroed, f"drivers that issued zero calls in a fresh recording: {zeroed}"
