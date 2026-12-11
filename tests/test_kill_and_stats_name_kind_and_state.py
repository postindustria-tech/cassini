"""cassini-7950 -- a cleanup summary and a stats row must never leave "slice or
full run?" and "alive or corpse?" to be inferred.

The reported misread: a worktree -> N-runs-killed table counted a `cassini test`
slice and a full `cassini run` as two indistinguishable "runs", so it read as two
16-container compose stacks racing for one worktree when only one ever existed
(the other entry had no /srv/sa-runs directory at all -- slice-only, confirmed
from the surviving supervisor logs).

Two surfaces, one rule:

  `cassini kill`   every entry it names carries the kind it was and the state it
                   was IN when the kill found it -- "was running" and "was
                   exited" are different findings, and a kill that removed a
                   corpse is not a kill that stopped a run.

  `cassini stats`  every live row carries a KIND cell, unconditionally. The STATE
  /`top`          cell names the kind only on its last branch: a run that is
                   PROVISIONING, FAILED, IDLE or unhealthy returns earlier and
                   used to say nothing about slice-vs-run at all -- which is
                   exactly the population a cleanup table is built from.

A kind that cannot be established renders "?", never a defaulted FULL: a
fabricated kind is the same class of claim this bead is filed against.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from cassini import kill, labels, lifecycle, main, model, state, top
from cassini.model import DaemonTime, Observation, RunState


def _daemon_at(iso: str) -> DaemonTime:
    return DaemonTime(info={"SystemTime": iso})


def _obs(
    *,
    role: str,
    running: bool = True,
    kind: str | None = None,
    service: str = "",
    finished: str = "",
) -> Observation:
    lbl: dict[str, str] = {"cassini.owner": "cassini", "cassini.role": role, "cassini.wid": "sa-aaa"}
    if kind is not None:
        lbl["cassini.kind"] = kind
    if service:
        lbl["com.docker.compose.service"] = service
    state: dict[str, object] = {
        "Running": running,
        "StartedAt": "2026-09-02T12:00:00.000000000Z",
        "ExitCode": 0,
    }
    if finished:
        state["FinishedAt"] = finished
    return Observation({"State": state, "Config": {"Labels": lbl}})


def _run(*obs: Observation) -> RunState:
    return RunState(observed_at=_daemon_at("2026-09-02T12:05:00.000000000Z"), containers=tuple(obs))


def _no_runs():
    return model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=0,
        observed_at=_daemon_at("2026-09-02T12:05:00.000000000Z"),
        runs={},
    )


class TestOneRendererAnswersWhatKindThisIs:
    """The FULL/SLICE mapping was spelled out by hand in two places in top.py
    (_phase_cell's STATE text and history_table's KIND cell). Two copies of one
    mapping is how the live table and the history table come to disagree about
    what a row means."""

    def test_a_full_run_renders_full(self):
        assert top.kind_label(labels.Kind.RUN) == "FULL"

    def test_a_slice_renders_slice(self):
        assert top.kind_label(labels.Kind.TEST) == "SLICE"

    def test_an_unknown_kind_renders_a_question_mark_never_a_default(self):
        """The whole point. A row whose kind cassini could not read must say so,
        because a defaulted FULL is the fabricated fact this bead reports."""
        assert top.kind_label(None) == "?"

    def test_the_unknown_rendering_is_the_callers_choice(self):
        """history_table's KIND column has always used '-' for unknown, matching
        its sibling columns; _phase_cell has always used '?'. One renderer,
        either sentinel -- not two renderers."""
        assert top.kind_label(None, unknown="-") == "-"


class TestEveryLiveRowNamesItsKind:
    """`_phase_cell` reaches its FULL/SLICE text only on the final branch.
    PROVISIONING, FAILED, IDLE and unhealthy_required all return before it, so
    for those runs the whole row was silent about slice-vs-full-run."""

    def test_the_live_columns_include_kind(self):
        assert "KIND" in top.LIVE_COLUMNS

    def test_kind_sits_beside_branch_as_it_does_in_the_history_table(self):
        """One module, two tables, one column order. history_table is
        RUN/WORKTREE/BRANCH/KIND/... and the live view must not invert it."""
        cols = list(top.LIVE_COLUMNS)
        assert cols.index("KIND") == cols.index("BRANCH") + 1
        assert cols.index("KIND") < cols.index("STATE")

    def test_a_finished_slice_still_names_its_kind(self):
        """Phase.IDLE with nothing running: 'finished (residue)'. This is
        precisely the population a cleanup table enumerates, and it is where the
        slice/run conflation happened."""
        runs = {"sa-aaa:r1": _run(_obs(role="slice", running=False, kind="test"))}
        ordered, _hidden = top.rows(runs, show_all=True)
        assert [r["KIND"] for r in ordered] == ["SLICE"], ordered

    def test_a_failed_full_run_still_names_its_kind(self):
        runs = {"sa-aaa:r1": _run(_obs(role="supervisor", running=False, kind="run"))}
        ordered, _hidden = top.rows(runs, show_all=True)
        assert [r["KIND"] for r in ordered] == ["FULL"], ordered

    def test_a_row_with_no_readable_kind_says_so_rather_than_guessing(self):
        runs = {"sa-aaa:r1": _run(_obs(role="supervisor", running=False))}
        ordered, _hidden = top.rows(runs, show_all=True)
        assert [r["KIND"] for r in ordered] == ["?"], ordered


class TestTheKillSummaryNamesKindAndState:
    """`killed supervisor <ids> for <wid>` named neither. Two entries under one
    worktree read as two of the same thing; a supervisor that had already exited
    read as a run this kill stopped."""

    def _member(self, cid: str, *, workdir: str, running: bool) -> model.Member:
        return model.Member(
            id=cid,
            reach=model.Reach.LABEL,
            running=running,
            run_id="r1",
            workdir=workdir,
            role=labels.Role.SUPERVISOR,
        )

    def _kill_finds(self, monkeypatch, *members: model.Member) -> None:
        """The kill's own record of what it found (cassini-zz1l): `members` as
        `kill_supervisor` read them from the lookup it already makes, before the
        removal. `cassini kill` used to take a second attribution query of its
        own for these labels; the record carries them now."""
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _no_runs())
        monkeypatch.setattr(
            kill,
            "kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(
                supervisors=tuple(m.id for m in members), members=members
            ),
        )

    def test_a_killed_full_run_is_named_as_a_full_run_that_was_running(self, monkeypatch):
        self._kill_finds(monkeypatch, self._member("abc123", workdir="/srv/sa-runs/sa-abc", running=True))
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        assert result.exit_code == 0, result.output
        out = result.output.lower()
        assert "abc123" in out
        assert "full" in out, f"a killed FULL run was not named as one: {result.output!r}"
        assert "was running" in out, f"a live run and a corpse read identically: {result.output!r}"

    def test_a_killed_slice_is_named_as_a_slice_that_was_already_exited(self, monkeypatch):
        """The reported misread, exactly: the second entry under the worktree was
        a slice whose work had already stopped -- not a second full-run stack."""
        self._kill_finds(monkeypatch, self._member("def456", workdir="/srv/sa-tests/sa-abc", running=False))
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        assert result.exit_code == 0, result.output
        out = result.output.lower()
        assert "slice" in out, f"a killed SLICE was not named as one: {result.output!r}"
        assert "was exited" in out, f"a corpse was reported as a run this kill stopped: {result.output!r}"
        assert "full" not in out, f"a slice was reported as a full run: {result.output!r}"

    def test_two_entries_of_different_kinds_are_told_apart(self, monkeypatch):
        """The whole bead in one assertion: one worktree, two killed
        supervisors, and the summary must not present them as two of a kind."""
        self._kill_finds(
            monkeypatch,
            self._member("abc123", workdir="/srv/sa-runs/sa-abc", running=True),
            self._member("def456", workdir="/srv/sa-tests/sa-abc", running=False),
        )
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        assert result.exit_code == 0, result.output
        # The detail lines, found by id rather than by indentation: `note()`
        # prefixes every line with its own `[sa]` tag, so "the line about
        # abc123" is the one naming abc123 and NOT the summary naming both.
        detail = {}
        for cid in ("abc123", "def456"):
            named = [ln for ln in result.output.splitlines() if cid in ln and "killed supervisor" not in ln]
            assert named, f"no per-entry detail line for {cid}: {result.output!r}"
            detail[cid] = named[0]
        assert "FULL" in detail["abc123"] and "was running" in detail["abc123"], detail
        assert "SLICE" in detail["def456"] and "was exited" in detail["def456"], detail

    def test_an_unreadable_kind_renders_a_question_mark_and_the_kill_still_succeeds(self, monkeypatch):
        self._kill_finds(monkeypatch, self._member("abc123", workdir="/somewhere/else", running=False))
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        assert result.exit_code == 0, result.output
        assert "?" in result.output, result.output

    def test_the_summary_takes_no_attribution_query_of_its_own(self, monkeypatch):
        """The labels are a display concern; the kill is the job. `cassini kill`
        used to take a second attribution query before the kill just to label
        its summary, and had to swallow that query's failure so it could not
        abort the removal. The kill's record carries the labels now
        (cassini-zz1l), so the command makes no such query at all: a daemon that
        would refuse one cannot cost the caller anything."""
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _no_runs())

        def _refuse(wid, **k):
            raise lifecycle.DaemonRefused("handshake refused")

        monkeypatch.setattr(state, "containers_for", _refuse)
        monkeypatch.setattr(
            kill,
            "kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(supervisors=("abc123",)),
        )
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        assert result.exit_code == 0, result.output
        assert "abc123" in result.output


class TestASparedStackNamesWhatItSpared:
    """`--force overrides` is advice about a thing the operator has not been
    told the kind of. A spared SLICE and a spared FULL run are different
    decisions."""

    def test_the_conflict_line_names_the_kind_it_spared(self, monkeypatch):
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _no_runs())
        conflict = model.Member(
            id="zzz999",
            reach=model.Reach.LABEL,
            running=True,
            run_id="r2",
            workdir="/srv/sa-tests/sa-abc",
            role=labels.Role.SLICE,
        )
        monkeypatch.setattr(
            kill,
            "kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(
                supervisors=("abc123",), conflicts=(conflict,)
            ),
        )
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        spared = [ln for ln in result.output.splitlines() if "spared" in ln.lower()]
        assert spared, result.output
        assert "SLICE" in spared[0], f"a spared slice was not named as one: {spared[0]!r}"


@pytest.mark.parametrize("kind", [labels.Kind.RUN, labels.Kind.TEST])
def test_the_history_table_and_the_live_table_agree_about_the_word(kind):
    """Two tables in one module rendered this mapping from two hand-written
    copies of the same dict. They agree today; the point is that they now
    CANNOT disagree, because there is one renderer."""
    finished = _obs(
        role="supervisor",
        running=False,
        kind=kind.value,
        finished="2026-09-02T12:04:00.000000000Z",
    )
    runs = {"sa-aaa:r1": _run(finished)}
    ordered, _hidden = top.rows(runs, show_all=True)
    table = top.history_table(runs, width=None)
    live_word = ordered[0]["KIND"]
    assert live_word == top.kind_label(kind)
    assert live_word in "".join(str(c) for col in table.columns for c in col.cells)
