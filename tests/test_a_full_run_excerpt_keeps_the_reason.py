"""cassini-1k59: a full run's failure excerpt cut the END off a long tail.

`manifest.failure_excerpt` for a full run is the last forty lines of the run's
own log, then bounded to FAILURE_EXCERPT_CHARS. The line bound kept the right
end, but the character bound kept the wrong one: forty long lines were cut
back to their first 2000 characters, so the excerpt lost its last lines.
pytest, and most runners a full run drives, print the reason they stopped
last: pytest's `INTERNALERROR>` traceback ends with the exception that
stopped it, and a failed run ends with its summary line.

cassini-unok found this while fixing the slice excerpt, whose stdout tail
already keeps its end (supervisor.slice_failure_excerpt). The full run now
keeps the end too.

No Docker is involved: a full run's command runs as a local process here,
real pytest on a real project that raises an internal error, and the record
is read back from the manifest supervisor.run() wrote.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from cassini import manifest, supervisor
from tests import capabilities

# The exception the project's conftest raises. pytest prints it as the last
# line of its INTERNALERROR traceback, just before its own `no tests ran`
# summary: the end of the log, which is where a reader looks for why.
_REASON = "RuntimeError: k59 internal boom"


def _project_whose_pytest_stops_with_an_internal_error(root: Path) -> None:
    (root / "tests").mkdir()
    (root / "tests" / "test_one.py").write_text("def test_one():\n    assert True\n")
    (root / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n    raise RuntimeError('k59 internal boom')\n"
    )


def _full_run(workdir: Path, command: list[str]) -> manifest.Manifest:
    supervisor.run(
        observer=capabilities.observer(),
        mutator=capabilities.mutator(),
        run_id="run-1K59",
        wid="sa-1k59",
        base=str(workdir),
        workdir=str(workdir),
        suites=("unit",),
        command=command,
    )
    recorded = manifest.read_unchecked(str(workdir))
    assert recorded is not None, "the supervisor wrote no manifest at all"
    return recorded


def _real_pytest_command() -> list[str]:
    return [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "tests"]


class TestAFullRunsExcerptKeepsTheEndOfItsLog:
    def test_pytests_internal_error_keeps_the_exception_that_stopped_it(self, tmp_path, monkeypatch):
        # Without this, the inner pytest inherits the outer run's xdist and
        # profiling environment and behaves like a worker of it.
        for key in list(os.environ):
            if key.startswith(("PYTEST_", "PROFILE")):
                monkeypatch.delenv(key)
        _project_whose_pytest_stops_with_an_internal_error(tmp_path)

        recorded = _full_run(tmp_path, _real_pytest_command())

        assert recorded.exit_code == 3, f"precondition: pytest stopped with an internal error: {recorded!r}"
        log = (tmp_path / recorded.log_path).read_text() if recorded.log_path else ""
        tail = "\n".join(log.splitlines()[-supervisor.FAILURE_EXCERPT_LINES :]).strip()
        assert len(tail) > supervisor.FAILURE_EXCERPT_CHARS, (
            f"precondition: the log's last {supervisor.FAILURE_EXCERPT_LINES} lines must pass the character "
            f"bound, or this test proves nothing ({len(tail)} chars)"
        )
        assert _REASON in tail and _REASON not in tail[: supervisor.FAILURE_EXCERPT_CHARS], (
            f"precondition: pytest printed its reason at the end of its log, past the character bound: {tail[-300:]!r}"
        )
        assert recorded.failure_excerpt is not None and _REASON in recorded.failure_excerpt, (
            "the full run's record lost the last line of its log, where pytest says why it stopped.\n"
            f"excerpt ends: {(recorded.failure_excerpt or '')[-300:]!r}"
        )
        assert len(recorded.failure_excerpt) <= supervisor.FAILURE_EXCERPT_CHARS, "the excerpt is unbounded"

    def test_a_long_tail_loses_its_start_not_its_end(self, tmp_path):
        """The same rule over a runner that is not pytest: forty long lines,
        the reason on the last. What the bound drops is the oldest output."""
        script = "for i in $(seq 1 60); do printf 'progress %03d %s\\n' $i $(printf 'x%.0s' $(seq 1 90)); done; "
        script += "echo 'FATAL: k59 the reason is the last line' >&2; exit 1"

        recorded = _full_run(tmp_path, ["bash", "-c", script])

        excerpt = recorded.failure_excerpt
        assert excerpt is not None, recorded
        assert excerpt.endswith("FATAL: k59 the reason is the last line"), f"excerpt ends: {excerpt[-200:]!r}"
        assert len(excerpt) <= supervisor.FAILURE_EXCERPT_CHARS, "the excerpt is unbounded"
        assert "progress 021 " not in excerpt, "the excerpt kept output older than its last forty lines"

    def test_a_short_tail_is_kept_whole(self, tmp_path):
        """Non-vacuity: under the bound, nothing is cut and nothing is marked cut."""
        recorded = _full_run(tmp_path, ["bash", "-c", "echo 'compose up failed: no such image' >&2; exit 1"])

        excerpt = recorded.failure_excerpt
        assert excerpt is not None and excerpt.endswith("compose up failed: no such image"), recorded
        assert "…" not in excerpt, f"an excerpt under the bound was marked as cut: {excerpt!r}"
