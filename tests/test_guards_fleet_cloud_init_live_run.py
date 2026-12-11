"""The fleet cloud-init spells no cassini container label or role (cassini-9rx5.29).

The idle guard on every fleet server decides whether a run is live from the
containers' `cassini.owner` and `cassini.role` labels. It runs on the
server's own Python and cannot import cassini, so service.user_data()
renders the owner label and the live roles into its config from
cassini/labels.py (OWNER, ROLE, RUN_SCOPED). A literal in the template
would be a second definition of a live run, and the two would drift: a role
moving between run- and worktree-scoped (cassini-rmo4.4) would leave the
guard counting a sidecar as life, or a run as none. The behaviour itself is
pinned by tests/test_fleet_idle_guard.py.
"""

from __future__ import annotations

import re
from importlib import resources

from cassini import labels

# The label keys, however a later edit spells them: as one string, or split
# around the namespace, as `NS + ".role"` or f"{NS}.role" would put them.
_LABEL_KEY = re.compile(r"\bcassini\s*\.\s*(?:role|owner)\b|[\"']\.(?:role|owner)[\"']|\}\.(?:role|owner)\b")
# A role value as a quoted string, in either quote style.
_ROLE_VALUE = re.compile(r"[\"'](?:" + "|".join(sorted(r.value for r in labels.Role)) + r")[\"']")


def _offences(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if not line.lstrip().startswith("#") and (_LABEL_KEY.search(line) or _ROLE_VALUE.search(line))
    ]


def test_the_shipped_template_spells_no_cassini_label_or_role():
    template = resources.files("cassini.fleet").joinpath("cloud-init.yaml").read_text()
    assert not _offences(template), _offences(template)


def test_the_guard_catches_the_literals_it_bans():
    """Positive: the forms a hand-written live-run check would take."""
    lines = (
        '      argv += ["--filter", "label=cassini.owner=cassini"]\n'
        "      ROLE = 'cassini.role'\n"
        '      LIVE = {"supervisor", "slice"}\n'
    )
    assert len(_offences(lines)) == 3


def test_the_guard_passes_the_rendered_forms_and_comments():
    """Negative: the placeholders, the config keys the guard reads, and a
    comment or docstring that names a run or a slice in words."""
    lines = (
        "      owner_label=__OWNER_LABEL__\n"
        "      live_roles=__LIVE_ROLES__\n"
        '      role, _, roles = conf["live_roles"].partition("=")\n'
        '      """Live cassini runs and slices on one daemon."""\n'
        "  # A running cassini run or slice restarts the clock.\n"
    )
    assert _offences(lines) == []


def test_the_guard_catches_the_spellings_a_narrow_pattern_would_miss():
    """Regex slip: the key built from the namespace, and a role in single
    quotes beside one in double quotes."""
    variants = '      key = NS + ".role"\n      key = f"{NS}.owner"\n      keep = (\'sidecar\',)\n'
    assert len(_offences(variants)) == 3
