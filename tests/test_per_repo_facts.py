"""A repo's facts come from that repo, and they reach the box on ONE argv.

Written BEFORE the extraction and kept in that tense on purpose: it states the
problem these tests were built to hold closed, and the goldens below are only
readable if you know what they were protecting. Nothing here describes the code
as it stands now.

Nine salesagent-specific facts WERE compiled into this tool: the suite
vocabulary (main.py SUITE_ENV and resolve's path heuristics), the id prefix
(`sa-`), the compose file and service that build the test image
(docker-compose.e2e.yml / `tests`), the sidecar's credentials and image
(lifecycle.PG_USER/PG_PASS/PG_IMAGE/PG_TMPFS_SIZE), and the marker files that
gate `cassini prime`. A second repo cannot use any of it. agent-stark, sitting
on the WRONG HOST because it kept its own hand-rolled offload, is the case that
proves the cost: its ci.mk has sync and exec and nothing else — no run identity,
no status, no kill that actually stops the remote pytest — and it is duplicated
only because saci hardcodes someone else's repo.

Two properties are worth pinning, and the second one is where the feature is
easy to half-build:

1. **salesagent's argv does not move.** The extraction is a refactor for the
   only repo using this today, so the gate is byte-identical docker argv rather
   than a passing suite: deterministic, offline, and it fails on the value that
   changed rather than on a suite that went red for some other reason.

2. **The profile is BI-MODAL, and both halves must arrive.** The client half
   (which suite, which id, which command) is resolved on the Mac. The box half
   (build this compose file's service, start THIS database image, set THESE env
   vars) executes inside the supervisor container — cassini-llw put
   ensure_image/ensure_sidecar back on the supervisor's side of the wire, and
   the box has no checkout, no config dir and no way to read a file the client
   read. So those values must RIDE THE SUPERVISOR ARGV, exactly as
   --worktree/--branch/--slice-suite already do for the same reason. A profile
   that only reaches the Mac passes half the tests and builds the wrong image.

Both legs are driven through the real surfaces: `cassini test` for the client,
and `cassini-supervisor`'s own argv parser for the box — fed the argv the client
actually produced, not a hand-written one. That pairing is the round trip. If a
fact is dropped anywhere between typing the command and the daemon receiving a
container, one of these two goldens changes.

Offline throughout. A real `docker` executable on PATH records the exact argv it
was handed (the same trick as tests/test_lifecycle.py and
tests/test_runtime_transport.py), CASSINI_LOCAL=1 selects the box-native
transport so nothing opens an ssh connection, and REMOTE_TEST_BASE puts the slot
semaphore in tmp_path. Nothing here reaches a network or a daemon.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import images, lifecycle, main, model, runtime, supervisor
from tests import conftest

# ---------------------------------------------------------------------------
# Builders. Test data is built here and nowhere else, so the shape of a profile
# is stated once — if the loader spells a key differently, this is the only
# thing that changes and every assertion below still means what it says.
# ---------------------------------------------------------------------------

# The three files main.py:104 already fingerprints a salesagent checkout with,
# and the same three the shipped profile is selected by. salesagent itself is a
# PUBLIC repo that cannot carry this private tool's config, so its profile lives
# with cassini and is matched by these markers — one file for ~110 worktrees.
SALESAGENT_MARKERS = ("run_all_tests.sh", "docker-compose.e2e.yml", "tests/conftest_db.py")

# agent-stark's real facts, read out of that repo: .devcontainer/docker-compose.yml
# service `app`, pgvector on tmpfs, a DSN the app reads from the environment, and
# marker-based suites (`-m "not slow and not e2e"`) rather than per-suite
# directories. Its image bakes a venv for a LOGIN shell and expects to be cd'd
# into the workdir, which is why its command is a full template rather than an
# argument list appended to `pytest`.
AGENT_STARK_PROFILE = """\
[tool.cassini]
id_prefix = "as-"
compose_file = ".devcontainer/docker-compose.yml"
service = "app"
command = ["bash", "-lc", "cd {workdir} && uv run pytest {args}"]
needs_db = ["all"]

[tool.cassini.suites]
fast = "-m 'not slow and not e2e'"
all = ""

[tool.cassini.env]
STARK_POSTGRES_DSN = "postgresql://stark:starkdev@postgres:5432/stark"

[tool.cassini.db]
image = "pgvector/pgvector:pg16"
user = "stark"
password = "starkdev"
db = "stark"
tmpfs_size = "10g"
"""

# cassini-ufe3: the SAME facts, plus `run_command` -- a SEPARATE, narrower
# fixture rather than adding the field to AGENT_STARK_PROFILE above, because
# TestCassiniRunIsProfileDriven::test_a_repo_with_no_run_command_is_refused
# depends specifically on agent-stark's shipped profile NOT declaring one.
# `run_command` must sit inside the `[tool.cassini]` table (before the next
# table header), same ordering constraint salesagent.toml's own comment
# documents.
AGENT_STARK_PROFILE_WITH_RUN_COMMAND = AGENT_STARK_PROFILE.replace(
    'needs_db = ["all"]',
    'needs_db = ["all"]\nrun_command = ["./run-stark-tests.sh"]',
)

# cassini-evp3: the measured bug's own shape, ported onto agent-stark rather than
# salesagent -- a name this SECOND repo's own test infra already wired (its own
# tox.ini pass_env/compose file, in the real report) but FORWARD_ENV's hardcoded
# nine never heard of. `forward_env` declares it in the same [tool.cassini]
# table `run_command` already sits in, same ordering constraint.
AGENT_STARK_PROFILE_WITH_FORWARD_ENV = AGENT_STARK_PROFILE_WITH_RUN_COMMAND.replace(
    'needs_db = ["all"]',
    'needs_db = ["all"]\nforward_env = ["PYTEST_WORKER_PROFILE"]',
)


def make_repo(parent: Path, name: str, *, files: tuple[str, ...] = (), profile: str = "") -> Path:
    """A git worktree on disk. The repo IS the input to every path under test.

    Real `git init`, because repo_root(), worktree_name() and current_branch()
    all shell out to git and a stubbed repo would prove nothing about them.
    """
    root = parent / name
    root.mkdir(parents=True)
    for rel in files:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("")
    if profile:
        (root / ".cassini.toml").write_text(profile)
    # env=conftest.scrubbed_git_env() -- defense-in-depth (cassini-ux57) against
    # the GIT_DIR-leak class of bug: a pre-commit hook's own GIT_DIR/GIT_INDEX_FILE
    # inherited here would make this `git init` reinitialise the REAL repo instead
    # of `root` (cassini-84, ad6a895 fixed the hook-level cause; this is the
    # test-side follow-up so these calls stay safe regardless of what invoked them).
    git_env = conftest.scrubbed_git_env()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=git_env)
    # Billing metadata reads the caller's Git identity. The commit's -c below
    # does not persist it, so pin this repo's identity instead of inheriting
    # the operator's global user.email in every supervisor argv.
    subprocess.run(
        ["git", "config", "--local", "user.email", "tester@cassini.test"],
        cwd=root,
        check=True,
        env=git_env,
    )
    # Named explicitly, and committed: `git init`'s default branch differs by git
    # version and by the user's own config, and an UNBORN branch reads as
    # detached — so a repo with no commit would drop the branch label that every
    # run carries in reality.
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=root, check=True, env=git_env)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=git_env)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init", "--allow-empty"],
        cwd=root,
        check=True,
        env=git_env,
    )
    return root


def salesagent_repo(parent: Path) -> Path:
    """A salesagent checkout, carrying no config of its own."""
    return make_repo(parent, "salesagent-1210", files=SALESAGENT_MARKERS)


def agent_stark_repo(parent: Path) -> Path:
    """The second consumer, declaring its own facts in its own tree."""
    return make_repo(parent, "agent-stark", files=(".devcontainer/docker-compose.yml",), profile=AGENT_STARK_PROFILE)


def agent_stark_repo_with_run_command(parent: Path) -> Path:
    """agent-stark, but with `run_command` declared -- the shape cassini-txgi.3's
    own acceptance needs: a full run that relies on cassini's own needs_db/env
    machinery, not a self-sufficient wrapper script like salesagent's."""
    return make_repo(
        parent,
        "agent-stark-full-run",
        files=(".devcontainer/docker-compose.yml",),
        profile=AGENT_STARK_PROFILE_WITH_RUN_COMMAND,
    )


def agent_stark_repo_with_forward_env(parent: Path) -> Path:
    """agent-stark, declaring a caller-set tuning knob of its OWN (cassini-evp3):
    a name FORWARD_ENV's hardcoded nine never heard of, wired through this
    repo's own `forward_env` rather than salesagent's."""
    return make_repo(
        parent,
        "agent-stark-forward-env",
        files=(".devcontainer/docker-compose.yml",),
        profile=AGENT_STARK_PROFILE_WITH_FORWARD_ENV,
    )


# ---------------------------------------------------------------------------
# The box, faked at the process boundary.
# ---------------------------------------------------------------------------


class Box:
    """A real `docker` on PATH that records the exact argv it received.

    Argv, not a flattened string: `bash -lc "cd x && pytest"` is ONE argument,
    and a golden that cannot tell that apart from three arguments would pass on
    a command that could never run.

    Beside each call, the value docker's own environment held for each bare
    `-e NAME` of its argv, which is how a forwarded variable reaches a
    container without its value on any argv (cassini-ud13).
    """

    def __init__(self, log: Path) -> None:
        self._log = log
        self._env_log = log.with_name(log.name + ".env")

    def calls(self) -> list[list[str]]:
        if not self._log.exists():
            return []
        out: list[list[str]] = []
        for chunk in self._log.read_text().split("\x00CALL\x00"):
            argv = [a for a in chunk.split("\x00ARG\x00") if a]
            if argv:
                out.append(argv)
        return out

    def environments(self) -> list[dict[str, str]]:
        """Per call, in `calls()` order: NAME -> the value docker's
        environment held, for each bare `-e NAME` of its argv."""
        if not self._env_log.exists():
            return []
        out: list[dict[str, str]] = []
        for chunk in self._env_log.read_text().split("\x00CALL\x00")[1:]:
            out.append(dict(p.split("=", 1) for p in chunk.split("\x00ENV\x00") if p))
        return out

    def env_of(self, *verb: str) -> dict[str, str]:
        """What docker's environment held for the bare `-e NAME` words of the
        first call starting with `verb`; empty when there is none."""
        for argv, env in zip(self.calls(), self.environments(), strict=True):
            if tuple(argv[: len(verb)]) == verb:
                return env
        return {}

    def reset(self) -> None:
        self._log.unlink(missing_ok=True)
        self._env_log.unlink(missing_ok=True)


@pytest.fixture
def box(tmp_path, monkeypatch) -> Box:
    """Everything faked here is an EXTERNAL: the daemon, this machine's identity,
    and cassini's own supervisor image.

    - `docker` is a real executable on PATH, so the argv asserted is the argv the
      daemon would have received. `image inspect` and `network inspect` fail so
      the build and network-create paths are taken; everything else succeeds with
      empty output, which reads as "no containers, no networks".
    - uid:gid and the docker socket's group are properties of the MACHINE. They
      are resolved by identity.py from `id -u` / `stat`, so a golden containing
      them would be a golden about this laptop.
    - _assert_image_matches_source rebuilds cassini's OWN supervisor image. Its
      argv carries this checkout's absolute path and a fingerprint that moves
      with every source edit — including the edit this file exists to gate.
    """
    log = tmp_path / "docker-argv.log"
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake = fake_bin / "docker"
    fake.write_text(
        "#!/bin/sh\n"
        '{ printf "\\000CALL\\000"; for a in "$@"; do printf "%s\\000ARG\\000" "$a"; done; } '
        '>> "$CASSINI_TEST_DOCKER_LOG"\n'
        "# Each bare `-e NAME`: the value this process's environment holds for it.\n"
        '{ printf "\\000CALL\\000"; prev=; for a in "$@"; do\n'
        '    if [ "$prev" = "-e" ]; then case "$a" in *=*) ;; *) eval "v=\\${$a-}";'
        ' printf "%s=%s\\000ENV\\000" "$a" "$v" ;; esac; fi; prev=$a; done; } '
        '>> "$CASSINI_TEST_DOCKER_LOG.env"\n'
        "# The network is absent (so it is created). Everything else succeeds\n"
        "# and reports nothing running.\n"
        "#\n"
        "# `image inspect` succeeds with a bare .Id and NO Config.Labels\n"
        "# (cassini-unhj): ensure_image() reads this SAME plain, unformatted\n"
        "# shape TWICE now -- once before a rebuild (lifecycle.stamped_fingerprint(),\n"
        "# which must keep reading no cassini.src-fingerprint label so the\n"
        "# image still looks absent/stale and IS built, matching this\n"
        '# fixture\'s own "the image is absent" contract above) and once\n'
        "# after (images.confirm_image_digest(), which needs a real .Id to confirm\n"
        "# against or ensure_image() now refuses outright). A bare success\n"
        "# with no Labels answers both truthfully in one case arm.\n"
        'case "$1 $2" in\n'
        '  "image inspect") printf \'[{"Id":"sha256:%s"}]\' '
        f"'{'a' * 64}'"
        " ;;\n"
        '  "network inspect") exit 1 ;;\n'
        "esac\n"
        "exit 0\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("CASSINI_LOCAL", "1")  # box-native transport: no ssh hop
    monkeypatch.setenv("CASSINI_TEST_DOCKER_LOG", str(log))
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    monkeypatch.setenv("REMOTE_TEST_BASE", str(tmp_path / "runs"))
    monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
    monkeypatch.setattr(lifecycle.getpass, "getuser", lambda: "tester")
    # cassini-unhj: the real function now returns the CONFIRMED DIGEST
    # (identity roadmap step 4), launched by `start_run()`'s argv in place of
    # the mutable SUPERVISOR_IMAGE tag -- returning the TAG itself here keeps
    # `cassini_supervisor()`'s own `lifecycle.SUPERVISOR_IMAGE in client_argv`
    # lookup below true, since this fixture is not testing digest confirmation.
    monkeypatch.setattr(images, "assert_image_matches_source", lambda *a, **k: lifecycle.SUPERVISOR_IMAGE)
    # cassini-98u1: start_run() also calls sync_mod.push_box_copy(), whose
    # `root` now resolves via srccache.resolved_source_root() -- a real git
    # clone/fetch against a SHARED, machine-wide cache dir
    # (~/.cache/cassini/src). Left unstubbed, concurrent xdist workers each
    # running this fixture race each other's git operations on that one
    # directory (observed: an intermittent "no supervisor was launched"
    # under -n auto, gone in isolation) -- the same class of shared-resource
    # hazard cassini-0t68 already stubbed push_box_copy() for elsewhere, one
    # layer deeper now that the function's own root resolution reaches out
    # too.
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
    # Defense-in-depth, not a golden this file is about: `os.execvp` REPLACES
    # the current process image — a real `salesagent-remote-run` on this
    # machine's PATH (cassini-59s.1's own subject) would hijack the pytest
    # worker itself rather than raise, discarding every result pytest would
    # otherwise report and running whatever that script does for real. A test
    # that reaches this must fail loudly here instead.
    monkeypatch.setattr(
        main.os,
        "execvp",
        lambda *a, **k: pytest.fail(f"os.execvp() would have replaced this process: {a!r}"),
    )
    # `cassini test`'s own preflight, warn_if_a_full_run_is_in_flight(), polls
    # the box for a genuinely UNRELATED reason (cassini-ufr) before this
    # file's own client leg ever runs -- reached via state.list_runs() ->
    # runtime.run_remote(POLL_CMD), a real call none of this file's goldens
    # are about. CASSINI_LOCAL=1 above routes it through the fake `docker` on
    # PATH rather than a network hop, but it is still a real call to the
    # transport this ticket keeps out of the fast batch, so stub the poll
    # itself with an empty, fully-healthy reply.
    monkeypatch.setattr(
        main.state,
        "list_runs",
        lambda *a, **k: model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=0,
            observed_at=None,
            runs={},
        ),
    )
    return Box(log)


# ---------------------------------------------------------------------------
# Drivers. Each leg goes in through the surface that owns it.
# ---------------------------------------------------------------------------


def cassini_test(box: Box, repo: Path, monkeypatch, *args: str):
    """`cassini test ...`, from inside a worktree. The client leg, end to end."""
    box.reset()
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(main.app, ["test", *args])
    return result, box.calls()


def cassini_run(box: Box, repo: Path, monkeypatch, *args: str):
    """`cassini run ...`, from inside a worktree. The client leg, end to end.

    Mirrors `cassini_test` exactly: same fixture, same invocation shape, same
    `box.calls()` capture — `run` and `test` differ only in the command they
    hand `lifecycle.launch()` (cassini-59s.1), and the test harness reflects
    that rather than inventing a second one.
    """
    box.reset()
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(main.app, ["run", "--detach", *args])
    return result, box.calls()


def _local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
    """Exactly what `runtime.run_remote()` itself does under CASSINI_LOCAL=1 —
    `["bash", "-c", cmd]`, nothing else (see runtime.py:120). Standing in for
    the real, imported-by-name `lifecycle.run_remote` (cassini-ufr) and
    `daemon.run_remote` (which carries `ensure_image()`'s box-side build since
    cassini-ry7g.6) rather than letting them run for real: the `box` fixture
    already forces the local branch via CASSINI_LOCAL=1, so this changes no
    behaviour the box-leg goldens below observe -- `ensure_image()`'s `docker
    compose build` still reaches the fake `docker` on PATH with the identical
    argv -- it only keeps the call off the real run_remote() this ticket is
    about.
    """
    if stream:
        return subprocess.run(["bash", "-c", cmd], check=check, input=input)
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=check, input=input)


def cassini_supervisor(box: Box, client_argv: list[str], monkeypatch):
    """The BOX leg, fed the argv the client actually built.

    Handing this the client's own argv is what makes the pair a round trip: if a
    box-side fact never crossed the wire, the supervisor cannot know it, and no
    amount of care on the Mac can put it back.
    """
    if lifecycle.SUPERVISOR_IMAGE not in client_argv:
        pytest.fail(f"the client never launched a supervisor: {client_argv}")
    tail = client_argv[client_argv.index(lifecycle.SUPERVISOR_IMAGE) + 1 :]
    # Preparing the run directory chmods a tree and writes to the caller's GLOBAL
    # git config. It is environment plumbing, unrelated to the profile.
    monkeypatch.setattr(supervisor, "prepare_run_dir", lambda *a, **k: None)
    monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
    monkeypatch.setattr(sys, "argv", ["cassini-supervisor", *tail])
    box.reset()
    with pytest.raises(SystemExit):
        supervisor.main()
    return box.calls()


def one(calls: list[list[str]], *verb: str) -> list[str] | None:
    """The single call starting with these words, or None. Never raises.

    A missing call is a fact about the behaviour and belongs in an assertion
    message, not in a StopIteration three frames up.
    """
    found = [c for c in calls if tuple(c[: len(verb)]) == verb]
    return found[0] if found else None


def value_of(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def command_tail(argv: list[str]) -> list[str]:
    """What the supervisor was told to run: everything after the `--`."""
    return argv[argv.index("--") + 1 :] if "--" in argv else []


def scrub(calls: list[list[str]], *, paths: dict[str, str], wid: str, run_id: str) -> list[list[str]]:
    """Replace what is per-invocation by construction, keep everything else.

    Six things cannot be literal in a golden: the tmp paths, the worktree hash
    (sha1 of a tmp path), the run id (a uuid), the expiry (now + a TTL),
    (cassini-ld28) `ensure_image()`'s own content fingerprint of the salesagent
    fixture's build context, and (cassini-rmo4.2) the slice's `--cidfile`, a
    file in a temporary directory of the supervisor's own. The id PREFIX
    survives scrubbing deliberately — it is a profile fact, and a scrubber
    that erased it would hide the change this ticket makes.
    """
    out = []
    for argv in calls:
        row = []
        for i, arg in enumerate(argv):
            if i and argv[i - 1] == "--cidfile":
                row.append("<cidfile>")
                continue
            a = arg
            for path, name in sorted(paths.items(), key=lambda kv: -len(kv[0])):
                a = a.replace(path, name)
            a = a.replace(wid, f"{wid[:-8]}<hash>").replace(run_id, "<run-id>").replace(run_id[:8], "<run8>")
            a = re.sub(r"(cassini\.expires-at=)\S+", r"\1<expires>", a)
            a = re.sub(r"(cassini\.src-fingerprint=)\S+", r"\1<fp>", a)
            row.append(a)
        out.append(row)
    return out


def scrubbed_legs(box: Box, repo: Path, tmp_path, monkeypatch, *args: str):
    """Both legs of one `cassini test` invocation, ready to compare."""
    result, client = cassini_test(box, repo, monkeypatch, *args)
    run = one(client, "run", "-d")
    assert run is not None, f"cassini test launched no supervisor (exit={result.exit_code})\n{result.output}"
    wid, run_id = value_of(run, "--wid"), value_of(run, "--run-id")
    assert wid and run_id, f"the supervisor argv names no worktree/run: {run}"
    boxed = cassini_supervisor(box, run, monkeypatch)
    paths = {str(repo): "<repo>", str(tmp_path / "runs"): "<runs>", str(tmp_path): "<tmp>"}
    return (
        scrub([run], paths=paths, wid=wid, run_id=run_id)[0],
        scrub(boxed, paths=paths, wid=wid, run_id=run_id),
    )


# ---------------------------------------------------------------------------
# The goldens: what salesagent's own commands build TODAY, captured from a real
# run of this harness before the extraction. Every literal in them is a value
# this ticket moves into a profile, so nothing here can change by accident.
#
# The suite keyword is substituted rather than written out three times: it is
# the ONLY thing that differs between `cassini test unit`, `integration` and
# `bdd` today, and three near-identical 70-line copies would obscure exactly
# that. Whether a suite gets a database is stated per suite, not derived.
# ---------------------------------------------------------------------------

SUITES_TODAY = {"unit": False, "integration": True, "bdd": True}


def golden_client(suite: str) -> list[str]:
    """The supervisor `docker run` argv `cassini test <suite>` builds today."""
    return [
        "run", "-d",
        "--name", "sa-<hash>-supervisor-<run8>",
        "--pids-limit", "4096",
        "--label", "cassini.owner=cassini",
        "--label", "cassini.role=supervisor",
        "--label", "cassini.wid=sa-<hash>",
        "--label", "cassini.worktree=salesagent-1210",
        "--label", "cassini.expires-at=<expires>",
        "--label", "cassini.run-id=<run-id>",
        "--label", "cassini.by=tester",
        # Billing metadata is deliberately additive. Keep its exact labels in
        # the full argv golden, independent of the existing Unix `by` label.
        "--label", "cassini.project=salesagent",
        "--label", "cassini.initiator=u-15985888ccce766153207b8f4b540220b84080818ff2cb9bf428b09c7e53",
        "--label", "cassini.billing-identity=tester@cassini.test",
        "--label", "cassini.workdir=<repo>",
        # AMENDED again (cassini-qay.6), on the same terms as the --compose-file
        # block below: the MECHANISM is new, every VALUE in it is salesagent's
        # own, and it is asserted here rather than in the source.
        #
        # WHICH SERVICES MATTER. A container healthcheck says whether one
        # process is responsive; the operator's question is what the run is
        # doing, and twice in one day a PASSING run was shown as
        # `⚠ UNHEALTHY …` because a busy sidecar failed an aggressive probe.
        # Only the repo knows which of its services carry a run, so it declares
        # them and the statement rides the supervisor's labels — not its argv,
        # because the supervisor has no use for it and the DISPLAY does.
        # SPACE-separated: state.reap_candidates splits the whole label
        # blob on commas.
        "--label", "cassini.required-services=adcp-server server proxy tls-proxy",
        # AMENDED once more (cassini-os0), on the same terms: model.py's own
        # _PROVISIONING_PREFIXES was the ninth salesagent fact written into the
        # tool, and it is these seven names verbatim. It is a SECOND label
        # rather than a second reading of the one above because the questions
        # differ — the three names here that are missing above are missing on
        # purpose, their probes go amber on healthy work, and a database coming
        # up is still what "coming up" looks like.
        "--label",
        "cassini.provisioning-services=adcp-server server proxy tls-proxy creative-agent creative-pg postgres",
        "--label", "cassini.branch=main",
        "--label", "cassini.kind=test",
        "--network", "host",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        # DOCKER_HOST, container-wide: the mount alone only reaches cassini's own
        # docker_cli calls, which resolve _sock explicitly. Everything else the
        # supervisor spawns — the app repo's own build scripts among them —
        # invokes plain `docker` and gets the CLI's compiled-in default. Under
        # rootful that default equals _sock so the gap was invisible; it is not
        # invisible under rootless, where a bare `docker build` inside the
        # supervisor failed reaching for /var/run/docker.sock while the real
        # socket sat one directory over (found running cassini-qay.24.3).
        "-e", "DOCKER_HOST=unix:///var/run/docker.sock",
        "-v", "<runs>:<runs>",
        "-v", "<tmp>:<tmp>",
        "-w", "<repo>",
        "-e", "HOME=<repo>",
        "-e", "UV_CACHE_DIR=<runs>/.uv-cache",
        "-e", "XDG_CACHE_HOME=<runs>/.cache",
        # cassini-0mz: the supervisor states outright that it IS on the workload
        # host rather than letting on_workload_host() infer it from a hostname
        # match that only ever covered the one guest that existed when it was
        # written.
        "-e", "CASSINI_LOCAL=1",
        # cassini-ockg: the daemon identity the CLIENT already verified before
        # this container existed, threaded in so the supervisor's own first
        # daemon-touching call checks itself against the SAME identity rather
        # than forming an independent opinion from inside the box.
        "-e", "CASSINI_EXPECTED_DAEMON=cassini-test-daemon",
        "cassini-supervisor",
        "--run-id", "<run-id>",
        "--wid", "sa-<hash>",
        "--base", "<runs>",
        "--workdir", "<repo>",
        # From the constant, not a literal: this golden exists to catch a VALUE
        # changing by accident, and a hardcoded 2 here made it fail when the
        # four scattered copies of the slot cap were collapsed into one.
        "--max-parallel", str(lifecycle.DEFAULT_MAX_PARALLEL),
        "--worktree", "salesagent-1210",
        "--branch", "main",
        "--slice-suite", suite,
        # AMENDED during implementation, deliberately and with the reason here.
        #
        # As first written this golden ended at --slice-suite: "salesagent's argv
        # does not move." But TestTheBoxSideFactsRideTheSupervisorArgv in this
        # same file REQUIRES the box-side facts to travel on this argv, because
        # the supervisor container has no checkout to read a profile from. The
        # two classes cannot both hold literally, and the box-side one is right:
        # a profile that stops at the client builds the wrong image.
        #
        # So the guarantee is restated where it actually lives. The argv gains
        # these flags — the MECHANISM — and every VALUE in them is salesagent's
        # existing constant, asserted here rather than in the source. If any of
        # postgres:17-alpine, adcp_user, docker-compose.e2e.yml or `tests`
        # changes, this fails, which is the regression the golden was for.
        "--compose-file", "docker-compose.e2e.yml",
        "--service", "tests",
        *(
            ["--no-db"]
            if not SUITES_TODAY[suite]
            else [
                "--db-image", "postgres:17-alpine",
                "--db-user", "adcp_user",
                "--db-password", "secure_password_change_me",
                "--db-name", "adcp",
                "--db-tmpfs", "10g",
            ]
        ),
        # The slice env rides here too, one --repo-env per pair, sorted — same
        # reason the box-side facts do: the supervisor container has no checkout
        # and cannot read a profile. Written out with its conditional visible
        # rather than regenerated (cassini-qay.11).
        "--repo-env", "ADCP_AUTH_TEST_MODE=true",
        "--repo-env", "ADCP_TESTING=true",
        *(["--repo-env", "BDD_E2E_ENABLED=false"] if suite == "bdd" else []),
        "--repo-env", "ENCRYPTION_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        "--repo-env", "GEMINI_API_KEY=test_key",
        "--repo-env", "PYTHONPYCACHEPREFIX=/tmp/pycache",
        "--suite", suite,
        "--", "pytest",
        # cassini-c9w.1: a slice's own args now reach the direct-pytest path
        # too (not just the templated one), so a slice matches what tox's
        # real [testenv:*] command actually selects for that suite — unit
        # includes tests/harness/ alongside tests/unit/ (tox runs both
        # together), integration excludes skip_ci and disables pytest-randomly
        # (tox's own -m/-p), matching cassini/profiles/salesagent.toml.
        *(
            ["tests/unit", "tests/harness"]
            if suite == "unit"
            else ["tests/integration", "-m", "not skip_ci", "-p", "no:randomly"]
            if suite == "integration"
            else [f"tests/{suite}"]
        ),
    ]  # fmt: skip


# The warm per-worktree database, provisioned as one unit with its network.
GOLDEN_SIDECAR: list[list[str]] = [
    ["ps", "-q", "-f", "name=^sa-<hash>-pg$"],
    ["rm", "-f", "sa-<hash>-pg"],
    ["network", "inspect", "sa-<hash>-net", "--format", '{{index .Labels "cassini.owner"}}'],
    [
        "network", "create",
        "--label", "cassini.owner=cassini",
        "--label", "cassini.role=net",
        "--label", "cassini.wid=sa-<hash>",
        "--label", "cassini.worktree=salesagent-1210",
        "--label", "cassini.expires-at=<expires>",
        "sa-<hash>-net",
    ],
    [
        "run", "-d",
        "--name", "sa-<hash>-pg",
        "--network", "sa-<hash>-net",
        "--network-alias", "postgres",
        "--label", "cassini.owner=cassini",
        "--label", "cassini.role=sidecar",
        "--label", "cassini.wid=sa-<hash>",
        "--label", "cassini.worktree=salesagent-1210",
        "--label", "cassini.expires-at=<expires>",
        "--pids-limit", "4096",
        "--memory", "4g",
        "-e", "POSTGRES_USER=adcp_user",
        "-e", "POSTGRES_PASSWORD=secure_password_change_me",
        "-e", "POSTGRES_DB=adcp",
        "--tmpfs", "/var/lib/postgresql/data:size=10g",
        "postgres:17-alpine",
        "postgres", "-c", "max_connections=300",
    ],
    [
        "exec", "sa-<hash>-pg", "sh", "-c",
        "for i in $(seq 1 30); do pg_isready -U adcp_user >/dev/null 2>&1 && break; sleep 1; done",
    ],
]  # fmt: skip


def golden_box(suite: str, *, database: bool) -> list[list[str]]:
    """Every docker command the supervisor issues for that slice, in order."""
    return [
        ["image", "inspect", "sa-<hash>-tests"],
        # cassini-ld28: ensure_image() no longer trusts a same-named image
        # forever -- it stamps a content fingerprint of the build context onto
        # the freshly built image.
        #
        # cassini-gl8s: the label rides `docker compose build` itself now, via
        # a SECOND `-f` file (`build.labels`) rather than a follow-up bare-
        # `FROM` retag -- `docker compose build` has no `--label` flag of its
        # own, but `build.labels` in an override merges into the one build
        # compose already runs. That deletes the retag this golden used to
        # carry as its own separate `docker build ... -t ... -` entry, and
        # the `--provenance=false --sbom=false` flags that retag needed
        # (cassini-2b6c): with no bare `FROM` left to resolve an image by
        # name, nothing here cares whether the daemon's builder emits
        # BuildKit attestations.
        ["compose", "-f", "docker-compose.e2e.yml", "-f", "<repo>.cassini-build-override.yml", "build", "tests"],
        # cassini-unhj (identity roadmap step 4): ensure_image() now ends by
        # confirming the freshly built image actually resolves on the
        # verified daemon (images.confirm_image_digest()) -- the SAME plain,
        # unformatted `image inspect` shape the staleness check at the very
        # top of this list already issues, asked again because that first
        # answer is from BEFORE the build above ran.
        ["image", "inspect", "sa-<hash>-tests"],
        *(GOLDEN_SIDECAR if database else []),
        [
            "run",
            "--name", "sa-<hash>-slice-<run8>",
            # cassini-rmo4.2: where the docker CLI writes the container's id
            # once it exists, the signal the slice's own read of its start
            # waits on. A scratch file of the supervisor's, so scrubbed.
            "--cidfile", "<cidfile>",
            "--label", "cassini.owner=cassini",
            "--label", "cassini.role=slice",
            "--label", "cassini.wid=sa-<hash>",
            "--label", "cassini.worktree=salesagent-1210",
            "--label", "cassini.expires-at=<expires>",
            "--label", "cassini.run-id=<run-id>",
            "--label", "cassini.branch=main",
            "--label", "cassini.kind=test",
                # Ceilings and the DNS-race fix, both of which the pre-cassini-llw
            # implementation had and the restore dropped. They are in the golden
            # so a future rewrite of this path cannot lose them silently again —
            # which is exactly how they were lost the first time.
            "--pids-limit", "4096",
            "--memory", "32g",
            "-v", "<tmp>:<tmp>",
            "-w", "<repo>",
            "-e", "HOME=<repo>",
            # The slice env, restored (cassini-qay.11). Sorted, because
            # run_slice_supervised emits `sorted(env.items())`. Written out with
            # its conditionals VISIBLE rather than regenerated from the code —
            # a golden refreshed by copying the new output cannot fail, which is
            # the whole thing this file exists to prevent.
            "-e", "ADCP_AUTH_TEST_MODE=true",
            "-e", "ADCP_TESTING=true",
            # bdd ONLY: a SLICE starts no live stack, so the e2e transports must
            # be off or every scenario fails on an unreachable server.
            *(["-e", "BDD_E2E_ENABLED=false"] if suite == "bdd" else []),
            # Only when a sidecar was actually started, and DERIVED from the
            # DbFacts that started it — never declared in the profile.
            *(["-e", "DATABASE_URL=postgresql://adcp_user:secure_password_change_me@postgres:5432/adcp?sslmode=disable"]
              if database else []),
            "-e", "ENCRYPTION_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            "-e", "GEMINI_API_KEY=test_key",
            "-e", "PYTHONPYCACHEPREFIX=/tmp/pycache",
            *(["--network", "sa-<hash>-net", "--dns-option", "single-request-reopen"] if database else []),
            # cassini-unhj (identity roadmap step 4): the CONFIRMED DIGEST
            # (change 2), not the "sa-<hash>-tests" tag -- this fixture's
            # fake `docker image inspect` always answers with this fixed
            # `.Id` (see the `box` fixture's own comment above), so this is
            # what the real launch argv now names at this position.
            f"sha256:{'a' * 64}",
            "pytest",
            # cassini-c9w.1: see golden_client()'s matching comment -- same
            # per-suite args, carried through to the box-side slice container.
            *(
                ["tests/unit", "tests/harness"]
                if suite == "unit"
                else ["tests/integration", "-m", "not skip_ci", "-p", "no:randomly"]
                if suite == "integration"
                else [f"tests/{suite}"]
            ),
            # The report the slice's own result is judged from. In the golden so
            # a rewrite of this path cannot drop it silently — the same reason
            # --pids-limit and the DNS fix are here, both of which WERE dropped
            # that way once (cassini-qay.11).
            #
            # cassini-ksd2: keyed on the run id (rendered <run-id> by scrub()),
            # because a fixed name here was shared by every sequential slice of
            # one worktree and a dead slice got graded by the previous one's
            # report. That the identity is IN THE GOLDEN is the point: dropping
            # it back to a shared name fails right here.
            "--junitxml=<repo>/.cassini-slice-<run-id>.xml",
        ],
        # cassini-s9p9: `--rm` above is gone -- run_slice_supervised now names
        # and owns the container's removal itself, so it can ask docker's own
        # `.State.OOMKilled` verdict on the kill BEFORE removing it (there was
        # no reliable way to inspect a `--rm` container after `docker run`
        # returned; the daemon usually auto-removed it first). These two
        # calls are that inspect-then-rm replacement, in the golden for the
        # same reason `--pids-limit`/the DNS fix are: a rewrite of this path
        # dropping either one silently is exactly the regression this file
        # exists to catch.
        ["inspect", "sa-<hash>-slice-<run8>", "--format", "{{.State.OOMKilled}}"],
        ["rm", "-f", "sa-<hash>-slice-<run8>"],
    ]  # fmt: skip


class TestSalesagentsArgvIsUnchanged:
    """The no-regression gate, and the one test here that is GREEN by design.

    salesagent is the only consumer today, so "extract its facts into a profile"
    has exactly one honest success criterion: the daemon receives the same bytes
    afterwards. Not a passing suite — a passing suite is a slow, flaky and
    entirely indirect way to ask whether `postgres:17-alpine` became something
    else, and it needs a box to answer.

    So both legs are frozen. If the extraction changes the compose file, the
    service, the image name, the credentials, the tmpfs size, the network alias,
    the labels, the mounts, the env, the slot cap or the suite command for
    salesagent, one of these fails and names the argument that moved.
    """

    @pytest.mark.parametrize("suite", list(SUITES_TODAY))
    def test_the_supervisor_argv_is_byte_identical(self, box, tmp_path, monkeypatch, suite):
        client, _ = scrubbed_legs(box, salesagent_repo(tmp_path), tmp_path, monkeypatch, suite)
        assert client == golden_client(suite)

    @pytest.mark.parametrize("suite,database", list(SUITES_TODAY.items()))
    def test_the_box_side_argv_is_byte_identical(self, box, tmp_path, monkeypatch, suite, database):
        """The half that a Mac-only profile would silently get wrong: the image
        build, the sidecar and the slice container all happen HERE, from values
        that had to survive the trip."""
        _, boxed = scrubbed_legs(box, salesagent_repo(tmp_path), tmp_path, monkeypatch, suite)
        assert boxed == golden_box(suite, database=database)


class TestASecondRepoBringsItsOwnFacts:
    """The new capability, asserted where a user would see it: the same command,
    in a different checkout, producing that checkout's values.

    agent-stark declares a profile in its own tree. Nothing about cassini
    changes for it — no branch on the repo name, no second table of other
    people's projects — so every value below has to have come from the file.
    """

    def test_the_worktree_id_uses_the_repos_own_prefix(self, box, tmp_path, monkeypatch):
        """`sa-` is salesagent's namespace, and it is not decorative: it names
        containers, networks, images and the mirror directory. A second repo
        minting `sa-` ids shares a namespace with the runs `sa-top` attributes,
        the reaper sweeps and `kill` matches."""
        _, client = cassini_test(box, agent_stark_repo(tmp_path), monkeypatch, "fast")
        run = one(client, "run", "-d")
        assert run is not None, f"no supervisor was launched: {client}"
        wid = value_of(run, "--wid") or ""
        assert re.fullmatch(r"as-[0-9a-f]{8}", wid), f"the profile declares id_prefix 'as-'; got wid {wid!r}"

    def test_its_ids_cannot_collide_with_salesagents(self, box, tmp_path, monkeypatch):
        """Two repos, one box. Concurrency between them is the normal case, so
        the namespaces must not overlap even by accident."""
        _, stark = cassini_test(box, agent_stark_repo(tmp_path), monkeypatch, "fast")
        _, sa = cassini_test(box, salesagent_repo(tmp_path), monkeypatch, "unit")
        stark_run, sa_run = one(stark, "run", "-d"), one(sa, "run", "-d")
        assert stark_run is not None and sa_run is not None
        stark_wid, sa_wid = value_of(stark_run, "--wid"), value_of(sa_run, "--wid")
        assert stark_wid != sa_wid
        assert not stark_wid.startswith("sa-"), f"agent-stark minted an id in salesagent's namespace: {stark_wid}"

    def test_its_own_suite_names_are_accepted(self, box, tmp_path, monkeypatch):
        """`fast` is a suite in agent-stark and a nonsense word here. Today the
        keyword set is a literal in main.py, so an unknown word is read as a
        PATH and silently rewritten to `unit` — the run then executes something
        nobody asked for and reports success."""
        _, client = cassini_test(box, agent_stark_repo(tmp_path), monkeypatch, "fast")
        run = one(client, "run", "-d")
        assert run is not None, f"no supervisor was launched: {client}"
        assert value_of(run, "--slice-suite") == "fast"
        assert value_of(run, "--suite") == "fast"

    def test_a_suite_the_profile_does_not_declare_is_refused(self, box, tmp_path, monkeypatch):
        """The inverse, so acceptance cannot pass by accepting everything. And
        the side effect that must be ABSENT: no container is created for a suite
        this repo has never heard of."""
        result, client = cassini_test(box, agent_stark_repo(tmp_path), monkeypatch, "bdd")
        assert result.exit_code != 0, f"ran an undeclared suite: {result.output}"
        assert one(client, "run", "-d") is None, f"launched a run for an undeclared suite: {client}"

    def test_the_command_is_the_repos_own_template(self, box, tmp_path, monkeypatch):
        """agent-stark cannot run a bare `pytest tests/fast`. Its image bakes the
        venv for a LOGIN shell and its suites are selected by MARKER, not by
        directory — so the repo owns the whole command line, with the user's own
        pytest arguments appended."""
        repo = agent_stark_repo(tmp_path)
        _, client = cassini_test(box, repo, monkeypatch, "fast", "-x")
        run = one(client, "run", "-d")
        assert run is not None, f"no supervisor was launched: {client}"
        expected = ["bash", "-lc", f"cd {repo} && uv run pytest -m 'not slow and not e2e' -x"]
        assert command_tail(run) == expected, f"the slice command is not the one the repo declares: {command_tail(run)}"


class TestTheBoxSideFactsRideTheSupervisorArgv:
    """The half that executes on the box, driven through the supervisor's own
    argv parser with the argv the client produced.

    This is the constraint cassini-llw created and the earlier plans predate:
    ensure_image() and ensure_sidecar() are called from
    lifecycle.run_slice_supervised(), INSIDE the supervisor container, on a
    machine with no checkout, no config directory and no way to read the file
    the Mac read. A profile that stops at the client leaves these three reading
    salesagent's constants for every repo — the image build would look for
    docker-compose.e2e.yml in agent-stark and the slice would talk to a database
    that has none of its extensions.
    """

    def _legs(self, box, tmp_path, monkeypatch, *args):
        repo = agent_stark_repo(tmp_path)
        result, client = cassini_test(box, repo, monkeypatch, *args)
        run = one(client, "run", "-d")
        assert run is not None, f"no supervisor was launched (exit={result.exit_code}): {result.output}"
        return repo, cassini_supervisor(box, run, monkeypatch)

    def test_the_image_is_built_from_the_repos_own_compose_service(self, box, tmp_path, monkeypatch):
        repo, boxed = self._legs(box, tmp_path, monkeypatch, "fast")
        build = one(boxed, "compose")
        assert build is not None, f"nothing built the test image: {boxed}"
        # cassini-gl8s: the fingerprint label rides `docker compose build`
        # itself now, via a SECOND `-f` file setting `build.labels` -- no
        # follow-up bare-FROM retag, and so no `--provenance=false
        # --sbom=false` either (that pair existed only to keep the retag's
        # bare FROM able to resolve the compose step's own output locally).
        assert build == [
            "compose",
            "-f",
            ".devcontainer/docker-compose.yml",
            "-f",
            f"{repo}.cassini-build-override.yml",
            "build",
            "app",
        ], build

    def test_the_slice_runs_that_image(self, box, tmp_path, monkeypatch):
        """`<wid>-tests` names a service agent-stark does not have.

        cassini-unhj (identity roadmap step 4): the slice now launches BY THE
        CONFIRMED DIGEST (change 2), not the tag literal -- so "ran the
        repo's own image" is now two separate facts: cassini asked the
        daemon to CONFIRM `as-<hash>-app` specifically (not salesagent's own
        tag), and the launch used exactly the digest that confirmation
        returned. This fixture's fake docker answers every `image inspect`
        with the SAME fixed `.Id`, so asserting the launch used that digest
        is the fixture-level equivalent of "ran the image it just confirmed".
        """
        _, boxed = self._legs(box, tmp_path, monkeypatch, "fast")
        confirmed = [
            c
            for c in boxed
            if len(c) >= 3 and c[:2] == ["image", "inspect"] and re.fullmatch(r"as-[0-9a-f]{8}-app", c[2])
        ]
        assert confirmed, f"the slice never confirmed the repo's own image on the daemon: {boxed}"
        # cassini-s9p9: no longer `--rm` -- run_slice_supervised names and owns
        # the container itself now (so it can inspect .State.OOMKilled before
        # removing it), so "run --name" is what identifies it uniquely; the
        # sidecar's own `run -d --name ...` call does not match this prefix.
        slice_run = one(boxed, "run", "--name")
        assert slice_run is not None, f"no slice container was created: {boxed}"
        digest = f"sha256:{'a' * 64}"
        assert digest in slice_run, f"the slice did not launch by the confirmed digest: {slice_run}"

    def test_the_database_is_the_one_the_repo_declares(self, box, tmp_path, monkeypatch):
        """postgres:17-alpine with adcp_user is salesagent's database. agent-stark
        needs pgvector and its own role, and a suite against the wrong one fails
        as an application bug several layers from the cause."""
        _, boxed = self._legs(box, tmp_path, monkeypatch, "all")
        pg = one(boxed, "run", "-d")
        assert pg is not None, f"the `all` suite needs a database and none was started: {boxed}"
        assert "pgvector/pgvector:pg16" in pg, pg
        assert "POSTGRES_USER=stark" in pg and "POSTGRES_PASSWORD=starkdev" in pg, pg
        assert "POSTGRES_DB=stark" in pg, pg
        assert not any(a.startswith("POSTGRES_USER=adcp_user") for a in pg), "salesagent's credentials leaked in"

    def test_a_suite_that_needs_no_database_still_gets_none(self, box, tmp_path, monkeypatch):
        """The property that made the fast path fast, kept for the second repo:
        `needs_db = ["all"]` means `fast` starts no sidecar and joins no network."""
        _, boxed = self._legs(box, tmp_path, monkeypatch, "fast")
        assert one(boxed, "run", "-d") is None, f"started a database for a suite that declares none: {boxed}"
        assert one(boxed, "network", "create") is None, f"created a network nothing needs: {boxed}"

    def test_the_repos_environment_reaches_the_slice_container(self, box, tmp_path, monkeypatch):
        """The one genuinely NEW capability: the slice argv passes no -e beyond
        HOME today, and agent-stark's app reads its DSN from the environment. A
        profile that carries the value but never puts it on the container is the
        same as not carrying it."""
        _, boxed = self._legs(box, tmp_path, monkeypatch, "all")
        # cassini-s9p9: see the comment on the same rename above.
        slice_run = one(boxed, "run", "--name")
        assert slice_run is not None, f"no slice container was created: {boxed}"
        assert "STARK_POSTGRES_DSN=postgresql://stark:starkdev@postgres:5432/stark" in slice_run, slice_run


class TestARepoWithNoProfileIsNotAssumedToBeSalesagent:
    """Nothing gated this but the primer.

    Written when the gate was `is_salesagent_repo()`; it is `is_profiled_repo()`
    now, and this paragraph named the old one after it was gone — a reader
    grepping for it would find nothing, which is the stale-prose failure this
    epic keeps producing. The BEHAVIOUR below is unchanged and is what matters.

    In a repo that declares nothing, `cassini test unit` used to sync a tree,
    takes a slot and launches a supervisor that builds `docker-compose.e2e.yml`
    — a file that is not there — using another project's credentials. Having a
    profile is what makes this tool applicable at all; without one there is no
    suite vocabulary, no image and no command, and the honest answer is to say
    so rather than to run salesagent's.
    """

    def test_the_primer_stays_silent(self, box, tmp_path, monkeypatch):
        monkeypatch.chdir(make_repo(tmp_path, "some-other-project"))
        result = CliRunner().invoke(main.app, ["prime"])
        assert result.output.strip() == "", f"the primer fired outside a repo that uses this tool: {result.output}"

    def test_the_primer_still_fires_where_it_should(self, box, tmp_path, monkeypatch):
        """Silence must not be achieved by never speaking."""
        monkeypatch.chdir(salesagent_repo(tmp_path))
        result = CliRunner().invoke(main.app, ["prime"])
        assert "CI-offload available" in result.output

    def test_no_run_is_launched_with_another_repos_facts(self, box, tmp_path, monkeypatch):
        result, client = cassini_test(box, make_repo(tmp_path, "some-other-project"), monkeypatch, "unit")
        assert one(client, "run", "-d") is None, f"launched a salesagent-shaped run in a foreign repo: {client}"
        assert result.exit_code != 0, f"reported success for a repo it cannot serve: {result.output}"


class TestCassiniRunIsProfileDriven:
    """`cassini run` builds its command from the repo's own `run_command`
    template (cassini-59s.1), not a hardcoded `os.execvp("salesagent-remote-
    run", ...)`.

    `run_command` is a SEPARATE field from `command` on purpose: slice_argv()
    branches on `command` being empty to mean "use the fast direct-pytest
    path", which is what every salesagent slice must keep doing
    (TestSalesagentsArgvIsUnchanged, below) — `run_command` is the only field
    a full run may read without flipping that branch.
    """

    def test_the_full_run_command_is_the_repos_own_template(self, box, tmp_path, monkeypatch):
        """salesagent's shipped profile declares `run_command =
        ["./run_all_tests.sh"]` — the caller's own args are appended to it
        verbatim, as separate argv entries (no shell, per supervisor.py's
        subprocess.run(command, ...)), not folded into one joined string."""
        repo = salesagent_repo(tmp_path)
        result, client = cassini_run(box, repo, monkeypatch, "ci", "unit", "-k", "foo")
        run = one(client, "run", "-d")
        assert run is not None, f"cassini run launched no supervisor (exit={result.exit_code})\n{result.output}"
        assert command_tail(run) == ["./run_all_tests.sh", "ci", "unit", "-k", "foo"], (
            f"the full-run command is not the repo's own run_command template: {command_tail(run)}"
        )

    def test_a_repo_with_no_run_command_is_refused(self, box, tmp_path, monkeypatch):
        """agent-stark declares `command` (its own slice template) but not
        `run_command` — `cassini run` must name the missing field rather than
        silently falling through to salesagent's `./run_all_tests.sh`
        (the same "fail loud" rule cassini-59s.3 applies to compose_file/service)."""
        repo = agent_stark_repo(tmp_path)
        result, client = cassini_run(box, repo, monkeypatch, "ci")
        assert one(client, "run", "-d") is None, f"launched a run with no declared run_command: {client}"
        assert result.exit_code != 0, f"reported success for a repo with no run_command: {result.output}"
        assert "run_command" in str(result.output) + str(result.exception), (
            f"the refusal does not name the missing field: {result.output!r} {result.exception!r}"
        )

    def test_no_run_is_launched_with_another_repos_facts(self, box, tmp_path, monkeypatch):
        """Same guarantee TestARepoWithNoProfileIsNotAssumedToBeSalesagent pins
        for `cassini test`: a repo with no profile at all gets no run, not
        salesagent's `./run_all_tests.sh` by default."""
        result, client = cassini_run(box, make_repo(tmp_path, "some-other-project"), monkeypatch)
        assert one(client, "run", "-d") is None, f"launched a salesagent-shaped run in a foreign repo: {client}"
        assert result.exit_code != 0, f"reported success for a repo it cannot serve: {result.output}"


class TestAFullRunGetsItsOwnBoxFacts:
    """cassini-ufe3: `cassini run` called `lifecycle.launch()` with NO `box=`
    at all, so a repo's own `[tool.cassini.env]`/`[tool.cassini.db]`/
    `needs_db` never reached a full run's supervisor argv, even though the
    SAME facts already reach a slice via `box_facts(prof, suite)`
    (TestTheBoxSideFactsRideTheSupervisorArgv, above). agent-stark's own
    `needs_db = ["all"]` names a real, explicitly-declared suite -- so a
    full run that names it (`cassini run all`) must get exactly the box
    facts a slice of that suite would.
    """

    def test_a_full_run_naming_a_needs_db_suite_gets_the_repos_box_facts(self, box, tmp_path, monkeypatch):
        repo = agent_stark_repo_with_run_command(tmp_path)
        result, client = cassini_run(box, repo, monkeypatch, "all")
        run = one(client, "run", "-d")
        assert run is not None, f"cassini run launched no supervisor (exit={result.exit_code})\n{result.output}"
        assert value_of(run, "--compose-file") == ".devcontainer/docker-compose.yml", (
            f"the full run's supervisor argv carries no compose-file from the repo's own profile: {run}"
        )
        assert value_of(run, "--service") == "app", f"the full run's supervisor argv carries the wrong service: {run}"
        assert value_of(run, "--db-image") == "pgvector/pgvector:pg16", (
            f"the full run's supervisor argv carries no db facts even though needs_db=['all'] covers 'all': {run}"
        )
        assert "--repo-env" in run and "STARK_POSTGRES_DSN=postgresql://stark:starkdev@postgres:5432/stark" in run, (
            f"the repo's own [tool.cassini.env] never reached the full run's supervisor argv: {run}"
        )

    def test_a_full_run_naming_a_suite_that_needs_no_database_gets_no_db_args(self, box, tmp_path, monkeypatch):
        """The inverse -- a full run must not start a database it was never
        asked for, same as a slice of an undeclared-needs_db suite."""
        repo = agent_stark_repo_with_run_command(tmp_path)
        result, client = cassini_run(box, repo, monkeypatch, "fast")
        run = one(client, "run", "-d")
        assert run is not None, f"cassini run launched no supervisor (exit={result.exit_code})\n{result.output}"
        assert "--no-db" in run, f"a suite outside needs_db must positively state --no-db: {run}"

    def test_salesagents_own_full_run_is_unaffected(self, box, tmp_path, monkeypatch):
        """The no-regression guarantee this ticket's own dispatch names
        explicitly: salesagent's full run brings up its OWN sidecar via
        run_all_tests.sh and must not get a second, cassini-managed one
        injected beside it for its ordinary (bare-suite) invocation."""
        repo = salesagent_repo(tmp_path)
        result, client = cassini_run(box, repo, monkeypatch, "ci", "unit", "-k", "foo")
        run = one(client, "run", "-d")
        assert run is not None, f"cassini run launched no supervisor (exit={result.exit_code})\n{result.output}"
        assert "--db-image" not in run, f"salesagent's own full run must not get a cassini-managed sidecar: {run}"
        assert "--no-db" in run, f"'unit' is outside salesagent's needs_db, so this must be stated positively: {run}"


class TestCassiniStartRunAlsoGetsBoxFacts:
    """cassini-ufe3's disease scan (finding #3): `cassini start-run` -- a
    second, lower-level full-run entry point -- has the SAME bug as `cassini
    run` (main.py:2978's own inline comment already named the risk: 'a run
    launched around it would carry no per-repo profile and nothing would
    say so'). Fixed by the SAME box_facts_for_run() helper.
    """

    def test_start_run_also_carries_the_repos_box_facts(self, box, tmp_path, monkeypatch):
        # `--base` is passed explicitly: start_run_cmd()'s own `--base` option
        # defaults to model.RUN_ROOT, a module-level CONSTANT bound at import
        # time -- unlike `cassini run`'s `base = run_base()` (a live call that
        # reads REMOTE_TEST_BASE per-invocation), an un-overridden `--base`
        # here would resolve to the REAL production path (/srv/sa-runs) even
        # under the box fixture's own REMOTE_TEST_BASE, and _box_run_launch_lock()
        # would then block forever trying to lock a real, contended path this
        # test has no business touching. Pre-existing gap, unrelated to
        # cassini-ufe3 -- discovered while writing this test, not introduced by it.
        repo = agent_stark_repo_with_run_command(tmp_path)
        box.reset()
        monkeypatch.chdir(repo)
        result = CliRunner().invoke(
            main.app, ["start-run", "--base", str(tmp_path / "runs"), "--suite", "all", "--", "true"]
        )
        client = box.calls()
        run = one(client, "run", "-d")
        assert run is not None, f"cassini start-run launched no supervisor (exit={result.exit_code})\n{result.output}"
        assert value_of(run, "--db-image") == "pgvector/pgvector:pg16", (
            f"cassini start-run's own supervisor argv carries no db facts: {run}"
        )

    def test_start_run_with_no_profile_still_launches_exactly_as_before(self, box, tmp_path, monkeypatch):
        """`cassini start-run` legitimately accepts a repo with NO profile at
        all (main.py's own comment: 'None is a real answer here, unlike on
        the slice path') -- box_facts_for_run(None, suites) must return
        None, not turn a previously-working invocation into a refusal."""
        repo = make_repo(tmp_path, "some-other-project")
        box.reset()
        monkeypatch.chdir(repo)
        result = CliRunner().invoke(main.app, ["start-run", "--base", str(tmp_path / "runs"), "--", "true"])
        client = box.calls()
        run = one(client, "run", "-d")
        assert run is not None, (
            f"a no-profile repo could no longer start-run (exit={result.exit_code})\n{result.output}"
        )
        assert "--compose-file" not in run, f"a no-profile repo must get no box facts at all: {run}"


class TestARepoDeclaredForwardEnvNameReachesTheSupervisor:
    """cassini-evp3: `FORWARD_ENV` forwarded only its own hardcoded nine names.
    Any OTHER variable the caller's shell set was silently dropped before the
    box was ever reached -- MEASURED on worker-a-vm: a bdd_inprocess worker
    sweep exported PYTEST_WORKER_PROFILE, salesagent's own tox.ini pass_env and
    docker-compose.e2e.yml were already wired to use it, and it never arrived
    because cassini dropped it first. The run exited 0; the sweep's entire
    point (per-worker profile directories) produced nothing.

    `Profile.forward_env` lets a SECOND repo name its own knobs without editing
    cassini's source. This class pins the real end-to-end path both `cassini
    run` and `cassini start-run` share: a NAME OUTSIDE the hardcoded tuple,
    declared only in the repo's own profile, reaching the actual supervisor
    argv `lifecycle.launch()` builds -- not merely that Profile grew a field.
    """

    def test_a_full_run_forwards_a_repo_declared_name(self, box, tmp_path, monkeypatch):
        repo = agent_stark_repo_with_forward_env(tmp_path)
        monkeypatch.setenv("PYTEST_WORKER_PROFILE", "/app/.worker-profile-n3")
        result, client = cassini_run(box, repo, monkeypatch, "all")
        run = one(client, "run", "-d")
        assert run is not None, f"cassini run launched no supervisor (exit={result.exit_code})\n{result.output}"
        assert "PYTEST_WORKER_PROFILE" in run and "PYTEST_WORKER_PROFILE=/app/.worker-profile-n3" not in run, run
        assert box.env_of("run", "-d").get("PYTEST_WORKER_PROFILE") == "/app/.worker-profile-n3", (
            f"a name this repo's own profile declared via forward_env never reached the supervisor: {run}"
        )

    def test_an_undeclared_name_stays_dropped(self, box, tmp_path, monkeypatch):
        """The allowlist stays an allowlist -- a name neither FORWARD_ENV nor
        this repo's own forward_env names must NOT ride along just because the
        caller's shell happens to have it set. Forwarding all of os.environ
        unconditionally is the exact hole FORWARD_ENV exists to avoid (it
        becomes a plain-text `-e K=V` flag on a docker argv anyone with box
        access can read)."""
        repo = agent_stark_repo_with_forward_env(tmp_path)
        monkeypatch.setenv("SOME_UNRELATED_SECRET", "do-not-forward-me")
        result, client = cassini_run(box, repo, monkeypatch, "all")
        run = one(client, "run", "-d")
        assert run is not None, f"cassini run launched no supervisor (exit={result.exit_code})\n{result.output}"
        assert not any("SOME_UNRELATED_SECRET" in word for word in run), (
            f"an undeclared name rode the supervisor argv anyway: {run}"
        )
        assert "SOME_UNRELATED_SECRET" not in box.env_of("run", "-d")

    def test_salesagents_own_nine_still_forward_with_no_forward_env_declared(self, box, tmp_path, monkeypatch):
        """salesagent's shipped profile now declares its own forward_env
        (BDD_SHARD_XDIST_N, for pinning sharded BDD worker counts) --
        forward_env is additive, not a replacement, so the hardcoded nine
        must keep working exactly as before this field existed (the
        no-regression guarantee every sibling class in this file states
        explicitly for its own concern), regardless of what the profile's
        own forward_env names."""
        repo = salesagent_repo(tmp_path)
        monkeypatch.setenv("BDD_XDIST_N", "8")
        result, client = cassini_run(box, repo, monkeypatch, "ci", "unit", "-k", "foo")
        run = one(client, "run", "-d")
        assert run is not None, f"cassini run launched no supervisor (exit={result.exit_code})\n{result.output}"
        assert "BDD_XDIST_N" in run and box.env_of("run", "-d").get("BDD_XDIST_N") == "8", (
            f"FORWARD_ENV's own hardcoded tuple regressed: {run}"
        )

    def test_start_run_also_forwards_a_repo_declared_name(self, box, tmp_path, monkeypatch):
        """The same gap on the lower-level entry point -- cassini-ufe3's own
        precedent (start-run had the identical box-facts gap `cassini run`
        did, fixed by the same box_facts_for_run() helper) means forward_env
        must reach start-run's own supervisor argv too, not just cassini
        run's."""
        repo = agent_stark_repo_with_forward_env(tmp_path)
        box.reset()
        monkeypatch.chdir(repo)
        monkeypatch.setenv("PYTEST_WORKER_PROFILE", "/app/.worker-profile-n7")
        result = CliRunner().invoke(
            main.app, ["start-run", "--base", str(tmp_path / "runs"), "--suite", "all", "--", "true"]
        )
        client = box.calls()
        run = one(client, "run", "-d")
        assert run is not None, f"cassini start-run launched no supervisor (exit={result.exit_code})\n{result.output}"
        assert box.env_of("run", "-d").get("PYTEST_WORKER_PROFILE") == "/app/.worker-profile-n7", (
            f"cassini start-run's own supervisor never got the repo's declared forward_env name: {run}"
        )
