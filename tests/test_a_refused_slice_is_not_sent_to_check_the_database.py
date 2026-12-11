"""cassini-81ah: the supervisor told a reader to check DATABASE_URL for a slice
pytest had refused.

WHAT WAS OBSERVED (cassini-unok's box check, worker-vm, run fdd812b0,
2026-11-23). A slice whose three test paths arrived as ONE argument exited 4:
pytest's usage error, `ERROR: file or directory not found: <the paths>`. The
record kept that line (cassini-unok), and the supervisor's own verdict line
still ended

    ... 100% skipped is RED by design. Check DATABASE_URL and the slice env.

The database had nothing to do with it. pytest stopped before collecting
anything, said why, and the hint sent the reader the other way.

WHERE THE HINT IS RIGHT, and why it exists: a slice whose tests all skipped
THEMSELVES because DATABASE_URL was unset (salesagent's conftest_db.py calls
pytest.skip() then) exits 0 having graded nothing, the false green
`lifecycle.slice_result_is_trustworthy()` closes. Tests were collected and
none ran; a missing or unreachable database is the measured cause of that
shape.

THE RULE: the hint names the database only where a database failure is
plausible, a slice that collected tests and ran none. A slice pytest stopped
before grading (exit 2-5) points at pytest's own reason instead, which the
record already carries. Any other slice that graded nothing (no report at
all, nothing collected) gets the verdict with no guess at a cause.

No Docker is involved. The verdict line is a pure function of the slice's
counts and exit code (logic tests), and the behavioural tests drive the real
supervisor.run() with real pytest as the slice, on the argv cassini builds,
the same seam tests/test_a_slice_pytest_refused_says_why.py uses.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cassini import lifecycle, supervisor
from tests import capabilities
from tests.test_a_slice_pytest_refused_says_why import _real_pytest, _scenario

WID = "sa-81ah"
RUN_ID = "81ah0000feedface"

_HINT = "DATABASE_URL"

# The refusals that reach the slice verdict line: pytest's junit report holds
# no graded test for them (measured: a usage error writes an empty testsuite
# or no report at all, and no tests collected an empty one). An interrupted
# collection (2) and an internal error (3) write a report that counts the
# error as a graded test, so the verdict line is never printed for them; the
# logic tests below still cover their exit codes.
REFUSED_UNGRADED = ["joined-paths", "unknown-option", "nothing-collected"]

_SKIPS_WITHOUT_A_DATABASE = (
    "import os\n"
    "import pytest\n"
    "\n"
    "pytestmark = pytest.mark.skipif(not os.environ.get('DATABASE_URL'), reason='DATABASE_URL is unset')\n"
    "\n"
    "def test_one():\n"
    "    assert True\n"
    "\n"
    "def test_two():\n"
    "    assert True\n"
)


def _all_skipped_scenario(root: Path) -> list[str]:
    """The shape the hint exists for: tests that skip themselves without a
    database, run without one."""
    unit = root / "tests" / "unit"
    unit.mkdir(parents=True)
    (unit / "test_needs_db.py").write_text(_SKIPS_WITHOUT_A_DATABASE)
    return ["tests/unit/test_needs_db.py"]


def _verdict_line(out: str) -> str:
    lines = [ln for ln in out.splitlines() if "refusing to report success" in ln and "slice collected" in ln]
    assert len(lines) == 1, f"expected exactly one slice verdict line in the supervisor's output:\n{out}"
    return lines[0]


@pytest.fixture
def a_slice(monkeypatch, tmp_path):
    """One slice through the real supervisor.run(), the slice being real
    pytest on the real argv. Returns the supervisor's own verdict line and
    pytest's exit code."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    workdir = tmp_path / "box" / "run"
    workdir.mkdir(parents=True)

    def drive(args: list[str], *, capsys) -> tuple[str, int]:
        exits: list[int] = []

        def real_pytest_as_the_slice(*_caps, **kw):
            done = _real_pytest(workdir, args, run_id=RUN_ID)
            exits.append(done.returncode)
            stopped = lifecycle.pytest_stopped_before_grading(done.returncode)
            return lifecycle.SliceExit(
                returncode=done.returncode,
                oom_killed=False,
                stdout=done.stdout if stopped else None,
                stderr=done.stderr if stopped else None,
            )

        monkeypatch.setattr(supervisor.slices, "run_slice_supervised", real_pytest_as_the_slice)
        capsys.readouterr()
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id=RUN_ID,
            wid=WID,
            base=str(tmp_path),
            workdir=str(workdir),
            suites=("unit",),
            command=lifecycle.slice_command(suite="unit", pytest_args=args),
            slice_suite="unit",
            needs_db=False,
        )
        return _verdict_line(capsys.readouterr().out), exits[0]

    return drive, workdir


class TestASlicePytestRefusedIsNotSentToTheDatabase:
    @pytest.mark.parametrize("name", REFUSED_UNGRADED)
    def test_no_database_hint_when_pytest_said_why_it_stopped(self, a_slice, capsys, name):
        drive, workdir = a_slice
        args, _phrase = _scenario(workdir, name)

        line, rc = drive(args, capsys=capsys)

        assert lifecycle.pytest_stopped_before_grading(rc), f"precondition: pytest stopped before grading: {rc}"
        assert _HINT not in line, (
            f"{name}: pytest exited {rc} and said why, and the verdict blamed the database:\n{line}"
        )
        assert f"exit {rc}" in line and "pytest" in line, (
            f"{name}: the verdict does not point at pytest's own reason for stopping:\n{line}"
        )

    def test_the_hint_stays_for_tests_that_skipped_without_a_database(self, a_slice, capsys):
        """Non-vacuity, and the case the hint was written for."""
        drive, workdir = a_slice

        line, rc = drive(_all_skipped_scenario(workdir), capsys=capsys)

        assert rc == 0, f"precondition: an all-skipped pytest run exits 0: {rc}"
        assert _HINT in line, f"tests that skip without a database lost the database hint:\n{line}"


class TestTheVerdictLine:
    """The decision itself, over the values supervisor.run() hands it."""

    @pytest.mark.parametrize("rc", [2, 3, 4, 5])
    def test_a_stop_before_grading_names_pytest_not_the_database(self, rc):
        line = supervisor.untrustworthy_slice_verdict(collected=0, executed=0, exit_code=rc)

        assert _HINT not in line, line
        assert f"exit {rc}" in line, line

    def test_collected_and_none_ran_names_the_database(self):
        line = supervisor.untrustworthy_slice_verdict(collected=24, executed=0, exit_code=0)

        assert _HINT in line, line
        assert "collected 24" in line and "executed 0" in line, line

    @pytest.mark.parametrize("rc", [0, 1, 137])
    def test_nothing_collected_and_no_refusal_guesses_no_cause(self, rc):
        """No report at all (pytest killed before writing one), or nothing
        collected: neither is evidence about the database."""
        line = supervisor.untrustworthy_slice_verdict(collected=0, executed=0, exit_code=rc)

        assert _HINT not in line, line
        assert "refusing to report success" in line, line
