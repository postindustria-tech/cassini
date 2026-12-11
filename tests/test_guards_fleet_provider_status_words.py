"""No fleet module outside an adapter names a provider's status word (cassini-2i57.23).

docs/architecture/fleet-state.md, invariant 11: "No module outside an
adapter names a provider's status word. An adapter's mapping covers every
status its SDK lists, and maps any other to `unknown`." Each adapter
(fleet/aws.py, fleet/hetzner.py, and the fake world's fleet/fake.py) owns one
table from its provider's words to phases.Reported, the fleet's neutral
status, and everything else reads that. Before this bead the words lived
outside them: domain.STATUS_OFF and STATUS_RECLAIMED, and bake.py's `_UP`
and `_ENDED` sets of Hetzner and EC2 words, so a builder's wait read EC2's
`shutting-down` itself, and a new provider would have meant editing the bake.

The guarded words are every key of the adapters' own tables (aws._STATES,
hetzner._STATUSES), read from them, so a word an adapter adds is guarded
at once; and `reclaimed`, the fleet's old word for a spot interruption, now
the phase phases.Phase.RECLAIMED. Three of them are also the fleet's own
neutral names (`off`, `deleting`, `reclaimed`): fleet/phases.py may spell
those as its enums' values, and every other module spells them through the
enums. `unknown` is left out: it is the neutral name of every status with
no row, and an image's display state in cli.py, an English word first.

So is the command of the Action a Hetzner create starts, `create_server`
(hetzner._CREATE_SERVER, cassini-2i57.37): the adapter alone reads that
Action, through the server's own actions, and gives its `error` as the
mapping's `failed` row. Another module that named it would be reading the
create's outcome some other way, from a create's answer or a journal line,
which the page forbids.

The behaviour each adapter carries is pinned by tests/test_fleet_aws.py,
tests/test_fleet_hetzner.py, and tests/test_fleet_phases.py through the CLI.
AST, not text: a comment or a docstring may name any word freely.
"""

from __future__ import annotations

import ast

from cassini.fleet import aws, hetzner, phases
from tests.package_scan import PKG, modules, plant, rel

# The modules that speak to a provider, the fake world's included (the page's
# "Layers" table lists fake.py among the adapters).
_ADAPTERS = frozenset({"fleet/aws.py", "fleet/hetzner.py", "fleet/fake.py"})
# The owner of the fleet's neutral words.
_PHASES = "fleet/phases.py"
_NEUTRAL = frozenset(member.value for enum in (phases.Reported, phases.Phase) for member in enum)


def _guarded() -> frozenset[str]:
    """Every provider word an adapter's table maps, and `reclaimed`; not
    `unknown` (module docstring)."""
    return (frozenset(aws._STATES) | frozenset(hetzner._STATUSES) | {"reclaimed", hetzner._CREATE_SERVER}) - {"unknown"}


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
        ):
            ids.add(id(body[0].value))
    return ids


def _words(source: str, words: frozenset[str]) -> list[tuple[int, str]]:
    """(line, word) for each string constant in `source` that is one of
    `words`, docstrings aside."""
    tree = ast.parse(source)
    prose = _docstring_ids(tree)
    return sorted(
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in words
        if id(node) not in prose
    )


def _offenders(root=PKG) -> list[str]:
    guarded = _guarded()
    found = []
    for path in modules(root / "fleet"):
        module = rel(path, root)
        if module in _ADAPTERS:
            continue
        words = guarded - _NEUTRAL if module == _PHASES else guarded
        found += [f"{module}:{line} {word!r}" for line, word in _words(path.read_text(), words)]
    return found


def test_no_fleet_module_outside_an_adapter_names_a_provider_status_word():
    offenders = _offenders()
    assert not offenders, (
        "read the neutral status the adapter mapped (CloudServer.reported, .reclaimed, .self_off; "
        "phases.Reported, phases.Phase), never the provider's word (docs/architecture/fleet-state.md, "
        "invariant 11):\n  " + "\n  ".join(offenders)
    )


def test_each_adapter_still_holds_a_table_covering_its_sdks_words():
    """The guard reads its words from these tables: a renamed or emptied
    table would leave it guarding nothing. Hetzner's covers every status
    hcloud 2.27.0 lists (servers/domain.py:84-100), EC2's every
    InstanceStateName of the ec2 model."""
    assert set(hetzner._STATUSES) == {
        "running",
        "initializing",
        "starting",
        "stopping",
        "off",
        "deleting",
        "migrating",
        "rebuilding",
        "unknown",
    }
    assert set(aws._STATES) == {"pending", "running", "shutting-down", "terminated", "stopping", "stopped"}
    assert all(isinstance(row, phases.Reported) for row in (*aws._STATES.values(), *hetzner._STATUSES.values()))


# --- meta-tests -------------------------------------------------------------


def test_meta_a_word_compared_collected_or_keyed_is_caught(tmp_path):
    """Positive: the shapes bake.py and domain.py had before this bead, in a
    module of a planted package's fleet/, and the would-be-missed forms: a
    word as a dict key, and one in a tuple."""
    root = plant(
        tmp_path / "cassini",
        {
            "fleet/bake.py": (
                '_UP = frozenset({"pending", "starting", "running"})\n'
                "def done(server):\n"
                '    return server.status == "off"\n'
                '_WORDS = {"shutting-down": 1}\n'
                '_LATE = ("terminated", "deleting")\n'
            ),
            "fleet/domain.py": 'STATUS_RECLAIMED = "reclaimed"\n',
        },
    )
    assert _offenders(root) == [
        "fleet/bake.py:1 'pending'",
        "fleet/bake.py:1 'running'",
        "fleet/bake.py:1 'starting'",
        "fleet/bake.py:3 'off'",
        "fleet/bake.py:4 'shutting-down'",
        "fleet/bake.py:5 'deleting'",
        "fleet/bake.py:5 'terminated'",
        "fleet/domain.py:1 'reclaimed'",
    ]


def test_meta_the_adapters_prose_the_enums_and_the_neutral_owner_pass(tmp_path):
    """Negative: an adapter's own table, a docstring that says the words,
    the neutral enums used by name, phases.py spelling its neutral values,
    and `unknown`."""
    root = plant(
        tmp_path / "cassini",
        {
            "fleet/aws.py": '_STATES = {"running": 1, "shutting-down": 2}\n',
            "fleet/bake.py": (
                '"""A builder that went shutting-down or off did not seal its disk."""\n'
                "def done(server):\n"
                "    return server.reported is Reported.OFF and server.self_off\n"
                'STATE = "unknown"\n'
            ),
            "fleet/phases.py": (
                'class Phase:\n    OFF = "off"\n    DELETING = "deleting"\n    RECLAIMED = "reclaimed"\n'
            ),
        },
    )
    assert _offenders(root) == []


def test_meta_the_scan_reads_a_fleet_subpackage(tmp_path):
    """An offence planted in `fleet/aws/listing.py` is found: the adapters'
    exemption names their own files, never a same-named package."""
    root = plant(
        tmp_path / "cassini", {"fleet/aws/listing.py": 'y = "reclaimed"\n', "fleet/sub/fake.py": 'x = "off"\n'}
    )
    assert _offenders(root) == ["fleet/aws/listing.py:1 'reclaimed'", "fleet/sub/fake.py:1 'off'"]


def test_meta_the_create_actions_command_is_the_hetzner_adapters_alone(tmp_path):
    """Positive and negative at once: `create_server` read in the journal's
    module is caught; the adapter naming it is not."""
    root = plant(
        tmp_path / "cassini",
        {
            "fleet/journal.py": 'def failed(line):\n    return line.get("command") == "create_server"\n',
            "fleet/hetzner.py": '_CREATE_SERVER = "create_server"\n',
        },
    )
    assert _offenders(root) == ["fleet/journal.py:2 'create_server'"]


def test_meta_phases_may_not_name_a_provider_only_word(tmp_path):
    """phases.py owns the neutral names, not the providers': `running` there
    is a provider's word."""
    root = plant(tmp_path / "cassini", {"fleet/phases.py": 'ACTIVE_WORDS = ("running",)\n'})
    assert _offenders(root) == ["fleet/phases.py:1 'running'"]
