"""A local stand-in for salesagent's repository, for the bake's source and pre-build (cassini-9rx5.41, cassini-2i57.17).

`cassini fleet bake` pre-builds the head of the branch salesagent's profile
names (cassini/profiles/salesagent.toml, [tool.cassini.bake]): it resolves
that head and the digest of its build inputs from the profile's repository,
and the builder fetches the commit from there too. Neither may reach GitHub
in a test, so this is a real git repository in the test's own directory,
with the files the profile names as build inputs and a few it does not.
`route(target)` is the git configuration, given through the environment
and added to whatever else git reads, that maps the profile's repository
URL onto a local path, so cassini's own git reads this repository instead,
and `serve()` sets it up for one test. The stand-in's own git runs with its
own HOME and global configuration, never the developer's, mapping the same
URL, so a builder's script run here fetches from it too.

The inputs digest is cassini's alone (fleet/bake.py `inputs_digest`): a test
reads it from what a bake reports. FIXED_TREE_INPUTS and
WITHOUT_DOCKERFILE_TEST pin its value for this stand-in's tree, with and
without one input, to the values scripts/fleet-cron.sh's shell computed for
the same trees before cassini-2i57.17, so every image labelled then still
reads up to date.
"""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from cassini import profile
from cassini.fleet import bake

# What salesagent's own files hold, as far as the tests care.
FILES = {
    "uv.lock": "version = 1\n",
    "pyproject.toml": '[project]\nname = "adcp-sales-agent"\n',
    "tests/storyboard/runner/package-lock.json": '{"lockfileVersion": 3}\n',
    # ADCP_PIN is one line of salesagent's creative-agent script. The stand-in
    # records how it was run, and tags the image the run's compose expects.
    "scripts/creative-agent-stack.sh": (
        "#!/usr/bin/env bash\n"
        'ADCP_PIN="8d1d3244b2ef"\n'
        'echo "creative-agent-stack $1 ghcr=${CREATIVE_AGENT_GHCR_IMAGE:-} '
        'context=${DOCKER_CONTEXT:-} pwd=$PWD" >> "$GUEST_LOG"\n'
        "docker tag ghcr-pulled adcp-creative-agent\n"
    ),
    "Dockerfile": "FROM python:3.12-slim\n",
    "Dockerfile.test": "FROM python:3.12-slim-bookworm\n",
    "docker-compose.e2e.yml": "services: {}\n",
    "README.md": "salesagent\n",
}

# The inputs digest of FILES' tree, and of it without Dockerfile.test, as
# scripts/fleet-cron.sh computed them before cassini-2i57.17 (git's blob hash
# of one `<path> <blob id or missing>` line per input, in the profile's
# order), and as the images it labelled carry them.
FIXED_TREE_INPUTS = "a2cc196d9680d813dc94c2421b81eba879c2ad68"
WITHOUT_DOCKERFILE_TEST = "cdd0f2ad32a427bb128d90a0cbe52901c120f9bd"


def salesagent_profile() -> profile.Profile:
    """salesagent's shipped profile, the one `cassini fleet bake` reads."""
    [found] = [p for p in profile.shipped() if p.name == "salesagent"]
    return found


def repo_url() -> str:
    """The repository salesagent's profile names for the bake."""
    declared = salesagent_profile().bake
    assert declared is not None, "salesagent's profile declares no [tool.cassini.bake]"
    return declared.repo


def source(commit: str, inputs: str) -> bake.Source:
    """A bake's source: salesagent's profile at `commit`, whose inputs
    digest is `inputs`, for a test that renders or runs a bake without
    resolving one."""
    prof = salesagent_profile()
    assert prof.bake is not None
    return bake.Source(commit=commit, inputs=inputs, recipe=prof.bake, profile=prof.name)


def route(target: Path) -> dict[str, str]:
    """The environment that has git read the profile's repository URL as
    `target`, added to every other configuration git reads (git-config(1),
    GIT_CONFIG_COUNT)."""
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{target.as_uri()}.insteadOf",
        "GIT_CONFIG_VALUE_0": repo_url(),
    }


def git_env(home: Path) -> dict[str, str]:
    """Git's environment: its own HOME and global config, no system config."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home),
        GIT_CONFIG_GLOBAL=str(home / ".gitconfig"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="salesagent",
        GIT_AUTHOR_EMAIL="salesagent@example.invalid",
        GIT_COMMITTER_NAME="salesagent",
        GIT_COMMITTER_EMAIL="salesagent@example.invalid",
    )
    return env


# The stand-in as first committed, made once per test process and copied into
# each test's directory: a bake test makes one, and six git processes each
# would add up across the suite.
_FIRST: list[Path] = []


def _first_commit() -> Path:
    if not _FIRST:
        root = Path(tempfile.mkdtemp(prefix="cassini-salesagent-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        _FIRST.append(Salesagent(root / "remote", copy=False).path)
    return _FIRST[0]


class Salesagent:
    """A repository with a `main` branch, served over file:// as GitHub's."""

    def __init__(self, root: Path, *, copy: bool = True) -> None:
        self.root = root
        self.home = root.parent / "git-home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.path = root / "salesagent"
        self.url = self.path.as_uri()
        # Fetch by commit and with a filter, as GitHub allows both.
        (self.home / ".gitconfig").write_text(
            f'[url "{self.url}"]\n\tinsteadOf = {repo_url()}\n'
            "[uploadpack]\n\tallowFilter = true\n\tallowAnySHA1InWant = true\n"
            "[init]\n\tdefaultBranch = main\n"
            "[advice]\n\tdetachedHead = false\n"
        )
        if copy:
            shutil.copytree(_first_commit(), self.path, symlinks=True)
            return
        self.path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        # Also in the repository's own configuration: over file:// the
        # serving side runs with the fetching side's environment.
        self.git("config", "uploadpack.allowFilter", "true")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        for name, text in FILES.items():
            self.write(name, text)
        self.commit("salesagent")

    def env(self) -> dict[str, str]:
        return git_env(self.home)

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.path, env=self.env(), capture_output=True, text=True, timeout=60, check=False
        )
        assert done.returncode == 0, f"git {' '.join(args)}: {done.stderr}"
        return done.stdout.strip()

    def write(self, name: str, text: str) -> None:
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if name.endswith(".sh"):
            path.chmod(0o755)

    def commit(self, message: str, changes: dict[str, str] | None = None) -> str:
        """Commit `changes` (path to its new text); return main's new head."""
        for name, text in (changes or {}).items():
            self.write(name, text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.head

    @property
    def head(self) -> str:
        return self.git("rev-parse", "main")


def serve(root: Path, monkeypatch: pytest.MonkeyPatch) -> Salesagent:
    """The stand-in under `root`, with this test's git reading the
    profile's repository from it, and the bake's own state (its record of
    failed attempts) in the test's directory."""
    repo = Salesagent(root)
    for key, value in route(repo.path).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("XDG_STATE_HOME", str(root.parent / "state"))
    return repo
