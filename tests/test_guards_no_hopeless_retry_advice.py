"""Structural guard for cassini-fca5.

`cassini kill`'s `still_live=True` branch used to print "Check `cassini
status <wid>` and retry." -- terminal advice telling the operator to repeat
the EXACT operation that just failed, when the failure's own premise (an
empty result under a narrowed scope) cannot change between attempts. The fix
reworded that message and taught `kill()` to fall through to a genuine second
attempt instead of just hoping a retry helps.

This guard pins the DISEASE PATTERN, not the specific bug: no shipped
cassini/*.py source may contain the phrase "and retry." -- a compound of
"and" plus "retry" plus a hard stop, the shape of "just repeat this and it
will work" terminal advice. It is a plain substring check (not a regex), so
no regex-slip meta-test applies -- see the sweep-verify atom's own
instructions for when one would be required.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.package_scan import PKG, modules, plant, rel

# The literal disease pattern cassini-fca5 removed from cassini/main.py's
# kill(). Deliberately narrow: not "retry" alone (a legitimate word elsewhere
# in this codebase -- bounded retry loops, "try again later" guidance for a
# DIFFERENT, later action), but the specific dead-end compound.
DISEASE_PATTERN = "and retry."


def _offenders(root: Path = PKG) -> list[str]:
    return [rel(p, root) for p in modules(root) if _matches(p.read_text())]


def _matches(text: str) -> bool:
    return DISEASE_PATTERN in text


class TestNoHopelessRetryAdviceInCassiniSource:
    """The guard itself: no shipped cassini/*.py file may contain the exact
    dead-end phrasing "and retry." that cassini-fca5 removed."""

    def test_no_source_file_contains_the_dead_end_phrase(self):
        offenders = _offenders()
        assert not offenders, (
            f"found the cassini-fca5 dead-end 'retry' phrasing reintroduced in: {offenders}. "
            "Telling the caller to retry an identically-scoped operation is only honest advice "
            "when the retry can plausibly produce a different answer -- see cassini/main.py's "
            "kill() for how the fix reworded this and, where it can, falls through instead of "
            "just hoping."
        )


class TestGuardCatchesTheDiseaseIfReintroduced:
    """Positive meta-test: the matcher must actually flag the exact
    historical wording, not just happen to find zero hits today."""

    def test_the_matcher_flags_the_original_offending_sentence(self):
        original = (
            "found no supervisor to kill for {wid}, but it is still registered as "
            "live on the daemon — this run was NOT stopped. Check `cassini status "
            "{wid}` and retry."
        )
        assert _matches(original)

    def test_the_scan_reads_the_fleet(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        root = plant(tmp_path, {"fleet/cli.py": 'NOTE = "Check `cassini fleet list` and retry."\n'})

        assert _offenders(root) == ["fleet/cli.py"]


class TestGuardDoesNotFalsePositiveOnLegitimateRetryLanguage:
    """Negative meta-test: ordinary, non-dead-end uses of "retry" elsewhere
    in this codebase must not trip this guard -- it targets the exact
    compound phrase "and retry.", not the word "retry" alone."""

    @pytest.mark.parametrize(
        "benign",
        [
            "every retry replayed the same provisioning attempt",
            "remove the stale directory first, then retry once.",
            "not a bounded retry or a one-off manual `docker context rm`",
            'must not treat it as "try again later" the way it treats a fresh slot',
            # A comment ABOUT this very fix, quoting the phrase without the
            # trailing period that makes it terminal advice -- must not
            # itself trip the guard it documents.
            'the fallback -- "and retry" is gone (cassini-fca5)',
        ],
    )
    def test_benign_retry_language_is_not_flagged(self, benign):
        assert not _matches(benign)
