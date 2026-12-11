"""A fleet secret is read at its first use, and a failed read is never one create's error (cassini-2i57.31).

Until cassini-2i57.31, fleet/context.py's build() read every ssm: secret of
every pool when a command started, so `fleet status`, `kill` and the cron
reconcile exited 2 when only the Tailscale auth key, which a create alone
uses, could not be read. Each secret is now read at its first use, through
the command's Credentials, and an ssm: parameter that cannot be read stops
the command that uses it (ParameterUnreadable, exit 2: cassini-2i57.5's E2).
Two guards keep it so:

- the composition root reads no secret: build(), and every function of
  fleet/context.py it calls, calls no reader of the command's Credentials
  (read, write_identity, load). It may name an ssm: identity's RAM path
  (ssh_identity), which reads nothing;
- a handler that would catch ParameterUnreadable (Exception, a bare except,
  ValueError, FleetConfigError, CredentialUnreadable: its bases) around a
  create's cloud-init render (reconcile._request, cloudinit.user_data,
  bake.builder_user_data: the auth key's first use) comes after one that
  lets ParameterUnreadable through with a bare `raise`, so a failed read
  stops the command instead of becoming one create's outcome. A handler
  around a call that renders inside it (bake_cmd's around bake()) is the
  command's own exit-2 handler, and is not looked at.

The token's first use, a pool's listing in inventory.pool_machines, is
pinned through the CLI by tests/test_fleet_secrets_from_ssm.py
(test_an_ssm_parameter_that_cannot_be_read_exits_2_naming_it); the
behaviour of every first use, by tests/test_fleet_secrets_on_first_use.py.
AST, not text: a docstring may name any of these.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

_CONTEXT = "fleet/context.py"
_ROOT = "build"
# What reads a secret through the command's Credentials.
_READERS = frozenset({"read", "write_identity", "load"})
# What renders a create's cloud-init, and so first reads the auth key.
_RENDERS = frozenset({"_request", "user_data", "builder_user_data"})
_PASS_THROUGH = "ParameterUnreadable"
# Every handler type that catches ParameterUnreadable: its bases.
_CATCHES = frozenset({"BaseException", "Exception", "ValueError", "FleetConfigError", "CredentialUnreadable"})


def _name(node: ast.AST) -> str | None:
    """`f` for a call to `f(...)` or `x.f(...)`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _credentials_receiver(node: ast.AST) -> bool:
    """`credentials` or `<anything>.credentials`."""
    return (isinstance(node, ast.Name) and node.id == "credentials") or (
        isinstance(node, ast.Attribute) and node.attr == "credentials"
    )


_DEFERRED = (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _run_now(function: ast.FunctionDef) -> list[ast.Call]:
    """The calls `function` makes when it runs: not those inside a lambda or
    a nested def it only builds (build()'s `providers=lambda pool: ...`
    reads the token later, at a listing)."""
    calls: list[ast.Call] = []
    todo: list[ast.AST] = list(function.body)
    while todo:
        node = todo.pop()
        if isinstance(node, _DEFERRED):
            continue
        if isinstance(node, ast.Call):
            calls.append(node)
        todo.extend(ast.iter_child_nodes(node))
    return calls


def _reads_at_build(source: str) -> list[tuple[str, int]]:
    """(function, line) of each Credentials read build() makes when it runs,
    itself or in a module-level function of the same module it calls."""
    tree = ast.parse(source)
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    reached, todo = set(), [_ROOT] if _ROOT in functions else []
    while todo:
        name = todo.pop()
        if name in reached:
            continue
        reached.add(name)
        todo += [
            c.func.id for c in _run_now(functions[name]) if isinstance(c.func, ast.Name) and c.func.id in functions
        ]
    return sorted(
        (name, call.lineno)
        for name in reached
        for call in _run_now(functions[name])
        if isinstance(call.func, ast.Attribute)
        and call.func.attr in _READERS
        and _credentials_receiver(call.func.value)
    )


def _enclosing(tree: ast.AST) -> dict[ast.AST, str]:
    owner: dict[ast.AST, str] = {}

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            owner[child] = name
            visit(child, name)

    visit(tree, "<module>")
    return owner


def _handled(handler: ast.ExceptHandler) -> set[str]:
    if handler.type is None:
        return {"BaseException"}
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {name for kind in kinds if (name := _name(kind)) is not None}


def _passes_through(handler: ast.ExceptHandler) -> bool:
    return (
        _PASS_THROUGH in _handled(handler)
        and len(handler.body) == 1
        and isinstance(handler.body[0], ast.Raise)
        and handler.body[0].exc is None
    )


def _renders(node: ast.Try) -> bool:
    """Whether the try's own body calls a render, an argument included."""
    return any(
        isinstance(inner, ast.Call) and _name(inner.func) in _RENDERS
        for statement in node.body
        for inner in ast.walk(statement)
    )


def _swallowing_renders(source: str) -> list[tuple[str, int]]:
    """(function, line) of each try whose body renders a create's cloud-init
    and whose first handler that catches ParameterUnreadable is not one that
    lets it through."""
    tree = ast.parse(source)
    owner = _enclosing(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try) or not _renders(node):
            continue
        for handler in node.handlers:
            if _passes_through(handler):
                break
            if _handled(handler) & (_CATCHES | {_PASS_THROUGH}):
                found.append((owner.get(node, "<module>"), node.lineno))
                break
    return found


def _build_offenders(root: Path = PKG) -> list[str]:
    path = root / _CONTEXT
    if not path.exists():
        return []
    return [f"{_CONTEXT}:{line} in {function}" for function, line in _reads_at_build(path.read_text())]


def _render_offenders(root: Path = PKG) -> list[str]:
    return [
        f"{rel(path, root)}:{line} in {function}"
        for path in modules(root)
        for function, line in _swallowing_renders(path.read_text())
    ]


def test_the_composition_root_reads_no_secret():
    offenders = _build_offenders()
    assert not offenders, (
        "fleet/context.py build() reads a secret before any command uses it; read it at its first use "
        "(a listing, a probe, a create) through the context's Credentials:\n  " + "\n  ".join(offenders)
    )


def test_a_handler_around_a_create_render_lets_an_unreadable_parameter_through():
    offenders = _render_offenders()
    assert not offenders, (
        "a handler around a create's cloud-init render turns an ssm: parameter that cannot be read into one "
        "create's error; put `except ParameterUnreadable: raise` before it:\n  " + "\n  ".join(offenders)
    )


def test_the_guards_read_the_real_package():
    """The scans find what they look for in the code as it is, so an empty
    offender list is not a scan of nothing: build() is there, and the
    create loop's try renders and lets ParameterUnreadable through."""
    context = ast.parse((PKG / _CONTEXT).read_text())
    assert _ROOT in {node.name for node in context.body if isinstance(node, ast.FunctionDef)}
    reconcile = ast.parse((PKG / "fleet" / "reconcile.py").read_text())
    rendering = [node for node in ast.walk(reconcile) if isinstance(node, ast.Try) and _renders(node)]
    assert rendering, "no try in fleet/reconcile.py renders a create's cloud-init: the guard reads nothing"
    assert all(any(_passes_through(handler) for handler in node.handlers) for node in rendering)


# --- meta-tests -------------------------------------------------------------


def test_meta_a_read_at_build_is_caught_directly_and_through_a_helper(tmp_path):
    """Positive: build() reading, and build() calling a module function that
    reads, through `credentials` or `<x>.credentials`."""
    root = plant(
        tmp_path,
        {
            _CONTEXT: (
                "def build():\n"
                "    credentials = Credentials()\n"
                "    credentials.read(source, what)\n"
                "    _prefetch(cfg, credentials)\n"
                "def _prefetch(cfg, credentials):\n"
                "    for pool in cfg.pools:\n"
                "        credentials.write_identity(pool.identity_file)\n"
                "    ctx.credentials.load(sources)\n"
            )
        },
    )
    assert _build_offenders(root) == [
        f"{_CONTEXT}:7 in _prefetch",
        f"{_CONTEXT}:8 in _prefetch",
        f"{_CONTEXT}:3 in build",
    ]


def test_meta_naming_the_path_and_reading_on_first_use_pass(tmp_path):
    """Negative: build() naming an identity's path and loading the
    configuration, a method that writes the key at its first use, and a
    module function build() never calls."""
    root = plant(
        tmp_path,
        {
            _CONTEXT: (
                '"""build() reads no credential.read()."""\n'
                "def build():\n"
                "    cfg = config_mod.load(path)\n"
                "    path = credentials.ssh_identity(source, what)\n"
                "    return FleetContext(providers=lambda pool: _hetzner_provider(pool, credentials))\n"
                "class FleetContext:\n"
                "    def reach(self, machines):\n"
                "        self.credentials.write_identity(path)\n"
                "def _hetzner_provider(pool, credentials):\n"
                "    return credentials.read(pool.token_file, what)\n"
            )
        },
    )
    assert _build_offenders(root) == []


def test_meta_a_handler_around_a_render_is_caught_in_every_form(tmp_path):
    """Positive: Exception, BaseException, a bare except, a tuple holding
    Exception, FleetConfigError, a pass-through after the catching handler,
    and one that does not re-raise; the render nested in an argument."""
    root = plant(
        tmp_path,
        {
            "fleet/reconcile.py": (
                "def up():\n"
                "    try:\n"
                "        built(pool).create_server(_request(pool, name, now, claim, ctx.credentials))\n"
                "    except Exception:\n"
                "        pass\n"
            ),
            "fleet/bake.py": (
                "def bake():\n"
                "    try:\n"
                "        data = builder_user_data(pool, name, source, ctx.credentials)\n"
                "    except (Exception, KeyboardInterrupt):\n"
                "        pass\n"
                "    try:\n"
                "        cloudinit.user_data(pool, name, credentials)\n"
                "    except:\n"
                "        pass\n"
            ),
            "fleet/other.py": (
                "def late():\n"
                "    try:\n"
                "        cloudinit.user_data(pool, name, credentials)\n"
                "    except BaseException:\n"
                "        pass\n"
                "    except ParameterUnreadable:\n"
                "        raise\n"
                "def swallowed():\n"
                "    try:\n"
                "        cloudinit.user_data(pool, name, credentials)\n"
                "    except ParameterUnreadable:\n"
                "        return None\n"
                "    except Exception:\n"
                "        pass\n"
                "def as_config():\n"
                "    try:\n"
                "        cloudinit.user_data(pool, name, credentials)\n"
                "    except config.FleetConfigError:\n"
                "        pass\n"
            ),
        },
    )
    assert _render_offenders(root) == [
        "fleet/bake.py:2 in bake",
        "fleet/bake.py:6 in bake",
        "fleet/other.py:2 in late",
        "fleet/other.py:9 in swallowed",
        "fleet/other.py:16 in as_config",
        "fleet/reconcile.py:2 in up",
    ]


def test_meta_a_pass_through_first_or_an_unrelated_handler_passes(tmp_path):
    """Negative: the pass-through first (by name or attribute), a handler
    that cannot catch it around a render, a broad handler around anything
    else, a render outside any try, and the command's own handler around a
    call that renders inside it."""
    root = plant(
        tmp_path,
        {
            "fleet/reconcile.py": (
                "def up():\n"
                "    try:\n"
                "        built(pool).create_server(_request(pool, name, now, claim, ctx.credentials))\n"
                "    except ParameterUnreadable:\n"
                "        raise\n"
                "    except Exception:\n"
                "        pass\n"
                "    try:\n"
                "        cloudinit.user_data(pool, name, credentials)\n"
                "    except credentials_mod.ParameterUnreadable:\n"
                "        raise\n"
                "    except Exception:\n"
                "        pass\n"
            ),
            "fleet/bake.py": (
                "def bake():\n"
                "    data = builder_user_data(pool, name, source, ctx.credentials)\n"
                "    try:\n"
                "        data = builder_user_data(pool, name, source, ctx.credentials)\n"
                "    except OSError:\n"
                "        pass\n"
                "    try:\n"
                "        provider.delete_server(server.id)\n"
                "    except Exception:\n"
                "        pass\n"
                "def bake_cmd():\n"
                "    try:\n"
                "        done = bake(apply=apply)\n"
                "    except FleetConfigError:\n"
                "        raise typer.Exit(2)\n"
            ),
        },
    )
    assert _render_offenders(root) == []
