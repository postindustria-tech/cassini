"""An ssh identity is read in one place, where a key held in RAM answers an SSM outage (cassini-2i57.34).

Until cassini-2i57.34 an ssm: ssh key that SSM could not answer stopped
`fleet status`, `kill` and the cron `reconcile` with exit 2, although the key
an earlier command wrote to RAM was still there and ssh could read every
server with it. Now Credentials.write_identity, the one reader of an ssm:
identity, takes that held key when the read fails with ParameterNotRead (AWS
refused it or could not be reached), says so, and stops only when no usable
key is held. Two guards keep the fallback from being bypassed:

- no module reads an identity source itself: no `<x>.read(...)` call takes
  `identity_file` (a name, or any `<x>.identity_file`) as its first argument.
  A second reader would stop the command at an outage the held key answers;
  an identity goes through `write_identity` (fleet/context.py's reach,
  fleet/cloudinit.py's create), and the .pub beside it is read by its own
  path;
- an AWS failure is ParameterNotRead: no `except ProviderError` handler in
  the package raises a bare ParameterUnreadable, which the fallback does not
  answer, so a new SSM read path cannot turn an outage back into exit 2 for
  the key.

The behaviour, the fallback and its refusals, is pinned through the CLI by
tests/test_fleet_secrets_on_first_use.py. AST, not text: a docstring may
name any of these.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

_IDENTITY = "identity_file"
_CREDENTIALS = "fleet/credentials.py"
_THE_READER = "write_identity"
_AWS_FAILURE = "ProviderError"
_NOT_ANSWERED = "ParameterUnreadable"
_HELD_KEY_ANSWERS = "ParameterNotRead"


def _names_identity(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == _IDENTITY) or (
        isinstance(node, ast.Attribute) and node.attr == _IDENTITY
    )


def _raised_name(node: ast.Raise) -> str | None:
    """`E` for `raise E(...)` or `raise E`."""
    target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _handles(handler: ast.ExceptHandler, name: str) -> bool:
    if handler.type is None:
        return False
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(
        (isinstance(k, ast.Name) and k.id == name) or (isinstance(k, ast.Attribute) and k.attr == name) for k in kinds
    )


def _identity_reads(source: str) -> list[int]:
    """The line of each `<x>.read(<identity_file>, ...)` call."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "read"
        and node.args
        and _names_identity(node.args[0])
    )


def _unanswerable_aws_failures(source: str) -> list[int]:
    """The line of each `raise ParameterUnreadable(...)` inside an
    `except ProviderError` handler."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ExceptHandler) or not _handles(node, _AWS_FAILURE):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Raise) and inner.exc is not None and _raised_name(inner) == _NOT_ANSWERED:
                found.append(inner.lineno)
    return sorted(found)


def _offenders(scan, root: Path = PKG) -> list[str]:
    return [f"{rel(path, root)}:{line}" for path in modules(root) for line in scan(path.read_text())]


def test_an_ssh_identity_is_read_only_by_write_identity():
    offenders = _offenders(_identity_reads)
    assert not offenders, (
        "an ssh identity read outside Credentials.write_identity stops the command when SSM cannot be read, "
        "although the key an earlier command left in RAM would serve; call credentials.write_identity(...) "
        "and read the path it names:\n  " + "\n  ".join(offenders)
    )


def test_an_aws_failure_reading_a_parameter_is_parameter_not_read():
    offenders = _offenders(_unanswerable_aws_failures)
    assert not offenders, (
        "an AWS failure raised as ParameterUnreadable is one the key held in RAM never answers; raise "
        "ParameterNotRead:\n  " + "\n  ".join(offenders)
    )


def test_the_guards_read_the_real_package():
    """The scans find what they look for in the code as it is: the one
    reader's AWS failure is raised as ParameterNotRead, and write_identity
    catches it around its read."""
    tree = ast.parse((PKG / _CREDENTIALS).read_text())
    aws = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler) and _handles(n, _AWS_FAILURE)]
    assert aws, "no `except ProviderError` in fleet/credentials.py: the second guard reads nothing"
    assert all(
        any(
            isinstance(r, ast.Raise) and r.exc is not None and _raised_name(r) == _HELD_KEY_ANSWERS for r in ast.walk(h)
        )
        for h in aws
    )
    [reader] = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == _THE_READER]
    guarded = [
        n
        for n in ast.walk(reader)
        if isinstance(n, ast.Try)
        and any(_handles(h, _HELD_KEY_ANSWERS) for h in n.handlers)
        and any(
            isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "read"
            for s in n.body
            for c in ast.walk(s)
        )
    ]
    assert guarded, "write_identity reads the key outside a try that answers ParameterNotRead with the held key"


# --- meta-tests -------------------------------------------------------------


def test_meta_a_second_identity_reader_and_an_unanswerable_aws_failure_are_caught(tmp_path):
    """Positive: an identity read by name and by attribute, through any
    receiver, in a subpackage module; and an AWS failure raised as
    ParameterUnreadable, alone or in a tuple handler."""
    root = plant(
        tmp_path,
        {
            "fleet/probe.py": (
                "def key(pool, credentials, identity_file):\n"
                "    credentials.read(pool.identity_file, what)\n"
                "    self.credentials.read(identity_file, what, required=False)\n"
            ),
            "fleet/vault.py": (
                "def read(name):\n"
                "    try:\n"
                "        return store(name)\n"
                "    except ProviderError as exc:\n"
                "        raise ParameterUnreadable(f'{name}: {exc}') from None\n"
                "    except (ValueError, aws.ProviderError):\n"
                "        raise credentials.ParameterUnreadable(name)\n"
            ),
        },
    )
    assert _offenders(_identity_reads, root) == ["fleet/probe.py:2", "fleet/probe.py:3"]
    assert _offenders(_unanswerable_aws_failures, root) == ["fleet/vault.py:5", "fleet/vault.py:7"]


def test_meta_the_one_reader_and_its_neighbours_pass(tmp_path):
    """Negative: write_identity called with an identity, the .pub read by
    its own path, a token read, a docstring naming a read of identity_file,
    an AWS failure raised as ParameterNotRead, and an empty value raised as
    ParameterUnreadable outside any ProviderError handler."""
    root = plant(
        tmp_path,
        {
            "fleet/cloudinit.py": (
                '"""credentials.read(pool.identity_file) is not done here."""\n'
                "def keys(pool, credentials):\n"
                "    credentials.write_identity(pool.identity_file)\n"
                "    pub = Path(pool.identity_file)\n"
                "    credentials.read(str(pub), 'the public key', required=False)\n"
                "    credentials.read(pool.token_file, what)\n"
            ),
            "fleet/credentials.py": (
                "def _parameter(name):\n"
                "    try:\n"
                "        value = store(name)\n"
                "    except ProviderError as exc:\n"
                "        raise ParameterNotRead(f'{name}: {exc}') from None\n"
                "    if not value:\n"
                "        raise ParameterUnreadable(f'{name} is empty')\n"
            ),
        },
    )
    assert _offenders(_identity_reads, root) == []
    assert _offenders(_unanswerable_aws_failures, root) == []
