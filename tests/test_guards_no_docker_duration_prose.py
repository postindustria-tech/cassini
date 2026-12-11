"""cassini-8mau: no `docker ps`/`docker inspect` --format string asks docker
to RENDER an age as English prose ({{.Status}}, {{.RunningFor}}).

Both fields carry a moment (when a container was created, when it exited)
already rendered by docker into a locale-shaped sentence ("About an hour
ago", "Exited (0) 3 hours ago") for a human to read. lifecycle.py used to ask
for exactly these two fields and then hand-roll a Python reimplementation of
go-units' HumanDuration ladder to parse the sentence back into a number
(cassini-8mau's whole finding: reimplementing something instead of asking
Docker for it). The fix asks for the underlying machine-readable moment
instead -- `{{.CreatedAt}}` in the same listing, `{{.State.FinishedAt}}` via
one batched `docker inspect` -- so this guard bans the two prose fields from
reappearing anywhere in cassini's source, which is exactly how the disease
would sneak back in: a future call site reaching for the human-readable
field because it is right there in `docker ps --format`'s own field list,
the same way the original one did.

Regex-based, not AST: the disease is a STRING LITERAL shape (a `--format`
template asking docker to render prose), not a code shape a parser would
need to understand. A regex-slip meta-test is therefore required and
included below: a naive `"{{.Status}}"` substring match would miss a format
string docker itself would still accept with internal whitespace
(`"{{ .Status }}"`), so the pattern tolerates whitespace around the field
name and the meta-test proves it actually does.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# Whitespace-tolerant: `{{.Status}}` and `{{ .Status }}` are the same Go
# template field to docker, and a naive exact-substring match would miss the
# second form -- the regex-slip case the meta-test below exercises.
_PROSE_FIELD = re.compile(r"\{\{\s*\.(Status|RunningFor)\s*\}\}")


def _prose_fields(source: str) -> list[tuple[int, str]]:
    """(lineno, field name) for every banned prose-rendering field found."""
    found = []
    for i, line in enumerate(source.splitlines(), start=1):
        for m in _PROSE_FIELD.finditer(line):
            found.append((i, m.group(1)))
    return found


def package_offenders(root: Path = PKG) -> list[str]:
    return [
        f"{rel(f, root)}:{lineno} ({{{{.{field}}}}})"
        for f in modules(root)
        for lineno, field in _prose_fields(f.read_text())
    ]


class TestNoDockerFormatFieldRendersAgeAsProse:
    def test_no_source_file_asks_docker_to_render_an_age_as_prose(self) -> None:
        offenders = package_offenders()
        assert not offenders, (
            f"a docker --format string asks for a prose-rendered age again: {offenders} -- this is the "
            "cassini-8mau disease (reimplementing Docker's own duration formatting to parse it back). Ask "
            "for the underlying timestamp instead ({{.CreatedAt}} in the same listing, or "
            "{{.State.FinishedAt}} via a single batched `docker inspect`), never {{.Status}}/{{.RunningFor}}."
        )

    def test_positive_the_scanner_detects_the_known_historical_shape(self) -> None:
        """Proves the guard isn't passing vacuously: the scanner DOES find
        the exact field cassini-8mau removed, when it's present."""
        synthetic = 'docker_cli(["ps", "-a", "--format", "{{.Names}}\\t{{.Status}}"])\n'
        matches = _prose_fields(synthetic)
        assert "Status" in [f for _, f in matches], "scanner failed to detect a reintroduced {{.Status}} field"

    def test_positive_the_scan_reads_the_fleet(self, tmp_path) -> None:
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        root = plant(tmp_path, {"fleet/probe.py": 'ARGV = ["ps", "--format", "{{.Status}}"]\n'})

        assert package_offenders(root) == ["fleet/probe.py:1 ({{.Status}})"]

    def test_negative_the_replacement_fields_are_never_flagged(self) -> None:
        """The fields cassini-8mau's fix actually uses must never trip this
        guard, or the guard would ban its own fix."""
        synthetic = (
            'docker_cli(["ps", "-a", "--format", "{{.Names}}\\t{{.State}}\\t{{.Labels}}"])\n'
            'docker_cli(["ps", "--format", "{{.Names}}\\t{{.CreatedAt}}"])\n'
            'docker_cli(["inspect", "--format", "{{.Name}}\\t{{.State.FinishedAt}}"])\n'
        )
        assert _prose_fields(synthetic) == [], "the guard flags the fix's own replacement fields"

    def test_regex_slip_whitespace_inside_the_field_still_matches(self) -> None:
        """A naive exact-substring match for "{{.Status}}" would miss this
        whitespace variant -- docker's own Go template engine accepts it
        identically. The guard must not be fooled by it."""
        synthetic = 'docker_cli(["ps", "-a", "--format", "{{ .Status }}"])\n'
        matches = _prose_fields(synthetic)
        assert "Status" in [f for _, f in matches], (
            "the whitespace-padded form {{ .Status }} slipped past the guard -- a naive exact-substring "
            "match would miss it even though docker renders it identically to {{.Status}}"
        )
