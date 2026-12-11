"""Structural guard: no docker command may ride the remote transport unpinned.

cassini-atty. `run_remote()` used to carry no docker addressing at all, so the
docker commands riding it — `ensure_image`'s build and `state.POLL_CMD` — landed
on whatever context the box's ssh user had active, while every `docker_cli()`
call addressed the socket this project resolves for itself. The two agreed only
by coincidence; when they stopped agreeing, a build succeeded onto one daemon
while every later lookup asked the other.

`run_remote` now pins the daemon by default, so the fix holds for anything
written normally. This guard exists for the two ways it can be undone:

  1. Passing `pin_docker=False` on a call that DOES carry a docker command. That
     socket resolver opts out to avoid recursing through its own pin and runs
     `[ -S … ]`, not Docker. The fresh Builder addresses another host and uses
     its own typed endpoint pin: only its bounded canonical-socket handshake
     and reverified --host operations qualify below. Global CLI options must
     not hide other unverified Docker commands from this check.
  2. Building a raw `ssh` argv somewhere else and bypassing the transport
     entirely.

This is a prohibition, not prose. cassini-3g8 and cassini-qay.24.3 are the same
disease at other layers, and a comment did not stop the third one.
"""

from __future__ import annotations

import ast
import re

import pytest

from tests.package_scan import modules, rel

TRANSPORT = {"_run_remote", "run_remote", "ssh"}

# A docker VERB, not the word "docker" — `docker-compose.e2e.yml`, a path like
# /var/run/docker.sock and the prose in a docstring must not match, or the guard
# becomes noise everyone learns to allowlist.
DOCKER_VERB = re.compile(
    r"(^|[\s;&|(`$])docker\s+"
    r"(?:(?:--(?:host|context|config)(?:=\S+|\s+\S+)|-H(?:\S+|\s+\S+))\s+)*"
    r"(?P<verb>[a-z][a-z-]*)",
    re.M,
)

SOURCES = modules()


def _static_text(node: ast.AST, consts: dict[str, str]) -> str | None:
    """Best-effort static text of a command expression.

    Resolves module-level constants AND f-string interpolations. Both matter:
    `state.py` passes `f"{prefix}…{POLL_CMD}"`, so a version of this that
    returned "" for an interpolation saw no docker there at all — which is how
    the first draft of the scan behind this guard missed a live instance.
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.JoinedStr):
        return "".join(_static_text(v, consts) or "" for v in node.values)
    if isinstance(node, ast.FormattedValue):
        return _static_text(node.value, consts) or "__dynamic__"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return (_static_text(node.left, consts) or "") + (_static_text(node.right, consts) or "")
    return None


def _module_consts(tree: ast.Module) -> dict[str, str]:
    out: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            text = _static_text(stmt.value, out)
            if text:
                out[stmt.targets[0].id] = text
    return out


def _callee(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _command_parts(node: ast.AST) -> list[str | ast.AST]:
    """Keep f-string data separate from shell text, so a token mentioned in
    an unrelated echo cannot stand in for the actual --host argument."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return [part for value in node.values for part in _command_parts(value)]
    if isinstance(node, ast.FormattedValue):
        return [node.value]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _command_parts(node.left) + _command_parts(node.right)
    return [node]


def _builder_endpoint_pin(tree: ast.Module, call: ast.Call, text: str) -> bool:
    """The fresh builder has its own pin; the workload-host pin would ask
    the wrong machine. Recognize only the fixed handshake and operations
    carrying its typed endpoint, with the fail-closed recheck still in place.
    No whole module/class/method exemption: adding another command still fails.
    """
    methods = [
        fn
        for cls in tree.body
        if isinstance(cls, ast.ClassDef) and cls.name == "Builder"
        for fn in cls.body
        if isinstance(fn, ast.FunctionDef)
        if any(node is call for node in ast.walk(fn))
    ]
    if len(methods) != 1:
        return False
    fn = methods[0]
    kwargs = {kw.arg: kw.value for kw in call.keywords}
    host = kwargs.get("host")
    verbs = [m.group("verb") for m in DOCKER_VERB.finditer(text)]
    if fn.name == "probe":
        return (
            isinstance(call.args[0], ast.Name)
            and call.args[0].id == "_BUILDER_PROBE"
            and isinstance(host, ast.Name)
            and host.id == "host"
            and isinstance(kwargs.get("timeout"), ast.Name)
            and kwargs["timeout"].id == "timeout"
            and verbs == ["context", "info"]
            and "endpoint=$(docker context inspect rootless --format " in text
            and 'if [ "$endpoint" != "$expected" ]; then' in text
            and "exit 78" in text
            and 'docker --host "$endpoint" info --format ' in text
        )
    verb = {"build_supervisor": "build", "check_fingerprint": "image"}.get(fn.name)
    if verb is None or verbs != [verb] or "docker --host __dynamic__ " not in text:
        return False
    if not (
        isinstance(host, ast.Attribute)
        and host.attr == "host"
        and isinstance(host.value, ast.Name)
        and host.value.id == "builder"
    ):
        return False
    typed = any(
        arg.arg == "builder" and isinstance(arg.annotation, ast.Name) and arg.annotation.id == "BuilderEndpoint"
        for arg in fn.args.args
    )
    parts = _command_parts(call.args[0])
    wanted = ast.dump(ast.parse("shlex.quote(builder.endpoint)", mode="eval").body)
    endpoint = any(
        isinstance(before, str)
        and before.endswith("docker --host ")
        and isinstance(value, ast.AST)
        and ast.dump(value) == wanted
        for before, value in zip(parts, parts[1:], strict=False)
    )
    prefix = ast.parse("refused = self._verify(builder)\nif refused is not None:\n    return refused").body
    return typed and endpoint and [ast.dump(n) for n in fn.body[:2]] == [ast.dump(n) for n in prefix]


def unpinned_docker_calls(source: str) -> list[tuple[int, str]]:
    """(line, verbs) for every remote-transport call that carries a docker
    command AND opts out of the pin."""
    tree = ast.parse(source)
    consts = _module_consts(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _callee(node) not in TRANSPORT or not node.args:
            continue
        opted_out = any(
            kw.arg == "pin_docker" and isinstance(kw.value, ast.Constant) and kw.value.value is False
            for kw in node.keywords
        )
        if not opted_out:
            continue
        text = _static_text(node.args[0], consts)
        if text and DOCKER_VERB.search(text) and not _builder_endpoint_pin(tree, node, text):
            found.append(
                (node.lineno, ", ".join(sorted({"docker " + m.group("verb") for m in DOCKER_VERB.finditer(text)})))
            )
    return found


def raw_ssh_argv(source: str) -> list[int]:
    """Lines building an `ssh` argv directly — the bypass route around the
    transport, and therefore around the pin."""
    tree = ast.parse(source)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.List)
        and node.elts
        and isinstance(node.elts[0], ast.Constant)
        and node.elts[0].value == "ssh"
    ]


class TestNoDockerCommandRidesTheRemoteTransportUnpinned:
    def test_the_tree_is_clean(self):
        offenders = {rel(p): unpinned_docker_calls(p.read_text()) for p in SOURCES}
        offenders = {k: v for k, v in offenders.items() if v}
        assert not offenders, (
            "a docker command is riding the remote transport with the daemon pin explicitly "
            f"disabled, so it lands on whatever context the box happens to have active: {offenders}"
        )

    def test_only_runtime_builds_an_ssh_argv(self):
        elsewhere = {rel(p): raw_ssh_argv(p.read_text()) for p in SOURCES if rel(p) != "runtime.py"}
        elsewhere = {k: v for k, v in elsewhere.items() if v}
        assert not elsewhere, (
            "an `ssh` argv is being built outside runtime.py, which bypasses run_remote and "
            f"therefore the daemon pin entirely: {elsewhere}"
        )


class TestTheGuardActuallyCatchesThings:
    """Negative meta-tests. A guard that cannot fail is decoration."""

    def test_it_catches_a_plain_opt_out(self):
        src = 'run_remote("docker ps -aq", pin_docker=False)\n'
        assert unpinned_docker_calls(src) == [(1, "docker ps")]

    def test_it_catches_a_command_hidden_behind_a_module_constant(self):
        """Would-be-missed. `state.POLL_CMD` is assembled once and passed by
        name; a guard reading only the call site sees a bare identifier."""
        src = 'PROBE = "ids=$(docker ps -aq); docker inspect $ids"\nrun_remote(PROBE, pin_docker=False)\n'
        assert unpinned_docker_calls(src), "a command passed by name slipped the guard"

    def test_it_catches_a_command_hidden_in_an_fstring(self):
        """Would-be-missed, and the exact false negative the first draft of this
        scan had: returning "" for an interpolation made `f"{prefix}{POLL_CMD}"`
        look docker-free."""
        src = 'CMD = "docker ps -aq"\nrun_remote(f"cd /x && {CMD}", pin_docker=False)\n'
        assert unpinned_docker_calls(src), "a command interpolated into an f-string slipped the guard"

    def test_it_catches_a_raw_ssh_argv(self):
        src = 'subprocess.run(["ssh", host(), "docker ps"])\n'
        assert raw_ssh_argv(src) == [1]

    @pytest.mark.parametrize(
        "src",
        [
            'run_remote("docker ps -aq")\n',  # pinned by default — fine
            'run_remote("find /srv -mtime -14", pin_docker=False)\n',  # not docker — fine
            'run_remote("cat /etc/docker/daemon.json", pin_docker=False)\n',  # a PATH, not a verb
            'run_remote("build docker-compose.e2e.yml", pin_docker=False)\n',  # a FILENAME, not a verb
        ],
    )
    def test_it_does_not_fire_on_what_is_allowed(self, src):
        """The other half. A guard that flags the resolver's own `[ -S … ]`
        probe, or the word "docker" inside a path, gets allowlisted into
        uselessness within a week."""
        assert unpinned_docker_calls(src) == []

    def test_the_verb_pattern_is_not_vacuous(self):
        """If DOCKER_VERB stopped matching anything, every test above that
        asserts emptiness would still pass."""
        assert DOCKER_VERB.search("cd /x && docker compose build")
        assert DOCKER_VERB.search("docker ps -aq")
        assert not DOCKER_VERB.search("/var/run/docker.sock")


@pytest.mark.parametrize("prefix", ["--host unix:///tmp/docker.sock", "--context rootless", "-H tcp://other:2375"])
def test_an_explicit_docker_option_does_not_hide_an_unverified_command(prefix):
    assert unpinned_docker_calls(f'run_remote("docker {prefix} ps -aq", pin_docker=False)')


@pytest.mark.parametrize(
    "change",
    [
        ("self._verify(builder)", "None"),
        ("builder.endpoint", "elsewhere"),
        ("host=builder.host", "host=elsewhere"),
        ("docker --host", "docker --context"),
        ("endpoint=$(docker context inspect", "endpoint=$(docker ps; docker context inspect"),
        ("timeout=timeout,", "timeout=None,"),
        (
            'f"docker --host {shlex.quote(builder.endpoint)}',
            'f"echo {builder.endpoint}; docker --host {shlex.quote(elsewhere)}',
        ),
    ],
)
def test_fresh_builder_exception_requires_the_actual_per_host_pin(change):
    source = next(p for p in SOURCES if rel(p) == "daemon.py").read_text()
    assert unpinned_docker_calls(source) == []
    before, after = change
    changed = source.replace(before, after)
    assert changed != source
    assert unpinned_docker_calls(changed), f"builder verification mutation escaped: {change}"
