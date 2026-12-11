"""Guard: no `: "${VAR:=default}"` default-setting line survives in bin/*
scripts that hand off to a child process.

cassini-i04: bash's `:` "${VAR:=x}"` form sets a LOCAL, non-exported shell
variable — invisible to any child process (`cassini start-run`, in this
case), which reads its environment via `os.environ` and never sees it. It
regressed silently once already (commit d3c4f54 deleted the old base64-pack
mechanism, which read vars via `${!v:-}` indirect expansion and COULD see
non-exported locals; `: "${VAR:=x}"` was correct for THAT mechanism and
went inert the moment it was replaced), caught only by a manual live report
five tuning vars deep. The fix is `export VAR="${VAR:-default}"`. This guard
is the structural counter-measure: it fails loudly if the bare `:` form
ever reappears in a script that hands variables to a child process, rather
than waiting for another live report.
"""

from __future__ import annotations

import re
from pathlib import Path

_BIN = Path(__file__).resolve().parent.parent / "bin"

# The disease: `:` (a no-op) followed by "${VAR:=default}" — sets a default
# WITHOUT exporting it. `export VAR="${VAR:-default}"` (the fix) does not
# match this pattern at all, since it starts with `export`, not `:`.
_UNEXPORTED_DEFAULT = re.compile(r'(?m)^\s*:\s+"\$\{[A-Z_]+:=')


def _matches(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if _UNEXPORTED_DEFAULT.match(line)]


def test_no_bin_script_sets_an_unexported_default() -> None:
    violations: dict[str, list[str]] = {}
    for script in sorted(_BIN.iterdir()):
        if not script.is_file():
            continue
        found = _matches(script.read_text(encoding="utf-8", errors="ignore"))
        if found:
            violations[script.name] = found
    assert not violations, (
        f"unexported bash default(s) found — these silently never reach a child process: {violations}"
    )


def test_the_guard_actually_catches_the_pattern_it_exists_for() -> None:
    """Regex-slip meta-test: prove the pattern positively matches the exact
    buggy form this ticket fixed, and does NOT match the fixed form — a
    guard that always finds zero because its regex is subtly wrong is worse
    than no guard, since it looks like protection."""
    buggy = ': "${PYTEST_XDIST_AUTO_NUM_WORKERS:=16}"\n'
    fixed = 'export PYTEST_XDIST_AUTO_NUM_WORKERS="${PYTEST_XDIST_AUTO_NUM_WORKERS:-16}"\n'
    assert _matches(buggy), "the guard's own regex failed to catch the exact pattern it exists for"
    assert not _matches(fixed), "the guard's own regex flagged the FIXED (export) form as if it were still buggy"
