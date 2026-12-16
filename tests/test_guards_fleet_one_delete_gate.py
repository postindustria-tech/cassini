"""Every server deletion passes the one delete gate (cassini-2i57.9, the review's AR-03, RA-03, TQ-08, LR-04).

docs/architecture/fleet-state.md, "Delete gate" and "Layers": only the gate
calls a provider's delete, and the gate's type replaces the old list of
modules allowed to mutate the provider (`PROVIDER_MUTATORS`, whose own
meta-test documented the bypass `method = provider.delete_server`). The
gate reads the server again, at a fresh clock, right before the call
(fleet/gate.py); a module that held a delete of its own would skip that
read, which is how `cassini fleet kill` came to delete a server a run had
just been placed on (TQ-01).

Three holds, from the type outward:

1. `CloudMutator.delete_server` takes a `ports.Condemned`, never an id.
   `Condemned` refuses to be built, or subclassed, anywhere but
   fleet/gate.py, and the gate's own subclass refuses any caller without
   the token it keeps (the pattern of `daemon._Reference`). Each adapter
   refuses anything else, a plain string first of all.
2. A module handed a `CloudReader` has no delete to call, which mypy
   checks: the sweep and the bake's plan only list.
3. This guard, over the whole package (tests/package_scan.py): outside
   fleet/gate.py no code names `delete_server` as an attribute, called or
   not, or spells it as a string (for `getattr`, `operator.methodcaller`,
   `__getattribute__`); no code looks an attribute up by a name it does not
   spell (a variable, a concatenation) but the few in DYNAMIC_LOOKUPS, each
   shown to reach no provider; no code builds or subclasses a `Condemned`,
   under any name it imported it as; and no code reaches the gate's
   private mint, `gate._Condemned` or `gate._MINTED` (the review of
   cassini-2i57.9's merge).

AST, not text, so prose naming either is not a hit; each check has a
meta-test that finds an offence and one that passes the cure.
"""

from __future__ import annotations

import ast
import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest
from mypy import api as mypy_api

from cassini.fleet import fake, gate, ports
from cassini.fleet.domain import CloudServer
from tests.package_scan import PKG, modules, plant, rel

# The one module that deletes a server and mints what a delete takes.
GATE = "fleet/gate.py"
_NAMES = frozenset({"Condemned", "_Condemned"})

# The gate's private mint: any of these names reached outside gate.py
# forges a Condemned or deletes with no fresh reading (`_call` mints and
# deletes, `_deleted` calls it), as an attribute, an import, or a string
# (`getattr(gate, "_MINTED")`, `vars(gate)[...]`, `gate.__dict__[...]`; the
# reviews of cassini-2i57.9's merge and of its fix commit).
_MINT = frozenset({"_Condemned", "_MINTED", "_call", "_deleted"})
MINT = "reaches the gate's private mint"
# The functions that look an attribute up by a name given as data, and
# which argument of a call holds the name.
_LOOKUPS = {"getattr": 1, "methodcaller": 0, "attrgetter": 0, "__getattribute__": 0}
DYNAMIC = "looks an attribute up by a name it does not spell"


def _called(node: ast.Call, aliases: dict[str, str]) -> str:
    """The name a call calls, through any name it was imported under."""
    func = node.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
    return aliases.get(name, name)


def _docstrings(tree: ast.AST) -> set[int]:
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }


def _lookup_aliases(tree: ast.AST) -> dict[str, str]:
    """Each name a look-up function is imported under, by that name."""
    return {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in _LOOKUPS and alias.asname
    }


def _dynamic_nodes(tree: ast.AST) -> list[ast.AST]:
    """Every node of `tree` that looks an attribute up by a name the code
    does not spell: a look-up call whose name is a variable, a
    concatenation or an f-string; a look-up function taken as a value
    (`g = getattr`, `functools.partial(getattr, p)`, `p.__getattribute__`);
    and one imported under another name. In the order of the source."""
    aliases = _lookup_aliases(tree)
    calls = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    found: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called(node, aliases) in _LOOKUPS:
            where = _LOOKUPS[_called(node, aliases)]
            named = node.args[where] if len(node.args) > where else None
            if named is not None and not (isinstance(named, ast.Constant) and isinstance(named.value, str)):
                found.append(node)
        elif isinstance(node, ast.Name) and node.id in _LOOKUPS and id(node) not in calls:
            found.append(node)
        elif isinstance(node, ast.Attribute) and node.attr in _LOOKUPS and id(node) not in calls:
            found.append(node)
        elif isinstance(node, ast.ImportFrom) and any(a.name in _LOOKUPS and a.asname for a in node.names):
            found.append(node)
    return sorted(found, key=lambda n: (n.lineno, n.col_offset))


def dynamic_lookups(source: str) -> list[str]:
    """Each look-up in `source` by a name it does not spell, as the code
    writes it, in the order of the source."""
    return [ast.unparse(node) for node in _dynamic_nodes(ast.parse(source))]


def offences(source: str, filename: str) -> list[tuple[str, int, str]]:
    """`(file, line, what)` for each way `source` reaches a server delete
    or a Condemned without the gate: delete_server named as an attribute or
    spelled as a string, an attribute looked up by a name the code does not
    spell (DYNAMIC; the package's own are listed in DYNAMIC_LOOKUPS), a
    Condemned built or subclassed under any name it was imported as, and
    the gate's private mint reached at all, by name or by string. Hetzner
    compares its wire Action.command to the token inside the receipt parser."""
    tree = ast.parse(source)
    docstrings = _docstrings(tree)
    # The Hetzner adapter checks the provider's wire Action.command, which
    # has the same spelling as the gate-only Python method.
    wire_commands = {
        id(node.comparators[0])
        for parser in ast.walk(tree)
        if filename == "fleet/hetzner.py"
        and isinstance(parser, ast.FunctionDef)
        and parser.name == "_builder_termination"
        for node in ast.walk(parser)
        if isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Attribute)
        and node.left.attr == "command"
        and isinstance(node.left.value, ast.Name)
        and node.left.value.id == "action"
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.NotEq)
    }
    names = set(_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names |= {alias.asname for alias in node.names if alias.name in _NAMES and alias.asname}
    found = [(filename, node.lineno, DYNAMIC) for node in _dynamic_nodes(tree)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "delete_server":
            found.append((filename, node.lineno, "names a provider's delete_server"))
        elif isinstance(node, ast.Attribute) and node.attr in _MINT:
            found.append((filename, node.lineno, MINT))
        elif isinstance(node, ast.ImportFrom) and any(alias.name in _MINT for alias in node.names):
            found.append((filename, node.lineno, MINT))
        elif isinstance(node, ast.Constant) and id(node) not in docstrings:
            if node.value == "delete_server" and id(node) not in wire_commands:
                found.append((filename, node.lineno, "spells delete_server as a string"))
            elif node.value in _MINT:
                found.append((filename, node.lineno, MINT))
        elif isinstance(node, ast.Call) and _called(node, {}) in names:
            found.append((filename, node.lineno, "builds a Condemned"))
        elif isinstance(node, ast.ClassDef):
            for base in node.bases:
                named = base.id if isinstance(base, ast.Name) else base.attr if isinstance(base, ast.Attribute) else ""
                if named in names:
                    found.append((filename, node.lineno, "subclasses Condemned"))
    return found


def _package_offences(root: Path = PKG) -> list[tuple[str, int, str]]:
    """Every offence outside fleet/gate.py but a dynamic look-up, which the
    DYNAMIC_LOOKUPS tests below hold to their own list."""
    return [
        hit
        for path in modules(root)
        if rel(path, root) != GATE
        for hit in offences(path.read_text(), rel(path, root))
        if hit[2] != DYNAMIC
    ]


def test_hetzner_wire_action_name_is_not_a_method_lookup() -> None:
    source = textwrap.dedent("""\
        def _builder_termination(action, provider):
            if action.command != "delete_server": pass
            getattr(provider, "delete_server")
            getattr(provider, action.command)
        def another_check(action):
            return action.command != "delete_server"
        """)
    assert offences(source, "fleet/hetzner.py") == [
        ("fleet/hetzner.py", 4, DYNAMIC),
        ("fleet/hetzner.py", 3, "spells delete_server as a string"),
        ("fleet/hetzner.py", 6, "spells delete_server as a string"),
    ]


def test_only_the_gate_deletes_a_server_or_mints_what_a_delete_takes() -> None:
    assert _package_offences() == [], (
        "a server deletion outside fleet/gate.py skips the gate's reading at a fresh clock "
        "(docs/architecture/fleet-state.md, 'Delete gate'); call gate.deletion, gate.killing or gate.delete_builder"
    )


class TestTheScanItselfIsSound:
    def test_a_call_through_any_expression_is_caught(self) -> None:
        source = textwrap.dedent("""
            provider.delete_server(c)
            providers(pool).delete_server(c)
            built[pool].delete_server(c)
        """)
        assert [o[2] for o in offences(source, "x.py")] == ["names a provider's delete_server"] * 3

    def test_the_bypasses_the_old_scan_documented_are_caught(self) -> None:
        """`method = provider.delete_server` was the old guard's own
        documented bypass; `getattr` is the same by name, caught as the
        name spelled as a string wherever it is passed."""
        source = textwrap.dedent("""
            method = provider.delete_server
            again = getattr(provider, "delete_server")
        """)
        assert sorted(o[2] for o in offences(source, "x.py")) == [
            "names a provider's delete_server",
            "spells delete_server as a string",
        ]

    def test_building_or_subclassing_a_condemned_is_caught(self) -> None:
        source = textwrap.dedent("""
            c = ports.Condemned(server, "burst", "idle")
            d = gate._Condemned(server, "burst", "idle", token)
            class Mine(Condemned):
                pass
        """)
        # The gate's own class is reached through its private name as well.
        assert sorted(o[2] for o in offences(source, "x.py")) == [
            "builds a Condemned",
            "builds a Condemned",
            "reaches the gate's private mint",
            "subclasses Condemned",
        ]

    def test_the_cure_and_prose_are_not_caught(self) -> None:
        """A definition, an adapter's own method, a docstring, and a call
        into the gate pass, or the guard gets deleted."""
        source = textwrap.dedent('''
            """delete_server takes a Condemned; nobody builds one by hand."""
            class Adapter:
                def delete_server(self, condemned: Condemned) -> None:
                    sid = ports.condemned_id(condemned)
            with gate.deletion(view, pool, provider, probe, fence, clock, rule=rule) as deleting:
                outcome = deleting.finish()
        ''')
        assert offences(source, "x.py") == []

    def test_the_scan_reads_subpackages(self, tmp_path: Path) -> None:
        root = plant(tmp_path, {"fleet/sweep.py": "providers(pool).delete_server(c)\n", "fleet/gate.py": ""})
        assert _package_offences(root) == [("fleet/sweep.py", 1, "names a provider's delete_server")]

    # The review of cassini-2i57.9's merge: the ways round the first scan.

    def test_a_condemned_imported_under_another_name_is_caught_when_built_or_subclassed(self) -> None:
        source = textwrap.dedent("""
            from cassini.fleet.ports import Condemned as C
            c = C(server, "burst", "idle")
            class Mine(C):
                pass
        """)
        assert sorted(o[2] for o in offences(source, "x.py")) == ["builds a Condemned", "subclasses Condemned"]

    def test_reaching_the_gates_private_mint_is_caught(self) -> None:
        """gate._Condemned with gate._MINTED forges a Condemned however it
        is reached: by attribute, uncalled, or imported by name."""
        source = textwrap.dedent("""
            forge = gate._Condemned
            token = gate._MINTED
            from cassini.fleet.gate import _MINTED
            from cassini.fleet.gate import _Condemned as Made
        """)
        assert [o[2] for o in offences(source, "x.py")] == ["reaches the gate's private mint"] * 4

    def test_a_delete_reached_by_a_name_it_does_not_spell_is_caught(self) -> None:
        source = textwrap.dedent("""
            how = getattr(provider, name)
            again = getattr(provider, "delete_" + "server")
            call = operator.methodcaller("delete_server", condemned)
            later = operator.methodcaller(name)
            direct = provider.__getattribute__("delete_server")
            spelled = "delete_server"
        """)
        dynamic, spelled = "looks an attribute up by a name it does not spell", "spells delete_server as a string"
        assert sorted((o[1], o[2]) for o in offences(source, "x.py")) == [
            (2, dynamic),
            (3, dynamic),
            (4, spelled),
            (5, dynamic),
            (6, spelled),
            (7, spelled),
        ]
        assert dynamic_lookups(source) == [
            "getattr(provider, name)",
            "getattr(provider, 'delete_' + 'server')",
            "operator.methodcaller(name)",
        ]

    def test_a_literal_lookup_of_another_name_and_a_docstring_are_not_caught(self) -> None:
        source = textwrap.dedent('''
            """A docstring may say delete_server, and "delete_server" too."""
            label = getattr(server, "labels")
            names = operator.attrgetter("name")
        ''')
        assert offences(source, "x.py") == []

    # The thin review of d04358f: the literal and the indirect ways round.

    def test_the_gates_mint_named_as_a_string_is_caught(self) -> None:
        source = textwrap.dedent("""
            forge = getattr(gate, "_Condemned")
            token = getattr(gate, "_MINTED")
            again = vars(gate)["_MINTED"]
            other = gate.__dict__["_Condemned"]
        """)
        assert sorted((o[1], o[2]) for o in offences(source, "x.py")) == [
            (2, "reaches the gate's private mint"),
            (3, "reaches the gate's private mint"),
            (4, "reaches the gate's private mint"),
            (5, "reaches the gate's private mint"),
        ]

    def test_a_look_up_function_taken_as_a_value_aliased_or_partial_is_caught(self) -> None:
        source = textwrap.dedent("""
            g = getattr
            how = g(provider, name)
            from operator import methodcaller as mc
            call = mc(name)
            bound = functools.partial(getattr, provider)
            pick = operator.attrgetter
            direct = provider.__getattribute__
        """)
        found = sorted((o[1], o[2]) for o in offences(source, "x.py"))
        assert found == [(line, DYNAMIC) for line in (2, 4, 5, 6, 7, 8)], found


# Every look-up by a name the code does not spell in the package, each one
# shown to reach no provider (a ratchet: a stale entry fails below).
DYNAMIC_LOOKUPS = {
    ("fleet/config.py", "getattr(pool, key)"): "a pool's credential settings, by the field names CREDENTIAL_KEYS lists",
    ("main.py", "getattr(m, f.name)"): "a run manifest's dataclass fields, by the names dataclasses.fields gives",
    ("slots.py", "getattr(self, name)"): "a Listing's own tuple fields, by the names its _fields gives",
}


def _dynamic_lookups(root: Path = PKG) -> set[tuple[str, str]]:
    return {
        (rel(path, root), expression)
        for path in modules(root)
        if rel(path, root) != GATE
        for expression in dynamic_lookups(path.read_text())
    }


def test_every_dynamic_lookup_outside_the_gate_is_one_that_reaches_no_provider() -> None:
    unexplained = sorted(_dynamic_lookups() - set(DYNAMIC_LOOKUPS))
    assert not unexplained, (
        "an attribute looked up by a name the code does not spell can reach a provider's delete_server "
        f"without the gate; spell the name, or add it to DYNAMIC_LOOKUPS with why it reaches no provider: {unexplained}"
    )


def test_every_dynamic_lookup_allowed_is_still_there() -> None:
    stale = sorted(set(DYNAMIC_LOOKUPS) - _dynamic_lookups())
    assert not stale, f"DYNAMIC_LOOKUPS entries no longer in the package; remove them: {stale}"


# --- the type's own holds ----------------------------------------------------------

_SERVER = CloudServer("101", "burst-1", "ccx63", "hel1", "running", datetime(2026, 11, 22, tzinfo=timezone.utc))


def test_a_condemned_cannot_be_built_by_hand() -> None:
    with pytest.raises(TypeError):
        ports.Condemned(_SERVER, "burst", "idle")


def test_a_condemned_cannot_be_subclassed_outside_the_gate() -> None:
    with pytest.raises(TypeError):

        class Mine(ports.Condemned):
            pass


def test_the_gates_own_condemned_refuses_a_caller_without_its_token() -> None:
    with pytest.raises(TypeError):
        gate._Condemned(_SERVER, "burst", "idle", object())


def test_a_delete_refuses_a_plain_id(tmp_path: Path) -> None:
    """The fake refuses what both adapters refuse (tests/test_fleet_aws.py,
    tests/test_fleet_hetzner.py), so a fleet test cannot pass on a delete
    production would refuse."""
    world = tmp_path / "world.json"
    world.write_text(
        '{"servers": [{"id": "101", "name": "burst-1", "server_type": "x", "location": "x", '
        '"created_at": "2026-11-22T00:00:00+00:00", "labels": {}}]}'
    )

    with pytest.raises(TypeError):
        fake.FakeProvider(world).delete_server("101")  # type: ignore[arg-type]

    assert '"deleted"' not in world.read_text()


# --- mypy: a reader has no delete ---------------------------------------------------


def test_a_module_handed_a_cloud_reader_has_no_delete_to_call(tmp_path: Path) -> None:
    """The sweep and the bake's plan take a CloudReader: mypy refuses a
    delete there, and a plain id where a Condemned is asked for."""
    snippet = tmp_path / "reader.py"
    snippet.write_text(
        textwrap.dedent("""
            from cassini.fleet.ports import CloudMutator, CloudReader, Condemned

            def reads(provider: CloudReader, condemned: Condemned) -> None:
                provider.delete_server(condemned)

            def mutates(provider: CloudMutator, condemned: Condemned) -> None:
                provider.delete_server(condemned)
                provider.delete_server("101")
        """).lstrip()
    )

    out, err, _ = mypy_api.run(["--no-incremental", "--follow-imports=silent", "--cache-dir=/dev/null", str(snippet)])

    errors = sorted(line.split(": error: ", 1)[0].rsplit(":", 1)[1] for line in out.splitlines() if ": error: " in line)
    assert errors == ["4", "8"], out + err
    assert '"CloudReader" has no attribute "delete_server"' in out, out
