"""All three tools must resolve the same box from the same environment.

The KVM rebuild found that saci, sa-top and
salesagent-remote-run each carried an independently hardcoded default —
`controller-host`, `controller-host-saci` and `controller-host`, mutually inconsistent even before
the VM repoint. That repoint aligned the three VALUES. It did not align the
three SOURCES, and one of them still reads a different environment variable
entirely: `REMOTE_TEST_HOST=somewhere saci …` and `REMOTE_TEST_HOST=somewhere
sa-top` would point at different machines, silently.

This is the "same fact asserted in N places" pattern the redesign exists to
kill, so the gate here is agreement, not any particular value.

Full collapse to one source waits for cassini-03k.3.7 (sa-top becomes a package
console script and can simply import runtime.host()). Until then bin/sa-top is
a standalone python3 script and bin/salesagent-remote-run is bash, so agreement
is asserted by running each tool's own resolution logic rather than by import.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from cassini import runtime

BIN = Path(__file__).resolve().parent.parent / "bin"
PKG = Path(__file__).resolve().parent.parent / "cassini"


def _env(overrides: dict[str, str]) -> dict[str, str]:
    """os.environ with the host vars REMOVED, then the overrides applied.

    Setting them to "" would not do: `os.environ.get(k, default)` returns the
    empty string, not the default, so a test written that way silently checks
    the wrong branch.
    """
    e = {k: v for k, v in os.environ.items() if k not in ("REMOTE_TEST_HOST", "SA_TOP_HOST")}
    return {**e, **{k: v for k, v in overrides.items() if v}}


def sa_top_host(env: dict[str, str]) -> str:
    """top.py no longer HAS its own host definition — it calls runtime.host().

    This used to execute top.py's own `HOST =` line, because sa-top was a
    standalone script with a duplicate default. cassini-03k.3.1/.3.4 removed
    that: the monitor imports the one definition, which is what
    cassini-03k.1.8 was aiming at. Agreement is now structural rather than
    asserted, and this shim exists so the tests below still read naturally.
    """
    return saci_host_subprocess(env)


def saci_host_subprocess(env: dict[str, str]) -> str:
    out = subprocess.run(
        ["python3", "-c", "from cassini.runtime import host; print(host())"],
        capture_output=True,
        text=True,
        env=_env(env),
        cwd=str(PKG.parent),
        check=True,
    )
    return out.stdout.strip()


def remote_run_host(env: dict[str, str]) -> str:
    """Same for the bash wrapper: run its own HOST= assignment."""
    src = (BIN / "salesagent-remote-run").read_text()
    line = next(ln for ln in src.splitlines() if ln.startswith("HOST="))
    out = subprocess.run(
        ["bash", "-c", f'{line}\nprintf "%s" "$HOST"'],
        capture_output=True,
        text=True,
        env=_env(env),
        check=True,
    )
    return out.stdout.strip()


def saci_host(env: dict[str, str], monkeypatch) -> str:
    for k in ("REMOTE_TEST_HOST", "SA_TOP_HOST"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return runtime.host()


class TestTheThreeToolsAgree:
    def test_they_share_a_default(self, monkeypatch):
        """A drifted default is how they came to disagree in the first place."""
        env: dict[str, str] = {}  # nothing set: every tool falls back to its default

        saci = saci_host(env, monkeypatch)
        top = sa_top_host({"REMOTE_TEST_HOST": "", "SA_TOP_HOST": ""})
        run = remote_run_host({"REMOTE_TEST_HOST": ""})

        assert saci == top == run, f"defaults disagree — saci={saci!r} sa-top={top!r} salesagent-remote-run={run!r}"

    def test_remote_test_host_redirects_all_three(self, monkeypatch):
        """The override that already works for two of the three tools.

        sa-top read SA_TOP_HOST only, so pointing REMOTE_TEST_HOST at another
        box moved the runner and the dispatcher but left the monitor watching
        the old one — a silent split-brain between what runs and what you see.
        """
        env = {"REMOTE_TEST_HOST": "sa-test-elsewhere.invalid"}

        saci = saci_host(env, monkeypatch)
        top = sa_top_host({**env, "SA_TOP_HOST": ""})
        run = remote_run_host(env)

        assert saci == "sa-test-elsewhere.invalid"
        assert top == saci, "sa-top ignores REMOTE_TEST_HOST — it watches a different box than saci runs on"
        assert run == saci


class TestSaTopHostRemainsAnExplicitOverride:
    def test_sa_top_host_is_gone_now_that_the_monitor_imports_the_definition(self):
        """SA_TOP_HOST existed because sa-top was a standalone script that could
        not import anything. It can now, so the second variable has no reason to
        exist and the monitor follows REMOTE_TEST_HOST like everything else.

        Recorded rather than silently dropped: `SA_TOP_HOST=box2 sa-top` was a
        documented interface, and this is the commit that ends it.
        """
        assert sa_top_host({"SA_TOP_HOST": "explicit.invalid", "REMOTE_TEST_HOST": "general.invalid"}) == (
            "general.invalid"
        )


class TestNoToolHardcodesAHostnameOutsideItsOneDefault:
    # sa-top left this list in cassini-03k.3.7: it is a package module now
    # (cassini/top.py), so the AST boundary lint covers it properly and a grep
    # guard would be the weaker duplicate.
    @pytest.mark.parametrize("tool", ["salesagent-remote-run"])
    def test_at_most_one_default_hostname_literal_per_tool(self, tool):
        """A second literal is a second source of truth waiting to drift.

        Matches `controller-host`-family hostnames in executable lines only; comments
        and usage strings legitimately mention them.
        """
        src = (BIN / tool).read_text()
        literals = [
            ln.strip()
            for ln in src.splitlines()
            if re.search(r'["\']controller-host[\w-]*["\']', ln) and not ln.strip().startswith("#")
        ]
        assert len(literals) <= 1, (
            f"{tool} names a box hostname in {len(literals)} executable lines:\n  " + "\n  ".join(literals)
        )
