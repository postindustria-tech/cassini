"""STRUCTURAL GUARD for cassini-i9ec's disease, run in reverse.

cassini-i9ec's own bug was a hermetic test (tests/test_poll_census.py, its
own fake `docker` on tmp_path/PATH, no real daemon ever reached) blanket-
marked `capture` by association -- excluding it from every executor's own
fast-gate done-bar for a cost it never actually paid. The fix split the
marker: `fakedocker` for genuinely hermetic tests (runs BY DEFAULT, same
philosophy pyproject.toml states for capture/tui), `dind` for tests that
genuinely need the shared real daemon (stays excluded).

That split only stays honest in one direction if nothing polices the OTHER:
a future test marked `fakedocker` that actually reaches for a real, shared
daemon fixture would silently smuggle a slow/flaky/shared-resource test into
`make quality-fast` -- the exact opposite mistake, with the same root cause
(a marker chosen by association/convenience rather than by what the test
genuinely does). This guard catches THAT direction: no file carrying
`pytest.mark.fakedocker` may also reference a known real-daemon-fixture name.

Text scan, not AST: the disease is an IMPORT/NAME reference (`worlds.`,
`probe_daemon`, `capture.build_world`, ...), which a plain substring/regex
search finds directly -- there is no call-site SHAPE to walk the way
test_guards_bounded_docker_wait.py's AST guard needs for its kwarg check.
"""

from __future__ import annotations

import re
from pathlib import Path

TESTS = Path(__file__).resolve().parent

# Names that mean "this file reaches for a real, shared Docker daemon" --
# the same heuristic cassini-i9ec's own trace-similar/codebase-scan atoms
# used by hand to clear the other 9 blanket-capture files. Kept in sync with
# that investigation's own vocabulary on purpose: a name added there without
# being added here would make this guard blind to the exact shape it exists
# to catch.
_REAL_DAEMON_INDICATORS = re.compile(
    r"\bprobe_daemon\b|\bworlds\.|capture\._isolated_daemon|capture\.build_world|"
    r"\brequires_daemon\b|\bdaemon_name\(\)"
)

_FAKEDOCKER_MARK = re.compile(r"pytest\.mark\.fakedocker\b")


_THIS_FILE = Path(__file__).name


def _fakedocker_files() -> list[Path]:
    # Excludes itself: this file's own docstring/meta-test probe strings NAME
    # "pytest.mark.fakedocker" and the real-daemon indicators in prose/text,
    # not as a live pytestmark -- the same self-exclusion
    # test_guards_anonymous_volume_reclaim.py's own scan uses, for the same
    # reason (a guard that flags its own explanatory text is unfixable).
    return [p for p in sorted(TESTS.glob("*.py")) if p.name != _THIS_FILE and _FAKEDOCKER_MARK.search(p.read_text())]


def test_no_fakedocker_file_reaches_for_a_real_daemon_fixture():
    offenders = {}
    for path in _fakedocker_files():
        hits = _REAL_DAEMON_INDICATORS.findall(path.read_text())
        if hits:
            offenders[path.name] = hits
    assert not offenders, (
        f"{offenders} carry pytest.mark.fakedocker (runs in make quality-fast, every worktree, in "
        "parallel) AND reference a real-daemon fixture -- either this test genuinely needs the "
        "shared daemon (mark it 'dind' instead) or the reference is a leftover that should go."
    )


def test_at_least_one_file_actually_uses_the_marker():
    """Guards the guard above: a fix that renamed the regex to match nothing
    would pass the assertion above by finding zero files, not by finding
    zero offenders among real ones."""
    assert _fakedocker_files(), "no file in tests/ carries pytest.mark.fakedocker -- cassini-i9ec's own fix regressed"


class TestTheGuardWouldCatchAFutureMisclassification:
    """Meta-tests -- positive and negative. Text-based, not regex-over-a-call-
    site-shape, so there is no AST-slip case to pin the way an AST guard
    would need; the regex IS the whole check, exercised directly."""

    def test_positive_a_fakedocker_file_naming_worlds_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("pytestmark = pytest.mark.fakedocker\ndef test_x(): worlds.SOMETHING\n")
        assert _REAL_DAEMON_INDICATORS.search(probe.read_text())

    def test_positive_a_fakedocker_file_naming_probe_daemon_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("pytestmark = pytest.mark.fakedocker\ndef test_x(probe_daemon): pass\n")
        assert _REAL_DAEMON_INDICATORS.search(probe.read_text())

    def test_negative_a_fakedocker_file_with_no_real_daemon_reference_is_clean(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("pytestmark = pytest.mark.fakedocker\ndef test_x(tmp_path): pass\n")
        assert not _REAL_DAEMON_INDICATORS.search(probe.read_text())

    def test_negative_an_unrelated_word_containing_daemon_is_not_caught(self, tmp_path):
        """Would-be-missed in the other direction: a plain English use of the
        word 'daemon' (no call, no fixture name) must not false-positive."""
        probe = tmp_path / "probe.py"
        probe.write_text('pytestmark = pytest.mark.fakedocker\n"""talks about a daemon in prose"""\n')
        assert not _REAL_DAEMON_INDICATORS.search(probe.read_text())
