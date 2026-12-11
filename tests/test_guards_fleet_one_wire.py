"""A fleet command's --json document is serialized in fleet/wire.py alone, and its outcomes are typed.

cassini-2i57.13. Each command once built and dumped its own document, in fleet/cli.py and
fleet/bake.py, which is how one key came to hold two shapes (the review's
CON-02 and the remediation plan's dispute 5). With one serializer per record
type in wire.py, a second `json.dumps` is a second shape waiting to happen.

The scan covers every fleet module but the adapters, each of which writes a
format its own system reads (docs/architecture/fleet-state.md, "Layers": an
adapter alone speaks to its system): aws.py hashes a launch template's
settings, cloudinit.py quotes a shell line into cloud-init's YAML, fake.py
keeps its world file, journal.py writes the journal's lines, and archive.py
its records on the archive's disk. None of those is a command's document,
and an adapter that imported wire.py would import the rendering layer.

The outcome fields are the other half: a string outcome is how
"failed: ..." and "blocked: ..." became sentences an agent had to parse
(the review's AR-05). Each record a command reports a mutation in holds an
`Outcome`, which mypy then checks at every assignment.
"""

from __future__ import annotations

import ast
import typing
from pathlib import Path

import pytest

from tests.package_scan import PKG, modules, plant, rel

FLEET = "fleet/"
WIRE = "fleet/wire.py"
# Each adapter that writes its own system's format, and the format.
ADAPTER_FORMATS = {
    "fleet/listing_store.py": "private bounded read-side provider listing cache records",
    "fleet/control_store.py": "canonical controller observation records and exact resource identity keys",
    "fleet/aws.py": "the digest of a launch template's settings",
    "fleet/cloudinit.py": "a shell line quoted into cloud-init's YAML",
    "fleet/fake.py": "the fake world file",
    "fleet/journal.py": "one journal line",
    "fleet/journal_history.py": "the standalone fixed controller billing-history response protocol",
    "fleet/pricing_transport.py": "the bounded local pricing worker evidence protocol",
    "fleet/pricing_worker.py": "the private fixed read-only SDK worker response protocol",
    "fleet/archive.py": "the archive's records on its disk",
    "fleet/archive_reader.py": "the standalone controller snapshot response protocol",
    "fleet/completed_inventory.py": "the standalone worker completed-manifest inventory response protocol",
    "fleet/archive_snapshot.py": "the controller snapshot request protocol",
    "fleet/launching.py": "local preparation identity, cancellation and completion records",
}


def _dumps_calls(path: Path) -> list[int]:
    """The lines that serialize JSON in `path`: json.dumps or json.dump,
    called through the module or imported by name."""
    tree = ast.parse(path.read_text())
    names = {"dumps", "dump"}
    aliases = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "json"
        for alias in node.names
        if alias.name in names
    }
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        through_module = (
            isinstance(func, ast.Attribute)
            and func.attr in names
            and isinstance(func.value, ast.Name)
            and func.value.id == "json"
        )
        by_name = isinstance(func, ast.Name) and func.id in aliases
        if through_module or by_name:
            found.append(node.lineno)
    return found


def _serializers(root: Path = PKG) -> dict[str, list[int]]:
    """Every fleet module under `root` but wire.py and the adapters that
    serializes JSON, with the lines."""
    found = {}
    for mod in modules(root):
        name = rel(mod, root)
        if not name.startswith(FLEET) or name == WIRE or name in ADAPTER_FORMATS:
            continue
        lines = _dumps_calls(mod)
        if lines:
            found[name] = lines
    return found


def test_a_fleet_document_is_serialized_only_in_wire_py():
    stray = _serializers()
    assert not stray, f"{stray} serialize JSON: build the record and let fleet/wire.py serialize it"


def test_every_adapter_named_here_exists():
    """An exemption for a module that is gone would exempt the next module
    given its name."""
    missing = sorted(name for name in ADAPTER_FORMATS if not (PKG / name).exists())
    assert not missing, f"no such modules, so delete their exemption: {missing}"


def test_the_scan_catches_every_spelling_in_the_fleet_and_nothing_outside(tmp_path):
    """Positive: json.dumps, json.dump, and `from json import dumps as d`
    in a fleet module. Negative: wire.py, an adapter, a module outside the
    fleet, and a fleet module that names json.dumps only in prose."""
    root = plant(
        tmp_path,
        {
            "fleet/cli.py": "import json\nprint(json.dumps({}))\n",
            "fleet/bake.py": "import json\njson.dump({}, open('x', 'w'))\n",
            "fleet/reconcile.py": "from json import dumps as d\nd({})\n",
            "fleet/wire.py": "import json\njson.dumps({})\n",
            "fleet/fake.py": "import json\njson.dumps({})\n",
            "main.py": "import json\njson.dumps({})\n",
            "fleet/service.py": '"""Never calls json.dumps(): wire.py does."""\n',
        },
    )
    assert _serializers(root) == {"fleet/cli.py": [2], "fleet/bake.py": [2], "fleet/reconcile.py": [2]}


# --- the outcome fields ------------------------------------------------------


def _records():
    from cassini.fleet import bake, reaping, reconcile, sweep

    return [
        (reconcile.Decision, "outcome"),
        (reaping.Expiry, "outcome"),
        (reconcile.SnapshotDecision, "outcome"),
        (reconcile.ArchiveDecision, "outcome"),
        (reconcile.Creation, "outcome"),
        (reconcile.ServerKill, "outcome"),
        (reconcile.Ingested, "outcome"),
        (sweep.StaleBuilder, "outcome"),
        (bake.Baked, "builder_outcome"),
    ]


@pytest.mark.parametrize("record, field", _records(), ids=lambda r: getattr(r, "__qualname__", r))
def test_a_mutation_records_its_outcome_as_an_outcome_never_a_string(record, field):
    from cassini.fleet.outcome import Outcome

    hint = typing.get_type_hints(record).get(field)
    assert hint is not None, f"{record.__qualname__} has no `{field}` field"
    held = set(typing.get_args(hint) or (hint,)) - {type(None)}
    assert held == {Outcome}, f"{record.__qualname__}.{field} is {hint}"
