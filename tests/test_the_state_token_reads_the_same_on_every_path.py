"""cassini-evjt: `state  : ` carried a DIFFERENT case depending on which
branch of reconcile() printed it -- `RUNNING` and `UNKNOWN` upper, `finished`
lower -- so the obvious scripted wait never terminated:

    until cassini status <id> 2>&1 | grep -qE "state  : (FINISHED|DONE)"; ...

A loop written against the RUNNING spelling cannot match the terminal state,
which is spelled the other way. In one working session eight such pollers were
written and six hung; the two that also matched a lowercase `finished` were the
two that worked. The failure is invisible, because a poller that never matches
presents as "the run is still going".

The cause was not a typo but a missing derivation: `ReconcileState` (main.py)
is lowercase and its own docstring promises "Lowercase throughout, so a
consumer never needs a second casing rule for the terminal state", while all
six prose sites hand-typed their own literal instead of rendering the enum
member the SAME branch was about to put on the returned `ReconcileReport`.
`ReconcileReport`'s docstring already calls every note() line "a RENDERING of
this record's own fields"; these six were not.

So this file does not pin six spellings, which would drift again the same way.
It pins the INVARIANT: whatever `state  : ` prints, the token up to the first
comma or em dash is exactly `report.state.value` -- the same string `cassini
status --json` puts in `.state`. Uppercase cannot come back without the
returned record changing too, and the vocabulary stays closed at
running|finished|unknown on every path, including the three that report
UNKNOWN.
"""

from __future__ import annotations

import re

import pytest

from cassini import main, manifest
from tests import capabilities

STATE_LINE = re.compile(r"state\s+: (?P<rest>.*)")


def _tokens(err: str) -> list[str]:
    """Every `state  : ` line's leading token -- what a grepping poller keys
    on. Split on the two decorations that legitimately follow it: the
    `, exit=N` clause and the ` — <cause>` clause."""
    out = []
    for line in err.splitlines():
        found = STATE_LINE.search(line)
        if found:
            out.append(re.split(r",| — ", found.group("rest"), maxsplit=1)[0].strip())
    return out


class _Manifest:
    """The minimal record reconcile()'s finished branch reads. Same shape as
    test_main_pure.py's own `_manifest` helper, which drives these branches
    with the identical monkeypatched-transport substitution."""

    def __init__(self, exit_code: int = 0) -> None:
        self.exit_code = exit_code
        self.worktree = "wt"
        self.branch = "br"
        self.run_id = "run-X"


@pytest.fixture
def reconciled(monkeypatch, capsys):
    """Drive reconcile() to one state and hand back (report, stderr prose).

    Substitutes at the SAME seams test_main_pure.py's
    TestStatusReadsTheDaemonAndTheManifest does -- liveness, the unchecked
    manifest read, and the pull/summarize pair -- so no network or daemon is
    involved and each branch is reached by the fact that decides it, not by
    stubbing the branch itself."""

    def drive(*, live=False, manifest_=None, verified=None, requested_run_id=None):
        if isinstance(live, BaseException):
            exc = live

            def is_live(*a, **k):
                raise exc

            monkeypatch.setattr(main.state, "is_live", is_live)
        else:
            monkeypatch.setattr(main.state, "is_live", lambda *a, **k: live)
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: manifest_)
        if verified is not None:

            def verify(*a, **k):
                raise verified

            monkeypatch.setattr(main, "remote_manifest_verified", verify)
        monkeypatch.setattr(main.results, "pull_reports", lambda *a, **k: main.results.PullResult(True, True))
        monkeypatch.setattr(main.results, "summarize", lambda root, **kw: [])
        report = main.reconcile(
            capabilities.observer(), "sa-evjt", "/srv/sa-runs/sa-evjt", requested_run_id=requested_run_id
        )
        return report, capsys.readouterr().err

    return drive


def _cases(reconciled):
    """Every path that prints a state token, named by what produces it."""
    return {
        "a live run": lambda: reconciled(live=True),
        "a finished run": lambda: reconciled(live=False, manifest_=_Manifest(exit_code=1)),
        "an unreachable daemon": lambda: reconciled(live=OSError("daemon unreachable")),
        "no run for this id": lambda: reconciled(live=False, manifest_=None),
        "someone else's manifest": lambda: reconciled(
            live=False,
            manifest_=_Manifest(),
            verified=manifest.ManifestRunMismatch("run-OTHER", "run-X"),
            requested_run_id="run-X",
        ),
        "an unreadable manifest": lambda: reconciled(
            live=False,
            manifest_=_Manifest(),
            verified=manifest.ManifestMissing("nothing to check"),
            requested_run_id="run-X",
        ),
    }


class TestTheProseTokenIsTheRecordsOwnState:
    def test_every_path_prints_the_records_own_state_value(self, reconciled):
        """The derivation, stated as a test: the prose token IS
        `report.state.value`, so prose and `--json` cannot diverge."""
        for name, drive in _cases(reconciled).items():
            report, err = drive()
            tokens = _tokens(err)
            assert tokens, f"{name}: no `state  : ` line was printed at all:\n{err}"
            assert tokens == [report.state.value], (
                f"{name}: the prose token(s) {tokens} are not the record's own state "
                f"{report.state.value!r} -- a scripted poller reading the prose and one "
                f"reading `--json .state` would disagree (cassini-evjt):\n{err}"
            )

    def test_the_token_vocabulary_is_closed_and_lowercase(self, reconciled):
        """The bug's own symptom: `RUNNING`/`UNKNOWN` upper beside `finished`
        lower. A poller matching one casing rule must match them all."""
        vocabulary = {s.value for s in main.ReconcileState}
        assert vocabulary == {v.lower() for v in vocabulary}
        for name, drive in _cases(reconciled).items():
            _report, err = drive()
            for token in _tokens(err):
                assert token in vocabulary, (
                    f"{name}: `state  : {token}` is outside the closed vocabulary "
                    f"{sorted(vocabulary)}, so a poller cannot enumerate what to wait for:\n{err}"
                )
                assert token == token.lower(), (
                    f"{name}: `state  : {token}` is not lowercase -- this is the exact drift that "
                    f"hung six of eight agent-written pollers (cassini-evjt):\n{err}"
                )

    def test_no_uppercase_spelling_survives_anywhere_in_the_line(self, reconciled):
        """Non-vacuity for the two spellings actually observed in the
        incident: neither may appear on a state line in any form."""
        for name, drive in _cases(reconciled).items():
            _report, err = drive()
            for line in err.splitlines():
                if STATE_LINE.search(line):
                    assert "RUNNING" not in line and "UNKNOWN" not in line, (
                        f"{name}: the uppercase spelling is back on a state line:\n{line}"
                    )

    def test_a_run_that_is_not_there_still_names_a_state(self, reconciled):
        """The one branch that printed no token at all: `state  : no run found
        for this id` returned `ReconcileState.UNKNOWN` while the prose named no
        state, so a poller enumerating the vocabulary saw a line it could not
        classify."""
        report, err = reconciled(live=False, manifest_=None)
        assert report.state is main.ReconcileState.UNKNOWN
        assert "state  : unknown — no run found for this id" in err, err
