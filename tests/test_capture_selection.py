"""Red tests for the capture infrastructure of cassini-qay.1.

Every Docker byte these tests assert over comes from `tests/data/qay1_raw_poll.txt`,
which is the verbatim stdout a real daemon (docker-desktop, Docker 29.4.0) produced
for `state.POLL_CMD` over a world containing two purpose-built `qaytest-*`
containers plus the 68 ambient ones. Nothing in it was typed by a human, which is
the whole point of the task: a selection bug has to be caught against bytes that
can disagree with the author.

The behaviours pinned here are the three a naive implementation gets wrong:
selection that is per-artefact (a `field0 in built_ids` rule deletes the entire
`---STATS---` section, because stats emits 64-char ids while the built set is
12-char), log-block boundaries resolved EXACTLY as `state._parse_logs` resolves
them (so capture and parser cannot disagree about a forged `==<id>` line), and the
`count=` integer surviving verbatim rather than being rewritten to match the rows
that were kept.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

import pytest
from _pytest.outcomes import Skipped

from cassini import state
from tests import capture

DATA = Path(__file__).parent / "data"
RECORDING = DATA / "qay1_raw_poll.txt"
RECORDED_IDS = json.loads((DATA / "qay1_raw_poll.ids.json").read_text())

# Measured in cassini-qay.1's notes: the bare local daemon answers with this
# name, the workload box answers `cassini-vm`.
LOCAL_DAEMON_NAME = "docker-desktop"


def recording() -> str:
    """The raw daemon reply, as recorded. Never mutated by a test."""
    return RECORDING.read_text()


def built_ids(*roles: str) -> set[str]:
    """The 12-char ids the recorder's world builder produced, by role.

    A builder rather than inline literals: the ids are facts `docker inspect`
    emitted at record time, not values a test may choose.
    """
    return {RECORDED_IDS[role] for role in roles}


def section(payload: str, start: str, end: str | None) -> str:
    """One artefact of the poll reply, split the way `state._parse` splits it."""
    _, _, rest = payload.partition(start)
    if end is None:
        return rest
    return rest.partition(end)[0]


def inspect_rows(payload: str) -> list[list[str]]:
    body = section(payload, "---\n", "---STATS---")
    return [line.split("\t") for line in body.splitlines() if line.count("\t") >= 4]


def health_values(payload: str) -> list[str]:
    """Field 5 of every inspect row — real values, not invented ones."""
    return [row[5] for row in inspect_rows(payload) if len(row) > 5]


def test_select_keeps_stats_rows_by_prefix_and_preserves_the_64_char_id() -> None:
    """`---STATS---` is selected on field0[:12], and stays 64-char on disk.

    The naive rule (`field0 in built_ids`) matches nothing here and silently
    deletes the section that exists to prove the stats/inspect join works.
    """
    raw = recording()
    ids = built_ids("built", "not_built")

    kept = capture.select(raw, ids)
    stats = section(kept, "---STATS---", "---LOGS---")
    rows = [line for line in stats.splitlines() if line.strip()]

    assert rows, "selection deleted the whole ---STATS--- section"
    assert {row.split("\t")[0][:12] for row in rows} == ids
    assert len(rows) == len(ids), "ambient containers' stats rows were not dropped"
    for row in rows:
        assert len(row.split("\t")[0]) == 64, f"id was normalised to {row.split(chr(9))[0]!r}"
        assert row in raw, "row is not a verbatim slice of the recording"

    # And the join the section exists to protect still lands.
    assert set(state._parse_stats(stats)) == ids


def test_select_resolves_log_block_boundaries_exactly_like_the_parser() -> None:
    """`---LOGS---` selection keeps `==<id>` plus its contiguous run, drops others.

    The recording contains a forged header: the built container printed the line
    `==0123456789ab`, which `docker logs --timestamps` emitted with a timestamp
    prefix — so `state._parse_logs` (cassini/state.py:307, `line.startswith("==")`)
    treats it as BODY, not as a boundary. A capture that hunts for `==<12hex>`
    anywhere in a line disagrees with the parser, splits there, and drops the
    tail of a real container's output. Equality against the parser's own view of
    the raw recording is what forbids that.
    """
    raw = recording()
    ids = built_ids("built")

    kept = capture.select(raw, ids)
    kept_logs = section(kept, "---LOGS---", None)
    parsed = state._parse_logs(kept_logs)
    raw_parsed = state._parse_logs(section(raw, "---LOGS---", None))

    assert parsed == {cid: body for cid, body in raw_parsed.items() if cid in ids}
    assert set(parsed) == ids, "a whole block of a non-built id survived, or the built one was lost"

    body = "\n".join(parsed[RECORDED_IDS["built"]])
    forged = RECORDED_IDS["forged_header_id"]
    assert f"=={forged}" in body, "the forged header line was treated as a boundary"
    assert forged not in parsed, "the forged header became a block of its own"
    assert "forged-body-line" in body, "the run after the forged header was truncated"

    assert f"=={RECORDED_IDS['built']}" in kept_logs.splitlines()
    assert RECORDED_IDS["not_built"] not in kept_logs


def test_select_never_rewrites_the_daemon_count(capsys: pytest.CaptureFixture[str]) -> None:
    """`count=` is the daemon's own number; selection must not synthesise a new one.

    Keeping it verbatim is what leaves `state._parse`'s "parsed N of M" warning
    (cassini/state.py:277) live over the committed capture — free coverage a
    rewrite would destroy.
    """
    raw = recording()
    ids = built_ids("built", "not_built")

    kept = capture.select(raw, ids)

    assert kept.splitlines()[0] == raw.splitlines()[0]
    claimed = int(raw.splitlines()[0].removeprefix("count="))
    assert len(inspect_rows(kept)) < claimed, "the recording no longer exercises the drop warning"

    state.runs_from(kept)
    assert f"of {claimed} containers" in capsys.readouterr().err


@pytest.mark.parametrize("resolved", ["cassini-vm", "worker-vm", "default", ""])
def test_recorder_refuses_a_daemon_that_is_not_the_local_one(resolved: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Layer (c): the guard is daemon IDENTITY, and it FAILS — it never skips.

    The env is deliberately made to look safe (CASSINI_LOCAL=1, no DOCKER_*),
    so a guard that inspects environment variables passes and this test still
    catches it: only the resolved `docker info --format '{{.Name}}'` answer
    decides. The name is injected, so no box has to be reachable.
    """
    monkeypatch.setenv("CASSINI_LOCAL", "1")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)

    def resolve() -> str:
        return resolved

    with pytest.raises(BaseException) as excinfo:  # noqa: B017 - the TYPE is the assertion
        capture.require_local_daemon(resolve=resolve)

    assert not isinstance(excinfo.value, Skipped), "the refusal degraded into a skip"
    assert isinstance(excinfo.value, Exception)
    assert resolved in str(excinfo.value) or "daemon" in str(excinfo.value).lower()


def test_recorder_proceeds_only_for_the_local_daemon_name() -> None:
    capture.require_local_daemon(resolve=lambda: LOCAL_DAEMON_NAME)


def test_unknown_member_of_a_closed_domain_fails_rather_than_being_ignored() -> None:
    """Shape assertions are blind to a value whose MEANING moved (review finding M3)."""
    assert capture.HEALTH_DOMAIN == frozenset({"", "healthy", "unhealthy", "starting"})

    observed: Iterable[str] = health_values(recording())
    capture.check_closed_domain("health", observed, capture.HEALTH_DOMAIN)

    with pytest.raises(Exception) as excinfo:
        capture.check_closed_domain("health", [*observed, "degraded"], capture.HEALTH_DOMAIN)
    assert "degraded" in str(excinfo.value)
    assert "health" in str(excinfo.value)
