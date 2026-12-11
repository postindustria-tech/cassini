"""STRUCTURAL GUARD for cassini-9rx5.24's disease: a recurring job that
appends to a long-lived log with no bound on its size.

scripts/fleet-cron.sh's three lines appended to fleet-reconcile.log every
two minutes and to fleet-bake.log every hour, and nothing trimmed either
log: an operator had to. Each line now runs a bound clause on its log
before its tick appends (`$(bounded "$log")` in the script, which renders
`{ [ ! -f LOG ] || [ $(wc -c < LOG) -le BOUND ] || mv -f LOG LOG.1 || true; }`).
tests/test_fleet_cron_script.py proves the clause's behavior under the real
script; this guard keeps a new cron line, in that script or in any other
cron the repository installs, from appending to a log without one.

The disease is one shape (SYNTACTIC, per cassini-9rx5.24's codebase-scan
notes): a cron schedule, then a `>>` append. So a line scan over the files
that carry cron lines is the right tool: every line holding a cron schedule
(five time fields, or an @-word) and a `>> TARGET` must bound that same
TARGET, in either the script's form or the rendered one, or carry an
ALLOWLIST entry. A bound on another log does not count.

Allowlist may only SHRINK. A new entry is a decision, not a convenience: it
must say WHY the log's growth is bounded some other way.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Where the repository keeps what it installs as cron lines or runs on a
# schedule: shell scripts, and the cloud-init that writes a server's
# /etc/cron.d. Every file below these roots with one of these suffixes.
SOURCES = ("scripts", "bin", "cassini", "docs")
SUFFIXES = (".sh", ".yaml", ".yml")

# (file, append target) -> why its growth is bounded without the clause.
ALLOWLIST: dict[tuple[str, str], str] = {
    ("cassini/fleet/cloud-init.yaml", "/home/sacirunner/cassini-reap.log"): (
        "a fleet server's reap cron, every 15 minutes: a reap writes a few lines, so the log grows by tens of KiB a "
        "day even on a server min_idle_servers keeps for weeks, and it goes with the server's disk "
        "(cassini-9rx5.24's codebase-scan row 4)"
    ),
}

# A cron schedule: five time fields, or one of cron's @-words.
_FIELD = r"[\d*][\d*/,-]*"
_SCHEDULE = re.compile(
    rf"(?:^|[\s\"'=])(?:{_FIELD}\s+){{4}}{_FIELD}\s+\S"
    r"|(?:^|[\s\"'=])@(?:reboot|yearly|annually|monthly|weekly|daily|midnight|hourly)\s+\S"
)
_APPEND = re.compile(r">>\s*\"?([^\s;\"'|&)]+)")


def _bounds(line: str, target: str) -> bool:
    """Whether `line` bounds `target` before appending to it: the script's
    `$(bounded "TARGET")`, or the clause it renders."""
    return f'$(bounded "{target}")' in line or f"[ $(wc -c < {target}) -le " in line


def unbounded(text: str) -> list[tuple[int, str]]:
    """(line number, append target) of each cron line in `text` that appends
    to a target it does not bound."""
    found = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not _SCHEDULE.search(line):
            continue
        found += [(number, target) for target in _APPEND.findall(line) if not _bounds(line, target)]
    return found


def _sources() -> list[Path]:
    return sorted(p for root in SOURCES for p in (ROOT / root).rglob("*") if p.is_file() and p.suffix in SUFFIXES)


def _offences() -> dict[tuple[str, str], list[int]]:
    found: dict[tuple[str, str], list[int]] = {}
    for path in _sources():
        for number, target in unbounded(path.read_text()):
            found.setdefault((path.relative_to(ROOT).as_posix(), target), []).append(number)
    return found


def test_every_cron_line_bounds_the_log_it_appends_to_or_is_allowlisted_with_a_reason():
    offenders = {key: lines for key, lines in _offences().items() if key not in ALLOWLIST}
    assert offenders == {}, (
        f"{offenders}: a cron line appends to a log it never bounds, cassini-9rx5.24's disease. Run the "
        "script's bounded clause on that log before the append (scripts/fleet-cron.sh), or add an ALLOWLIST "
        "entry here saying why its growth is bounded some other way."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry documents debt already repaid."""
    offences = _offences()
    stale = [key for key in ALLOWLIST if key not in offences]
    assert stale == [], f"{stale} no longer offend: remove them from ALLOWLIST"


def test_the_scan_reads_the_cron_script_and_the_servers_cloud_init():
    """The guard proves nothing about files it never opens."""
    names = {p.relative_to(ROOT).as_posix() for p in _sources()}
    assert {"scripts/fleet-cron.sh", "cassini/fleet/cloud-init.yaml"} <= names


# --- meta-tests: the scan itself ---------------------------------------------------------------


def test_a_cron_line_appending_to_a_log_it_never_bounds_is_found():
    """Positive: a literal /etc/cron.d line, and the script's own form
    without its clause (the three lines before cassini-9rx5.24)."""
    text = (
        "*/15 * * * * root /usr/bin/thing >> /var/log/thing.log 2>&1\n"
        'line="*/2 * * * * mkdir -p $state && { echo tick; } >> $log 2>&1 $MARKER"\n'
    )
    assert unbounded(text) == [(1, "/var/log/thing.log"), (2, "$log")]


def test_a_cron_line_that_bounds_its_log_first_passes_in_either_form():
    """Negative: the script's `$(bounded "$log")`, and the clause it renders
    into the crontab."""
    text = (
        'line="*/2 * * * * mkdir -p $state && $(bounded "$log") && { echo tick; } >> $log 2>&1 $MARKER"\n'
        "7 * * * * mkdir -p /s && { [ ! -f /s/b.log ] || [ $(wc -c < /s/b.log) -le 10485760 ] || "
        "mv -f /s/b.log /s/b.log.1 || true; } && { echo tick; } >> /s/b.log 2>&1 # cassini-fleet-rebake\n"
    )
    assert unbounded(text) == []


def test_a_bound_on_another_log_does_not_count():
    """Regex-slip: the clause is there, but for a different log than the
    line appends to, as a copied line edited halfway would have it."""
    text = 'hourly="7 * * * * mkdir -p $state && $(bounded "$log") && { echo tick; } >> $bake_log 2>&1"\n'
    assert unbounded(text) == [(1, "$bake_log")]


def test_an_at_word_schedule_and_an_append_without_a_space_are_found():
    """Regex-slip: cron's @-words have no five fields, and `>>file` needs no
    space; neither slips the scan. A line with no schedule is no cron line."""
    text = "@daily /usr/bin/thing >>/var/log/thing.log\necho done >> /tmp/x.log\n"
    assert unbounded(text) == [(1, "/var/log/thing.log")]
