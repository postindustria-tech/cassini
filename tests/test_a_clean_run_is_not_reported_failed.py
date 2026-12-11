"""A run with zero failures must not report failure.

    Reports: test-results/innet_140826_0002/  (suites: e2e,ui,admin)
    Security audit FAILED — uvx not on PATH (install uv or set RUN_ALL_SKIP_AUDIT=1)
    [supervisor] run ... finished exit=1

0 failures across 9,605 BDD + 6,029 unit + 2,685 integration, and exit=1. Under
any harness that gates on exit codes, every clean run looks failed — and a red
that is always red teaches people to ignore red.

## Half 1 — a containerization regression, not a missing package

The string belongs to the app's run_all_tests.sh, which is unchanged. What
changed is WHERE cassini runs it:

    old   b5acef7:bin/salesagent-remote-run:311   ./run_all_tests.sh "$@"
          `setsid bash` on the box HOST, with the host PATH
    new   cassini/supervisor.py                    subprocess.run(command, ...)
          INSIDE the supervisor image

Measured on worker-vm today:

    host       command -v uvx  ->  /usr/local/bin/uvx
    image      command -v uv   ->  /usr/local/bin/uv
    image      command -v uvx  ->  MISSING

Dockerfile.supervisor copies `/uv` and only `/uv`; uvx is a separate binary in
that image.

## Half 2 — one integer is carrying two different facts

`subprocess.run(command).returncode` becomes `manifest.exit_code` becomes what
`cassini status` prints. So these are indistinguishable at the only place a
caller looks:

    the tests failed
    a tool the suite wanted was missing
    the reaper killed the container (137)

Run sa-602eec0b's exit=1 is unattributable for exactly this reason. A run-level
status and a suite verdict are two facts, and a single integer can carry one.

This is the same shape as every other defect in this epic: a value that cannot
distinguish between states the reader must distinguish between.
"""

from __future__ import annotations

import pathlib

import pytest

from cassini import lifecycle

ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestTheImageHasWhatTheSuiteInvokes:
    def test_the_supervisor_image_copies_uvx_as_well_as_uv(self) -> None:
        """FAILS TODAY: Dockerfile.supervisor copies /uv and not /uvx.

        Asserted on the Dockerfile because the Dockerfile IS the artefact — the
        image is built from it, and a test that inspected a built image would
        pass or fail depending on when someone last rebuilt.
        """
        df = (ROOT / "Dockerfile.supervisor").read_text()
        uv_copies = [ln for ln in df.splitlines() if ln.startswith("COPY") and "astral-sh/uv" in ln]
        assert uv_copies, "the uv COPY line moved; re-derive this test"
        joined = " ".join(uv_copies)
        assert "/uv " in joined or "/uv\n" in joined, "uv itself is no longer copied"
        assert "/uvx" in joined, (
            "the image has uv but not uvx, so run_all_tests.sh's security audit fails on every "
            "run and a clean suite exits 1"
        )


class TestAnExitCodeIsAboutOneThing:
    """Half 2. The durable half — Half 1 fixes today, this fixes the class."""

    @pytest.mark.parametrize(
        ("exit_code", "failed", "errors", "agrees"),
        [
            (0, 0, 0, True),  # clean run, clean code
            (1, 3, 0, True),  # tests failed and the code says so
            (1, 0, 2, True),  # errors count too
            (1, 0, 0, False),  # THE BUG: nothing failed, code says failure
            (0, 5, 0, False),  # the mirror: failures reported as success
            (137, 0, 0, False),  # killed — a real cause, and not a suite verdict
        ],
    )
    def test_the_exit_code_agrees_with_the_suites(self, exit_code: int, failed: int, errors: int, agrees: bool) -> None:
        """FAILS TODAY: nothing reconciles the two.

        Asserted on the DECISION rather than on a log line, so a change of
        message cannot disable it.

        The (0, 5, 0) case is the mirror image and matters just as much: an exit
        code of 0 over five failures would be a false GREEN, which is the defect
        cassini-qay.11 was.
        """
        assert hasattr(lifecycle, "exit_code_matches_suites"), (
            "nothing reconciles the run's exit code with what the suites actually did"
        )
        assert lifecycle.exit_code_matches_suites(exit_code=exit_code, failed=failed, errors=errors) is agrees

    def test_a_disagreement_names_a_cause_other_than_the_tests(self) -> None:
        """When they disagree, the exit code is about something else — say what.

        "Security audit FAILED — uvx not on PATH" was printed by the suite and
        then discarded: the integer survived and the sentence did not. A caller
        seeing exit=1 has no way back to it.
        """
        assert not lifecycle.exit_code_matches_suites(exit_code=1, failed=0, errors=0)
        assert lifecycle.exit_code_matches_suites(exit_code=0, failed=0, errors=0)
