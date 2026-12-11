"""cassini-5e24: a function that builds a real rsync/ssh destination address
from `host()`/`runtime.host()` (the `f"{host()}:{path}"` shape) must call
`runtime.verified_daemon()` somewhere in its own body first -- the same
precondition `push_box_copy()`'s own raw rsync call already applies, now
extended to `sync.py`'s general `_transport()`.

## The two incidents this ratchets against

1. The ORIGINAL cassini-5e24 threat: no check at all. A `REMOTE_TEST_HOST`
   that ProxyJumps to the physical, bare-metal host (a rootful daemon --
   verified_daemon()'s own structural refusal signature) reached a real
   rsync/ssh transport unguarded.
2. Tonight's incident (ae8db75, reverted as e7a9417): the WRONG fix compared
   the resolved host against a hardcoded name (`WORKLOAD_HOSTNAME ==
   "cassini-vm"`) instead. It broke `REMOTE_TEST_HOST=worker-a-vm`, a
   legitimately different, differently-named workload VM. This guard does
   NOT check for any hostname string -- it only requires that
   `verified_daemon()` (which asks the daemon that actually answers, never a
   name) is called somewhere in the same function. A future fix that
   reintroduces a hostname comparison instead of `verified_daemon()` would
   NOT satisfy this guard (see `TestTheGuardItselfIsSound`, below) and would
   correctly keep failing it.

## Why AST rather than a text scan

The disease is a STRUCTURAL fact about a function's body -- "does this
function, which builds a `{host()}:` address, also call `verified_daemon()`
anywhere in itself" -- not a single line's literal text. A text/regex scan
over one line at a time cannot see "elsewhere in the same function" at all,
and (the exact trap the FIRST version of this guard, in the reverted ae8db75
commit, fell into) can only distinguish the fixed shape from the broken one
by which FUNCTION NAME was called (`verified_host()` vs `host()`) -- which
breaks the moment a fix legitimately keeps calling `host()` itself and adds
a separate precondition call earlier in the function instead, exactly this
ticket's own actual fix shape. AST node-walking within each `FunctionDef`
is what lets this guard check the real invariant (a precondition call
present in the enclosing function) rather than a single call's surface name.

## Allowlist

Every entry is a DISPLAY function: the address string is handed to
`note()`/`print()` for a human to read, never assigned into a variable a
transport subprocess connects with. Matched by (filename, function name),
not line number, since AST already gives us that boundary for free.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# (filename, function name) -> why it is safe to build a `{host()}:` address
# without calling verified_daemon() first.
ALLOWLIST: dict[tuple[str, str], str] = {
    ("main.py", "test"): "note() banner ('BOX RUN'/'remote :') describing where a slice runs, not a transport",
    ("main.py", "reconcile"): "note() banner ('remote : {host()}:{dest}') describing status output, not a transport",
    ("main.py", "run"): "note() banner ('FULL RUN'/'remote :') describing where a run offloads, not a transport",
    ("sync.py", "describe_target"): (
        "its own docstring: display text for an operator, sourced from the SAME host() the real "
        "transport (_transport(), which DOES call verified_daemon()) already resolved elsewhere -- "
        "not a second, independent transport decision"
    ),
}


def _is_host_call(node: ast.AST) -> bool:
    """A real, argument-less `Call` naming `host()` or `runtime.host()` --
    never a string literal or a differently-named function that merely
    contains the substring "host"."""
    if not (isinstance(node, ast.Call) and not node.args and not node.keywords):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "host"
    if isinstance(func, ast.Attribute):
        return func.attr == "host" and isinstance(func.value, ast.Name) and func.value.id == "runtime"
    return False


def _host_aliases(node: ast.AST) -> set[str]:
    """Local names directly assigned a `host()`/`runtime.host()` call
    anywhere in `node`'s own body, e.g. `resolved = runtime.host()`.
    `f"{resolved}:{path}"` a few lines later is the SAME destination-address
    shape as the inline `f"{host()}:{path}"` form -- a fix (or a future
    regression) that reads the host into a local before formatting it must
    not slip this guard purely by that indirection."""
    aliases = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Assign) and _is_host_call(n.value):
            for target in n.targets:
                if isinstance(target, ast.Name):
                    aliases.add(target.id)
    return aliases


def _references_host(expr: ast.AST, aliases: set[str]) -> bool:
    if _is_host_call(expr):
        return True
    return isinstance(expr, ast.Name) and expr.id in aliases


def _is_address_shape(joined_str: ast.JoinedStr, aliases: set[str]) -> bool:
    """True when an f-string interpolates `host()`/`runtime.host()` (or a
    local alias directly assigned from one, see `_host_aliases`) immediately
    followed by a literal string starting with `:` -- the
    `f"{host()}:{path}"` rsync/ssh destination-address shape. Never true for
    `f"ssh://{host()}"` (no literal `:` follows the interpolation itself --
    it precedes it) or for `host()` interpolated with no address context at
    all (e.g. `f"... on {host()}, ..."`)."""
    values = joined_str.values
    for i, value in enumerate(values):
        if isinstance(value, ast.FormattedValue) and _references_host(value.value, aliases):
            following = values[i + 1] if i + 1 < len(values) else None
            if isinstance(following, ast.Constant) and isinstance(following.value, str):
                if following.value.startswith(":"):
                    return True
    return False


def _builds_an_address(node: ast.AST) -> bool:
    aliases = _host_aliases(node)
    return any(isinstance(n, ast.JoinedStr) and _is_address_shape(n, aliases) for n in ast.walk(node))


def _calls_verified_daemon(node: ast.AST) -> bool:
    """A call to `verified_daemon()` or `runtime.verified_daemon()` ANYWHERE
    within `node`'s own body -- the precondition `push_box_copy()` already
    applies to its own raw rsync, and `_transport()` now applies too."""
    for n in ast.walk(node):
        if not isinstance(n, ast.Call):
            continue
        func = n.func
        if isinstance(func, ast.Name) and func.id == "verified_daemon":
            return True
        if isinstance(func, ast.Attribute) and func.attr == "verified_daemon":
            return True
    return False


def offending_functions(source: str, filename: str = "<source>") -> list[str]:
    """Every function in `source` that builds a `{host()}:` address without
    also calling `verified_daemon()` somewhere in its own body, and is not
    named in `ALLOWLIST`."""
    tree = ast.parse(source, filename=filename)
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _builds_an_address(node):
            continue
        if _calls_verified_daemon(node):
            continue
        if (filename, node.name) in ALLOWLIST:
            continue
        offenders.append(f"{filename}:{node.lineno}: {node.name}()")
    return offenders


def package_offenders(root: Path = PKG) -> list[str]:
    offenders: list[str] = []
    for path in modules(root):
        offenders += offending_functions(path.read_text(), filename=rel(path, root))
    return offenders


def test_no_function_builds_an_unverified_host_address():
    offenders = package_offenders()
    assert offenders == [], (
        f"{offenders}\n\nA function that builds an rsync/ssh destination address from host()/"
        f"runtime.host() (the f'{{host()}}:{{path}}' shape) must call runtime.verified_daemon() "
        f"somewhere in its own body first -- cassini-5e24. If this really is a display-only banner, "
        f"name it in this test's own ALLOWLIST with why."
    )


def test_the_allowlist_only_shrinks():
    assert len(ALLOWLIST) <= 4, f"allowlist grew past its cassini-5e24 baseline: {ALLOWLIST}"


def test_the_allowlist_entries_are_named_with_reasons():
    assert all(ALLOWLIST.values()), "an allowlist entry is listed without saying why"


class TestTheGuardItselfIsSound:
    """Positive + negative meta-tests. This guard is AST-shape-based, not
    regex -- there is no regex to slip past (see the module docstring's "Why
    AST rather than a text scan"), so pos+neg suffice, matching the same
    carve-out this codebase's other AST-based guards
    (tests/test_guards_no_execvp_salesagent_remote_run.py,
    tests/test_guards_push_box_copy_stub_required.py) already use."""

    def test_an_unguarded_address_using_the_bare_host_form_is_caught(self):
        """The unqualified `host()` form (imported directly, `main.py`'s own
        banner style) -- would be just as dangerous if one of these ever fed
        a real transport instead of a note() string."""
        source = """
def _transport(local, remote, push):
    addressed = f"{host()}:{remote}"
    return ["-e", "ssh", local, addressed]
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py:2: _transport()"]

    def test_an_unguarded_address_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2). The allowlist names a
        module by its path inside the package, so sync.py's display banner
        does not license a fleet function of the same name."""
        source = 'def describe_target(dest):\n    return f"{host()}:{dest}"\n'
        root = plant(tmp_path, {"sync.py": source, "fleet/sync.py": source})

        assert package_offenders(root) == ["fleet/sync.py:1: describe_target()"]

    def test_an_unguarded_address_using_the_qualified_form_is_caught(self):
        """`runtime.host()` -- this ticket's own actual pre-fix shape."""
        source = """
def _transport(local, remote, push):
    addressed = f"{runtime.host()}:{remote}"
    return ["-e", "ssh", local, addressed]
"""
        assert offending_functions(source, filename="buggy2.py") == ["buggy2.py:2: _transport()"]

    def test_a_hardcoded_hostname_comparison_does_not_satisfy_the_guard(self):
        """Tonight's OWN incident shape (ae8db75): comparing the resolved
        host against a hardcoded name, instead of calling verified_daemon(),
        must NOT clear this guard -- it is not the fix this ticket wants, and
        a future attempt reintroducing it must keep failing here too."""
        source = """
def _transport(local, remote, push):
    resolved = runtime.host()
    if resolved != WORKLOAD_HOSTNAME:
        raise HostRefused(resolved)
    addressed = f"{resolved}:{remote}"
    return ["-e", "ssh", local, addressed]
"""
        assert offending_functions(source, filename="wrong_fix.py") == ["wrong_fix.py:2: _transport()"]

    def test_calling_verified_daemon_first_clears_it(self):
        """The actual fix's own shape: `runtime.verified_daemon()` called
        anywhere in the function before the address is built."""
        source = """
def _transport(local, remote, push):
    runtime.verified_daemon()
    addressed = f"{runtime.host()}:{remote}"
    return ["-e", "ssh", local, addressed]
"""
        assert offending_functions(source, filename="fixed.py") == []

    def test_calling_bare_verified_daemon_also_clears_it(self):
        """`from cassini.runtime import verified_daemon` -- the unqualified
        call form, same as `_calls_verified_daemon`'s bare-Name branch."""
        source = """
def _transport(local, remote, push):
    verified_daemon()
    addressed = f"{host()}:{remote}"
    return ["-e", "ssh", local, addressed]
"""
        assert offending_functions(source, filename="fixed2.py") == []

    def test_a_display_only_banner_named_in_the_allowlist_is_not_flagged(self):
        source = """
def describe_target(dest):
    return dest if runtime.on_workload_host() else f"{runtime.host()}:{dest}"
"""
        assert offending_functions(source, filename="sync.py") == []

    def test_the_allowlist_matches_by_function_name_not_file_position(self):
        """A differently-positioned (or differently-worded) body under the
        SAME allowlisted (filename, function name) pair is still cleared --
        the allowlist keys on identity, not on today's exact source text."""
        source = """
def describe_target(dest):
    # a hypothetical future reformatting of the same function
    if runtime.on_workload_host():
        return dest
    return f"{runtime.host()}:{dest}"
"""
        assert offending_functions(source, filename="sync.py") == []

    def test_a_host_call_with_no_address_context_is_not_flagged(self):
        """`f"... on {host()}, ..."` -- host() interpolated with no `:`
        literal immediately after it -- is not a transport address at all."""
        source = """
def note_banner():
    note(f" on {host()}, NOT this Mac.")
"""
        assert offending_functions(source, filename="banner.py") == []

    def test_ssh_scheme_prefix_form_is_not_flagged(self):
        """`f"ssh://{host()}"` -- the literal precedes the interpolation, not
        the reverse; not the `{host()}:path` shape this guard targets. This
        is `runtime.py::_box_docker_endpoint()`'s own real shape, already
        covered by verified_daemon()'s existing blanket precondition
        elsewhere, not by this guard."""
        source = """
def _box_docker_endpoint():
    return f"ssh://{host()}"
"""
        assert offending_functions(source, filename="runtime.py") == []

    def test_the_real_fixed_transport_function_is_never_flagged(self):
        """The actual, current post-fix cassini/sync.py::_transport() body --
        must not be a false positive, or this guard would block the very fix
        it exists to protect."""
        source = """
def _transport(local, remote, push):
    if runtime.on_workload_host():
        return [local, remote] if push else [remote, local]
    runtime.verified_daemon()
    hop = ["-e", _RSYNC_SSH]
    addressed = f"{runtime.host()}:{remote}"
    return [*hop, local, addressed] if push else [*hop, addressed, local]
"""
        assert offending_functions(source, filename="sync.py") == []
