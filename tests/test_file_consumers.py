"""sync.py, results.py and profile.py are where reading files is CORRECT.

§2's rule: Docker answers every question about NOW; files answer only questions
about the PAST and the INPUT. That makes three file consumers legitimate — the
sync manifest (INPUT: what was mirrored last time), a finished run's artifacts
(PAST: what a completed run produced), and a repo's profile (INPUT: what this
repo declares itself to be).

profile.py was added by cassini-5r7 and this paragraph said "exactly two" while
it existed, which is the stale-prose failure the epic keeps finding — a
docstring that contradicts the code teaches a reader the wrong invariant. It
qualifies under the SAME rule rather than as an exception: a profile is input, it
is read before anything runs, and it can no more go stale mid-run than the sync
manifest can.

The risk this file guards is not that the wrong code moves, but that the wrong
code moves *convincingly*. `sa-run.meta` and `.sa-run.exit` are file reads,
they sit beside code that legitimately moves, and a module called `results.py`
would give them a respectable address while they go on answering "what is
happening right now" from a file that can be arbitrarily stale. That is the
entire disease the epic exists to end, laundered through a rename.
"""

from __future__ import annotations

import ast
import os
import shlex
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.package_scan import PKG, modules, plant, rel


class TestTheLegitimateFileConsumersExist:
    def test_sync_owns_the_manifest_and_the_mirror(self):
        from cassini import sync

        assert callable(sync.rsync_push)
        assert callable(sync.rsync_pull)
        assert callable(sync.manifest_path)

    def test_results_owns_finished_run_artifacts(self):
        from cassini import results

        # latest_stamp_dir went PRIVATE in cassini-8aob (_latest_stamp_dir_unchecked):
        # attributed_results()/attribute() are the public surface now -- see
        # TestTheRawPathOnlyReadersStayPrivate below for the pin on that.
        assert callable(results.attributed_results)
        assert callable(results.attribute)
        assert callable(results.summarize)

    def test_profile_owns_what_a_repo_declares_itself_to_be(self):
        """The third, added by cassini-5r7. Input, like the sync manifest: read
        before anything runs, and unable to go stale mid-run."""
        from cassini import profile

        assert callable(profile.load)
        assert callable(profile.shipped)


class TestNowQuestionsStayOutOfTheFileModules:
    """The line that decides whether this split was done honestly."""

    @pytest.mark.parametrize("mod", ["sync", "results", "profile"])
    def test_no_run_state_file_is_read_by_a_file_module(self, mod):
        """sa-run.meta / .sa-run.exit / .sa-run.sh / .sa-run.log answer NOW.

        They belong to state.py (cassini-03k.3.1), which will answer them from
        Docker instead. Until then they stay in main.py — ugly and visible.
        Reading them from results.py would make the staleness look designed.
        """
        # AST, not grep: both modules DISCUSS these files in their docstrings,
        # explaining why they are absent. A text scan cannot tell code from the
        # prose about the code, and a guard that trips on its own explanation
        # gets deleted rather than fixed.
        tree = ast.parse((PKG / f"{mod}.py").read_text())
        docstrings = {
            id(n.value)
            for n in ast.walk(tree)
            if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
        }
        offenders = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and any(marker in node.value for marker in ("sa-run.meta", ".sa-run.exit", ".sa-run.sh", ".sa-run.log"))
        ]
        assert not offenders, f"{mod}.py reads run-state files, which answer NOW, not PAST/INPUT:\n  " + "\n  ".join(
            offenders
        )

    def test_run_meta_has_not_migrated(self):
        """Explicitly pinned because the plan tried to move it.

        reconcile() calls run_meta unconditionally BEFORE branching on state,
        so on the running path it reports a live run's worktree/branch/start
        from a file. That is a NOW question and it stays behind.
        """
        from cassini import results

        assert not hasattr(results, "run_meta"), "run_meta answers NOW — it belongs to state.py, not results.py"


def _rsync_argv_builders(root: Path = PKG) -> list[str]:
    """Every line outside sync.py, in any module of the package, that names
    rsync as an argv element."""
    offenders = []
    for mod in modules(root):
        if rel(mod, root) == "sync.py":
            continue
        for line in mod.read_text().splitlines():
            if '"rsync"' in line and not line.strip().startswith("#"):
                offenders.append(f"{rel(mod, root)}: {line.strip()}")
    return offenders


class TestRsyncTransportIsOwnedBySync:
    """Clears the obligation runtime.py's invariant explicitly deferred here."""

    def test_no_module_outside_sync_builds_an_rsync_argv(self):
        offenders = _rsync_argv_builders()
        assert not offenders, "rsync argv is built outside sync.py:\n  " + "\n  ".join(offenders)

    def test_an_rsync_argv_built_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and only the package's
        own sync.py is exempt, not a fleet module that shares its name."""
        argv = 'ARGV = ["rsync", "-az", src, dest]\n'
        root = plant(tmp_path, {"sync.py": argv, "fleet/archive.py": argv, "fleet/sync.py": argv})

        assert _rsync_argv_builders(root) == [
            f"fleet/archive.py: {argv.strip()}",
            f"fleet/sync.py: {argv.strip()}",
        ]

    def test_callers_pass_paths_not_rsync_flags(self):
        """`-az` crossing a module boundary is the pre-built-flags shape again.

        lifecycle.py exists partly to reject exactly this: if a caller supplies
        the options, the module does not really own the argv.
        """
        import inspect

        from cassini import sync

        for fn in (sync.rsync_push, sync.rsync_pull):
            params = inspect.signature(fn).parameters
            assert not any("flag" in p or "opt" in p or p == "args" for p in params), (
                f"{fn.__name__} takes caller-supplied rsync options: {list(params)}"
            )

    @staticmethod
    def _docstring_line_ranges(text: str) -> set[int]:
        """Every line belonging to a module/class/function docstring in `text`.

        Prose that happens to mention a shell verb (`` `docker rm -f` ``,
        `` `rm -f` `` as one item in a backtick-delimited enumeration) is not
        the disease this file's own guards exist to catch -- only executable
        argv construction is. A plain `line.strip().startswith("#")` skip (the
        shape the sibling `test_no_module_outside_sync_builds_an_rsync_argv`
        already uses) only clears `#`-comments, not a docstring paragraph, so
        this walks the AST for the first statement of the module and of every
        class/function body that is itself a bare string constant -- exactly
        what `ast.get_docstring` recognizes as a docstring -- and collects its
        line span instead.
        """
        lines: set[int] = set()
        tree = ast.parse(text)
        nodes: list[ast.AST] = [tree]
        nodes += [n for n in ast.walk(tree) if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in nodes:
            body = getattr(node, "body", None)
            if not body:
                continue
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                lines.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
        return lines

    def test_no_module_outside_runtime_removes_files_from_the_mirror(self):
        """cassini-1u9o: clears the OTHER half of runtime.py's deferred
        obligation -- runtime.py is now the only module allowed to build a
        box-MIRROR deletion primitive (PRUNE_SH's `rm -f`/`rmdir`), same
        ratchet shape as `test_no_module_outside_runtime_builds_an_rsync_argv`
        just above.

        Scoped to `rm -f`/`rmdir` specifically, not a blanket ban on every
        local-filesystem deletion call: `manifest.py`/`slots.py`'s
        `os.unlink()` (atomic-write temp-file rollback) and `results.py`'s
        `shutil.rmtree()` (housekeeping on a just-pulled, empty LOCAL result
        directory) are a different thing entirely from a sweep against the
        box's own mirror, and banning them here would be scope creep past
        what this ticket's own codebase-wide disease scan found. `--delete`
        is not scanned for separately either: it only ever matters as an
        rsync flag in this codebase, and `test_no_module_outside_runtime_
        builds_an_rsync_argv` above already forbids building any rsync argv
        outside runtime.py at all.
        Local archive retention owns structured Python removal of empty archived
        directories; shell mirror deletion does not move with it.
        """
        offenders = self._mirror_deletions()
        assert not offenders, "a box-mirror deletion primitive was found outside runtime.py:\n  " + "\n  ".join(
            offenders
        )

    @classmethod
    def _mirror_deletions(cls, root: Path = PKG) -> list[str]:
        """Find mirror primitives, allowing only pure local archive rmdir calls."""
        offenders = []
        for mod in modules(root):
            if rel(mod, root) == "runtime.py":
                continue
            text = mod.read_text()
            lines = text.splitlines()
            docstring_lines = cls._docstring_line_ranges(text)
            local_archive_calls = set()
            if rel(mod, root) == "fleet/run_retention.py":
                for node in ast.walk(ast.parse(text)):
                    if (
                        isinstance(node, ast.Expr)
                        and isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Attribute)
                        and isinstance(node.value.func.value, ast.Name)
                        and node.value.func.attr == "rmdir"
                        and not node.value.args
                        and not node.value.keywords
                        and ast.get_source_segment(text, node) == lines[node.lineno - 1].strip()
                    ):
                        local_archive_calls.add(node.lineno)
            for i, line in enumerate(lines, start=1):
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or i in docstring_lines:
                    continue
                if "rm -f" in line or ("rmdir" in line and i not in local_archive_calls):
                    offenders.append(f"{rel(mod, root)}:{i}: {stripped}")
        return offenders

    def test_the_mirror_deletion_scan_reads_subpackages_and_exempts_only_the_top_level_runtime(self, tmp_path):
        """Positive: an `rm -f` in a fleet module, the shape fleet/bake.py's
        builder steps had before they moved into cassini/fleet/bake.sh
        (cassini-2i57.17), and an `rmdir` in fleet/runtime.py, which is not the
        runtime.py that owns the primitive. Negative: that runtime.py's own, and a
        comment."""
        root = plant(
            tmp_path,
            {
                "runtime.py": 'PRUNE_SH = "rm -f -- $f"\n',
                "fleet/bake.py": 'STEP = "rm -f /run/marker"\n',
                "fleet/runtime.py": 'STEP = "rmdir /srv/x"\n',
                "fleet/quiet.py": "# Runs no rm -f.\nVALUE = 1\n",
            },
        )
        assert self._mirror_deletions(root) == [
            'fleet/bake.py:1: STEP = "rm -f /run/marker"',
            'fleet/runtime.py:1: STEP = "rmdir /srv/x"',
        ]

    def test_local_archive_empty_directory_cleanup_does_not_exempt_shell_mirror_deletions(self, tmp_path):
        root = plant(
            tmp_path,
            {
                "fleet/run_retention.py": (
                    "def clean(base):\n"
                    "    base.rmdir()\n"
                    'SHELL = "rmdir /srv/mirror"\n'
                    'def mixed(base):\n    base.rmdir(); shell = "rmdir /srv/mirror"\n'
                    'subprocess.run("rmdir /srv/mirror", shell=True).rmdir()\n'
                ),
                "fleet/other.py": "def clean(base):\n    base.rmdir()\n",
            },
        )
        assert set(self._mirror_deletions(root)) == {
            'fleet/run_retention.py:3: SHELL = "rmdir /srv/mirror"',
            'fleet/run_retention.py:5: base.rmdir(); shell = "rmdir /srv/mirror"',
            'fleet/run_retention.py:6: subprocess.run("rmdir /srv/mirror", shell=True).rmdir()',
            "fleet/other.py:2: base.rmdir()",
        }

    def test_docstring_line_ranges_correctly_skips_a_real_docstring(self):
        """Positive meta-test for `_docstring_line_ranges`: a genuine module
        docstring mentioning `rm -f` (the exact false-positive shape found
        live in lifecycle.py:5/main.py's own function docstring during this
        ticket's codebase-wide disease scan) must be recognized and skipped."""
        text = (
            '"""A module docstring that mentions `docker rm -f` in prose.\n\n'
            "Multiple lines, still part of the same docstring.\n"
            '"""\n\n'
            "def f():\n"
            "    pass\n"
        )
        lines = self._docstring_line_ranges(text)
        # Line 1 ('"""A module docstring...') through line 4 (closing '"""') are
        # the docstring's own span -- the `rm -f` mention on line 1 is inside it.
        assert 1 in lines and 4 in lines
        assert 6 not in lines, "a real code line outside the docstring must never be reported as one"

    def test_a_disguised_rm_f_assigned_to_a_variable_is_not_mistaken_for_a_docstring(self):
        """Negative / regex-slip meta-test: a bare string literal that LOOKS
        like it could be a docstring (triple-quoted, holds `rm -f`) but is
        NOT the first statement of its scope -- the exact shape PRUNE_SH
        itself has (a module-level constant assigned partway through a file)
        -- must NOT be swept into the docstring skip-list. If it were, the
        real guard test above would silently stop catching a genuine
        relocation regression that reintroduced PRUNE_SH outside sync.py."""
        text = '"""Real module docstring, unrelated."""\n\nSOME_CONST = 1\n\nDISGUISED_SH = r"""\nrm -f -- "$f"\n"""\n'
        lines = self._docstring_line_ranges(text)
        assert 5 not in lines and 6 not in lines and 7 not in lines, (
            "a triple-quoted string assigned to a variable (not a docstring position) "
            "was incorrectly treated as a docstring and would hide a real offender"
        )


class TestSyncTargetsTheWorkloadHost:
    @pytest.mark.network
    def test_rsync_goes_to_the_vm_from_the_physical_host(self, tmp_path, monkeypatch):
        """Same P0 as cassini-03k.12, one layer down.

        From the host the tree must still be pushed to the VM — a local copy
        mirrors host-to-host and the machine running the tests never gets it.
        """
        from cassini import sync

        log = tmp_path / "rsync-argv.log"
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        fake = fake_bin / "rsync"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CASSINI_TEST_RSYNC_LOG"\nexit 0\n')
        fake.chmod(0o755)

        monkeypatch.delenv("CASSINI_LOCAL", raising=False)
        monkeypatch.setattr(sync.runtime.socket, "gethostname", lambda: "example.example.invalid")
        monkeypatch.setenv("CASSINI_TEST_RSYNC_LOG", str(log))
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

        src = tmp_path / "tree"
        src.mkdir()
        (src / "f.txt").write_text("x")
        sync.rsync_push(str(src), "/srv/sa-tests/sa-deadbeef", files_from=None)

        argv = log.read_text()
        assert "-e ssh" in argv, f"pushed locally from the physical host: {argv}"
        assert f"{sync.runtime.host()}:" in argv, f"pushed somewhere other than the VM: {argv}"


class TestKnownBugWasCarriedOverThenFixedOnItsOwnTicket:
    def test_latest_stamp_dir_now_orders_chronologically(self, tmp_path):
        """FLIPPED by cassini-03k.9, exactly as this test said it would be.

        While cassini-03k.1.4 moved this function between modules, the same
        assertion pinned the BUGGY day-major behaviour — so the move was
        provably faithful and could not smuggle in a behaviour change. The fix
        then arrived on its own ticket, with its own boundary regression tests
        (see TestStampOrderingAcrossBoundaries), and flipping this assertion is
        what records that the change was deliberate rather than incidental.
        """
        from cassini import results

        tr = tmp_path / "test-results"
        tr.mkdir()
        for name in ("innet_310724_1200", "innet_010825_1200"):
            (tr / name).mkdir()
            os.utime(tr / name, (1_700_000_000, 1_700_000_000))

        picked = os.path.basename(results._latest_stamp_dir_unchecked(str(tmp_path)))
        assert picked == "innet_010825_1200", "1 Aug 2025 is newer than 31 Jul 2024"


class TestTheCliStillWorks:
    def test_saci_help_runs(self):
        """The cheapest possible check that the package still imports as a whole."""
        out = subprocess.run(
            ["python3", "-c", "from cassini.main import app; print('ok')"],
            capture_output=True,
            text=True,
            cwd=str(PKG.parent),
        )
        assert out.returncode == 0, out.stderr


class TestStampOrderingAcrossBoundaries:
    """cassini-03k.9: the names are DDMMYY, so comparing the regex groups as a
    tuple sorts by DAY first.

    Confirmed from the producer, not inferred: run_all_tests.sh:111 builds the
    directory as `innet_$(date +%d%m%y_%H%M)`.

    Within a single month day-major happens to agree with chronology, which is
    why this never surfaced. It breaks whenever the day number DECREASES as time
    advances — every month boundary, every year boundary.
    """

    def _tree(self, tmp_path, names):
        tr = tmp_path / "test-results"
        tr.mkdir()
        for n in names:
            (tr / n).mkdir()
            os.utime(tr / n, (1_700_000_000, 1_700_000_000))
        return str(tmp_path)

    def test_a_month_boundary_picks_the_newer_run(self, tmp_path):
        """31 Jul vs 1 Aug: day-major puts 31 above 01 and returns last month."""
        from cassini import results

        root = self._tree(tmp_path, ["innet_310726_1200", "innet_010826_1200"])
        assert os.path.basename(results._latest_stamp_dir_unchecked(root)) == "innet_010826_1200"

    def test_a_year_boundary_picks_the_newer_run(self, tmp_path):
        """31 Dec 2025 vs 1 Jan 2026 — a year of staleness served as fresh."""
        from cassini import results

        root = self._tree(tmp_path, ["innet_311225_2300", "innet_010126_0100"])
        assert os.path.basename(results._latest_stamp_dir_unchecked(root)) == "innet_010126_0100"

    def test_same_month_ordering_is_unchanged(self, tmp_path):
        """The case that already worked must keep working — this is the ordering
        90% of real runs exercise."""
        from cassini import results

        root = self._tree(tmp_path, ["innet_120826_2349", "innet_130826_0005"])
        assert os.path.basename(results._latest_stamp_dir_unchecked(root)) == "innet_130826_0005"


class TestTheBareStampFormIsRecognizedButAnchored:
    """cassini-da5: run_all_tests_host.sh's `quick` mode writes
    `test-results/DDMMYY_HHMM/` — the same stamp shape run_all_tests.sh uses,
    minus the `innet_` prefix. Before this, that directory was invisible to
    latest_stamp_dir/stamp_time entirely, so status silently fell back to
    whatever older innet_-prefixed directory happened to exist and reported
    real, current totals as stale.

    The regex is anchored with fullmatch (not search/match) specifically so
    widening it to make the prefix optional does not also make it match a
    longer, unrelated directory name that merely CONTAINS a stamp-shaped
    substring — the architect review's own condition for accepting the fix.
    """

    def test_a_bare_stamp_directory_is_found_as_the_latest(self, tmp_path):
        from cassini import results

        tr = tmp_path / "test-results"
        tr.mkdir()
        (tr / "150826_2127").mkdir()
        assert os.path.basename(results._latest_stamp_dir_unchecked(str(tmp_path))) == "150826_2127"

    def test_a_bare_stamp_directory_has_its_time_read(self, tmp_path):
        from cassini import results

        assert results.stamp_time("test-results/150826_2127") == datetime(2026, 8, 15, 21, 27, tzinfo=timezone.utc)

    def test_a_longer_name_merely_containing_a_stamp_substring_does_not_match(self, tmp_path):
        """A plausible false positive: a directory whose name is not itself a
        stamp but happens to contain one as a substring must not be read as
        one — this is exactly what fullmatch (vs. search/match) rules out."""
        from cassini import results

        assert results.stamp_time("test-results/backup_of_150826_2127_old") is None

    def test_a_bare_stamp_run_outranks_an_older_prefixed_one(self, tmp_path):
        from cassini import results

        root = self._tree(tmp_path, ["innet_140826_0900", "150826_2127"])
        assert os.path.basename(results._latest_stamp_dir_unchecked(root)) == "150826_2127"

    def _tree(self, tmp_path, names):
        tr = tmp_path / "test-results"
        tr.mkdir()
        for n in names:
            (tr / n).mkdir()
        return str(tmp_path)


class TestTheWrapperRequiresCassiniByName:
    """One name, and it is `cassini`.

    A compatibility fallback to the old name was written and then removed on
    purpose: the guard is the single place that decides WHICH BINARY RUNS, so
    accepting the old spelling there is what would keep the old spelling alive
    indefinitely. If the binary is missing the fix is to install it.
    """

    def _wrapper(self) -> str:
        from pathlib import Path

        return (Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run").read_text()

    def test_it_requires_cassini(self):
        body = self._wrapper()
        assert "command -v cassini" in body

    def test_it_does_not_fall_back_to_the_old_name(self):
        body = self._wrapper()
        assert "for _c in cassini saci" not in body
        assert "command -v saci" not in body

    def test_it_invokes_cassini_directly(self):
        body = self._wrapper()
        assert "cassini start-run" in body

    def test_the_failure_tells_you_how_to_fix_it(self):
        """Exiting 127 with 'not on PATH' and no remedy is how a person ends up
        building a shim instead of installing the tool."""
        body = self._wrapper()
        assert "uv tool install" in body
        assert "exit 127" in body


class TestOnlyOneEntryPointIsInstalled:
    def test_the_saci_alias_is_gone(self):
        from pathlib import Path

        pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
        scripts = pyproject.split("[project.scripts]", 1)[1].split("[", 1)[0]
        declared = [
            ln.split("=")[0].strip() for ln in scripts.splitlines() if "=" in ln and not ln.strip().startswith("#")
        ]
        assert "saci" not in declared, f"the old name is still installable: {declared}"
        assert "cassini" in declared


class TestAttachAsksTheDaemonNotTheFilesystem:
    """Three proxies replaced by the one question they were standing in for.

        [ -f "$runsh" ] && [ ! -f "$runexit" ] && pgrep -f "$runsh"

    Wrong in both directions. An exit file never written by a hard-killed run
    made a DEAD run look live (cassini-03k.16, a real user-visible bug: `run`
    attached to a finished run instead of launching). And neither the
    .sa-run.sh nor its process exists for a supervisor-path run, so a LIVE one
    looked dead.
    """

    def _wrapper(self) -> str:
        from pathlib import Path

        return (Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run").read_text()

    def test_attach_uses_the_label_query(self):
        assert 'cassini is-live "$id"' in self._wrapper()

    def test_the_heuristic_is_gone_entirely(self):
        """It survived a while as a fallback for a missing CLI, then went with
        the payload — the fallback referenced $runsh/$runexit, deleted alongside
        it, so it expanded to empty and tested nothing. A guard that looked like
        a safety net and was a no-op."""
        assert "pgrep -f" not in self._wrapper()

    def test_a_missing_cli_is_fatal_rather_than_silent(self):
        """There is nothing to fall back TO now. The dangerous outcome is still
        launching a second run on top of a live one, so an absent CLI must stop
        the wrapper rather than let it guess."""
        body = self._wrapper()
        assert "exit 127" in body and "is not on PATH" in body


class TestTheLegacyNameShims:
    """`saci` and `sa-top` are signposts, not implementations.

    One path, called cassini. The old names keep working so muscle memory, old
    scripts and agent instructions are not broken all at once — but they proxy
    through, so there is nothing to keep in step.
    """

    def _shim(self, name: str) -> str:
        from pathlib import Path

        return (Path(__file__).resolve().parent.parent / "bin" / name).read_text()

    def test_saci_proxies_every_argument(self):
        body = self._shim("saci")
        assert 'exec cassini "$@"' in body, "arguments are not passed through verbatim"

    def test_sa_top_proxies_to_the_subcommand(self):
        assert 'exec cassini top "$@"' in self._shim("sa-top")

    def test_they_exec_rather_than_wrap(self):
        """exec, so the exit code is cassini's and no extra process sits in the
        signal path — a Ctrl-C must reach the real command."""
        for name in ("saci", "sa-top"):
            assert "exec cassini" in self._shim(name)

    def test_the_notice_goes_to_stderr(self):
        """Callers capture stdout (`sup=$(cassini start-run ...)`). A notice in a
        data channel is how a warning becomes a bug — which already happened once
        here, with a cleanup message captured as a container name."""
        for name in ("saci", "sa-top"):
            body = self._shim(name)
            assert ">&2" in body, f"{name} prints its notice to stdout"

    def test_they_say_what_to_use_instead(self):
        for name in ("saci", "sa-top"):
            assert "cassini" in self._shim(name)


def _fake_box_runtime(monkeypatch, sync_mod):
    """Stand in for the box: a dict of `path -> content`, plus a log of every
    `uv tool install` call, driven by parsing the exact `cat`/`printf` command
    strings `sync._read_box_file`/`_write_box_file` build.

    This is deliberately NOT `lambda *a, **k: _ok()` (the pre-cassini-0cz0
    stub every test in this class used to share). That blanket stub answers
    every `cat` with an empty read, which can never equal a real fingerprint
    — so it can only ever exercise the "always push" path and cannot tell a
    verified skip from a skip that never checked. A fake with STATE is what
    lets a second call see what the first one actually wrote, the same
    round trip a real box provides.
    """
    box: dict[str, str] = {}
    reinstalls: list[str] = []

    def fake_run_remote(cmd: str, *, check: bool = True, **kw) -> subprocess.CompletedProcess:
        if cmd.startswith("cat "):
            path = shlex.split(cmd)[1].replace("$HOME/", "~/", 1)
            return _ok(box.get(path, ""))
        if cmd.startswith("printf "):
            tokens = shlex.split(cmd)
            gt = tokens.index(">")
            content, path = tokens[gt - 1], tokens[gt + 1].replace("$HOME/", "~/", 1)
            box[path] = content
            return _ok()
        if "uv tool install" in cmd:
            reinstalls.append(cmd)
            return _ok()
        raise AssertionError(f"unexpected run_remote command in this fake: {cmd!r}")

    monkeypatch.setattr(sync_mod.runtime, "_run_remote", fake_run_remote)
    return box, reinstalls


@pytest.fixture(autouse=True)
def _fake_resolved_source_root(monkeypatch, tmp_path):
    """cassini-98u1: push_box_copy() now resolves its `root` via
    `srccache.resolved_source_root()` instead of `__file__`, and that
    function does a real `git clone`/`fetch` by default — wrong for this
    file's ~15 pre-existing tests, none of which are ABOUT root resolution;
    they are about rsync/reinstall/stamp behavior GIVEN a root. Faking it
    here keeps them offline and fast.

    This must never be the only thing standing between the new primitive and
    a real assertion — see tests/test_srccache.py for the real, end-to-end
    git-cache resolution and the proof that these two production call sites
    actually use its return value, not a stub. `TestPushRefusesANonSourceRoot`
    below overrides this per-test (a monkeypatch call inside a test body runs
    after this fixture and wins), because it specifically needs to control
    whether the resolved root looks like a real checkout or not.
    """
    from cassini import sync as sync_mod

    fake_root = tmp_path / "fake-resolved-source-root"
    fake_root.mkdir(exist_ok=True)
    (fake_root / "pyproject.toml").write_text('[project]\nname = "cassini"\n')
    monkeypatch.setattr(sync_mod.srccache, "resolved_source_root", lambda: str(fake_root))
    return fake_root


class TestTheBoxSyncSkipsWorkItAlreadyDid:
    """push_box_copy's fast path used to be a LOCAL stamp: "have I, this
    process, already sent the current fingerprint". cassini-0cz0 found that
    answers the wrong question for a SHARED destination — a second local tree
    can rsync something else into the box between two of this tree's own
    pushes, and a local note has no way to see that. The box ran ~7 hours
    stale in production while its pusher's own stamp still read "current".

    The fix (see push_box_copy()'s own docstring for the live measurement
    that justified it) is the same pattern `_assert_image_matches_source()`
    already uses for the image: stamp the fingerprint INTO the box's own
    copy, read THAT back, and only skip when the artifact itself — not a
    note beside it — says nothing changed.
    """

    def test_a_second_call_with_no_change_does_no_work(self, tmp_path, monkeypatch):
        from cassini import sync as sync_mod

        calls = []
        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: calls.append(a) or _ok())
        _fake_box_runtime(monkeypatch, sync_mod)

        sync_mod.push_box_copy()
        sync_mod.push_box_copy()
        rsynced = [c for c in calls if c[0] == "rsync"]
        assert len(rsynced) == 1, (
            f"rsynced twice for one unchanged tree: {len(rsynced)} -- the second call should have found "
            "its own fingerprint already stamped into the box's copy and skipped"
        )

    def test_a_changed_tree_syncs_again(self, tmp_path, monkeypatch):
        from cassini import sync as sync_mod

        calls = []
        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: calls.append(a) or _ok())
        _fake_box_runtime(monkeypatch, sync_mod)

        fp = ["aaa", "bbb"]
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: fp.pop(0))
        sync_mod.push_box_copy()
        sync_mod.push_box_copy()
        rsynced = [c for c in calls if c[0] == "rsync"]
        assert len(rsynced) == 2, "a changed tree did not reach the box"

    def test_a_second_tree_reverting_the_box_between_pushes_is_detected(self, tmp_path, monkeypatch):
        """The ORIGINAL cassini-0cz0 incident, reproduced: a second local tree
        pushes something ELSE to the box between two invocations from THIS
        tree. Before the fix, this tree's own local stamp still read "current"
        (it never changed) and the second call skipped forever, leaving the
        box on the other tree's content. After the fix, this tree asks the
        box directly and sees its own fingerprint is no longer there."""
        from cassini import sync as sync_mod

        calls = []
        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: calls.append(a) or _ok())
        box, _reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "this-tree")

        sync_mod.push_box_copy()
        assert len([c for c in calls if c[0] == "rsync"]) == 1
        assert box["~/cassini/.cassini-fingerprint"] == "this-tree"

        # A SECOND, unrelated local tree overwrites the box in between —
        # exactly what push_box_copy's own rsync --delete does when invoked
        # from a different worktree. This tree's local stamp is untouched.
        box["~/cassini/.cassini-fingerprint"] = "some-other-tree"

        sync_mod.push_box_copy()
        rsynced = [c for c in calls if c[0] == "rsync"]
        assert len(rsynced) == 2, (
            "a box reverted by a second tree was not re-pushed -- this tree's local stamp still claimed "
            "current and the box's own (differing) fingerprint was not consulted"
        )
        assert box["~/cassini/.cassini-fingerprint"] == "this-tree", "the box was not restored to this tree's content"

    def test_a_changed_tree_also_triggers_a_venv_reinstall(self, tmp_path, monkeypatch):
        """cassini-qay.14. The rsync alone leaves the box's venv stale — its
        site-packages are resolved once at install time and nothing else
        touches them. A dependency added to pyproject.toml/uv.lock must also
        reinstall the tool, or the */15 cron starts failing with ImportError
        on every fire."""
        from cassini import sync as sync_mod

        calls = []
        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: calls.append(a) or _ok())
        _box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "aaa")

        sync_mod.push_box_copy()
        assert reinstalls, "a real sync did not trigger a venv reinstall"
        assert "--reinstall" in reinstalls[0], "not forcing a fresh dependency resolve"

    def test_a_failed_sync_is_not_recorded_as_done(self, tmp_path, monkeypatch):
        """Stamping before knowing it worked would make one transient ssh failure
        permanent — every later call would skip, and the box would sit on old
        code with nothing ever retrying."""
        from cassini import sync as sync_mod

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(
            sync_mod.subprocess, "run", lambda a, **k: type("R", (), {"returncode": 1, "stdout": "", "stderr": "x"})()
        )
        sync_mod.push_box_copy()
        assert not (tmp_path / "stamp").exists(), "a failed sync was recorded as done"


class TestPushRefusesANonSourceRoot:
    """cassini-068q, updated by cassini-98u1. `root` used to come from
    `os.path.dirname(os.path.dirname(os.path.abspath(__file__)))`, correct
    only for an editable install — a WHEEL install's `__file__` resolves
    inside site-packages/, so `root` held only the packaged `cassini/`
    module, missing pyproject.toml/uv.lock/Dockerfile.supervisor/everything
    else. The rsync below runs `--delete`, so pushing that incomplete root
    would ERASE those files from the box's shared copy rather than merely
    fail to update them.

    cassini-98u1 replaced that `__file__` derivation with
    `srccache.resolved_source_root()`, so these tests now drive the root
    through THAT seam instead of `sync_mod.__file__` — this class's own
    claim (a broken root is refused before any rsync; a real one reaches it
    unaffected) is unchanged, only how a test manufactures each root is.

    Both directions of `_assert_source_root()` are exercised here: a
    resolved root that is missing pyproject.toml (synthesized, matching a
    wheel install's own shape, and matching what a `srccache` refresh
    failure with no prior cache would produce) must be refused before any
    rsync runs at all; an ordinary resolved root that genuinely has
    pyproject.toml must be completely unaffected.
    """

    def test_a_root_missing_pyproject_toml_is_refused_before_any_rsync(self, tmp_path, monkeypatch):
        from cassini import sync as sync_mod

        # A scratch tree shaped like what a wheel install's __file__ used to
        # resolve to (or what a from-scratch srccache clone would look like
        # if it somehow produced an incomplete tree): a `cassini/` package
        # directory with no pyproject.toml anywhere above it. Never a real
        # checkout, never a real repo root.
        fake_site_packages = tmp_path / "fake-wheel-site-packages"
        (fake_site_packages / "cassini").mkdir(parents=True)

        monkeypatch.setattr(sync_mod.srccache, "resolved_source_root", lambda: str(fake_site_packages))
        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "deadbeef")
        # Throwaway local scratch destination only (never a real remote host),
        # per this ticket's own acceptance criteria.
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        calls: list[list[str]] = []
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: calls.append(a) or _ok())
        _fake_box_runtime(monkeypatch, sync_mod)

        with pytest.raises(sync_mod.NotASourceCheckout):
            sync_mod.push_box_copy()

        assert not calls, f"rsync ran against a non-source root instead of being refused first: {calls}"
        assert not (tmp_path / "stamp").exists(), "a refused push must not be recorded as done"

    def test_the_real_repo_root_is_completely_unaffected(self, tmp_path, monkeypatch):
        """Mutation-verify the other direction: an ordinary, correctly-sourced
        resolved root (one that does have pyproject.toml) must reach the
        rsync exactly as before this ticket's fix. `_fake_resolved_source_root`
        (this file's autouse fixture) already sets this scenario up; this
        test just documents and pins it explicitly rather than relying on
        the fixture's default silently doing the right thing."""
        from cassini import sync as sync_mod

        fake_root = tmp_path / "fake-real-checkout"
        fake_root.mkdir()
        (fake_root / "pyproject.toml").write_text('[project]\nname = "cassini"\n')
        monkeypatch.setattr(sync_mod.srccache, "resolved_source_root", lambda: str(fake_root))
        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "deadbeef")
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        calls: list[list[str]] = []
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: calls.append(a) or _ok())
        _fake_box_runtime(monkeypatch, sync_mod)

        sync_mod.push_box_copy()  # must not raise

        rsynced = [c for c in calls if c[0] == "rsync"]
        assert rsynced, "a real checkout's push must still reach rsync -- the new guard must not block it"


class TestTheReinstallIsRestrainedToDependencyChanges:
    """cassini-hnco. `uv tool install --reinstall --editable ~/cassini`
    rewrites THIS MACHINE's shared, machine-wide `cassini` install pointer.
    On the workload host, that machine is the SAME one every ordinary
    interactive session's `cassini` command resolves through — so firing it
    on every successful push (the pre-fix behaviour) re-pointed the CLI at a
    directory whose entire contract is "may be overwritten wholesale by
    whichever tree pushed here last", confirmed live in production.

    The fix gates the reinstall on `_deps_fingerprint()` (pyproject.toml +
    uv.lock only), verified against what the box's copy was last reinstalled
    FROM — not "the rsync succeeded", which is true for every ordinary
    code-only edit.
    """

    def test_a_code_only_change_rsyncs_but_does_not_reinstall(self, tmp_path, monkeypatch):
        from cassini import sync as sync_mod

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "aaa")
        # Two different trees with IDENTICAL dependencies -- the common case
        # on one machine with many worktrees of the same repo.
        monkeypatch.setattr(sync_mod, "_deps_fingerprint", lambda root: "same-deps")

        sync_mod.push_box_copy()
        assert reinstalls, "the first-ever push must still reinstall -- the box has no deps stamp yet"
        reinstalls.clear()

        # A second tree pushes different CODE but the same dependencies.
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "bbb")
        sync_mod.push_box_copy()
        assert box["~/cassini/.cassini-fingerprint"] == "bbb", "the code-only push did not reach the box"
        assert not reinstalls, (
            f"a code-only push re-triggered the reinstall, which rewrites the shared install pointer: {reinstalls}"
        )

    def test_a_dependency_change_still_reinstalls(self, tmp_path, monkeypatch):
        from cassini import sync as sync_mod

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        _box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        fp = ["aaa", "bbb"]
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: fp.pop(0))
        deps = ["deps-1", "deps-2"]
        monkeypatch.setattr(sync_mod, "_deps_fingerprint", lambda root: deps.pop(0))

        sync_mod.push_box_copy()
        reinstalls.clear()
        sync_mod.push_box_copy()
        assert reinstalls, "a genuine dependency change did not reinstall -- the */15 cron would ImportError"

    def test_a_failed_reinstall_does_not_stamp_the_deps_fingerprint(self, tmp_path, monkeypatch):
        """Stamping a reinstall that failed would make the failure permanent —
        the same 'never record success you have not observed' rule this
        module already applies to the rsync stamp itself."""
        from cassini import sync as sync_mod

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        box = {}

        def failing_run_remote(cmd: str, *, check: bool = True, **kw) -> subprocess.CompletedProcess:
            if cmd.startswith("cat "):
                return _ok(box.get(shlex.split(cmd)[1], ""))
            if cmd.startswith("printf "):
                tokens = shlex.split(cmd)
                gt = tokens.index(">")
                box[tokens[gt + 1]] = tokens[gt - 1]
                return _ok()
            if "uv tool install" in cmd:
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": "boom"})()
            raise AssertionError(cmd)

        monkeypatch.setattr(sync_mod.runtime, "_run_remote", failing_run_remote)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "aaa")
        monkeypatch.setattr(sync_mod, "_deps_fingerprint", lambda root: "deps-1")

        sync_mod.push_box_copy()
        assert "~/cassini/.cassini-deps-fingerprint" not in box, "a failed reinstall was recorded as done"

    def test_cassini_hnco_original_repro_a_second_trees_ordinary_push_does_not_repoint_the_shared_cli(
        self, tmp_path, monkeypatch
    ):
        """The ORIGINAL cassini-hnco incident: on the workload host,
        `on_workload_host()` is true and push_box_copy()'s rsync + reinstall
        collapse to a LOCAL operation on THIS machine -- the same machine
        every ordinary interactive `cassini` invocation resolves its global
        install pointer through (`~/.local/share/uv/tools/cassini/uv-receipt.
        toml`). Before this fix, ANY session running an ordinary `cassini
        test`/`cassini run` that reached this path re-pointed every OTHER
        session's installed CLI at `~/cassini`, silently, as a side effect of
        a successful sync -- confirmed live in production.

        Simulated here: 'this session' pushes once, then a DIFFERENT
        worktree ('a second tree', same dependencies -- the ordinary case on
        one machine with many worktrees of one repo) pushes its own,
        different code while this session is still running. The claim under
        test is narrow and behavioural: that second, concurrent, ordinary
        push must not touch the install pointer (i.e. never call `uv tool
        install`) -- the exact mechanism that silently started running the
        other tree's code."""
        from cassini import sync as sync_mod

        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert sync_mod.runtime.on_workload_host() is True, "test setup: this must be the workload-host branch"
        # `_BOX_ROOT` only expands on this branch (see push_box_copy()'s own
        # comment on why) -- the fake box's keys must match, or every read
        # would miss and this test would pass for the wrong reason.
        deps_key = os.path.join(os.path.expanduser(sync_mod._BOX_ROOT), sync_mod._DEPS_FINGERPRINT_FILE)

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(sync_mod, "_deps_fingerprint", lambda root: "shared-deps-across-worktrees")

        # THIS session, first push -- deps stamp is new, so this one legitimately
        # reinstalls once (the first-ever install for this box copy).
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "this-session-fingerprint")
        sync_mod.push_box_copy()
        assert reinstalls, "the very first push must still install -- there is no prior receipt to trust"
        reinstalls.clear()
        pointer_after_this_session = box.get(deps_key)

        # A SECOND, unrelated worktree -- concurrently, on the same machine --
        # runs an ordinary `cassini test`, reaching this same function with
        # its OWN different code but the SAME dependency files.
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "second-tree-fingerprint")
        sync_mod.push_box_copy()

        assert not reinstalls, (
            f"the second tree's ordinary push re-pointed the shared CLI install: {reinstalls} -- this is "
            "cassini-hnco's own mechanism, firing on a ordinary sync rather than a real dependency change"
        )
        assert box.get(deps_key) == pointer_after_this_session, (
            "the install pointer's own record moved even though nothing that pointer describes changed"
        )


class TestTheReinstallIsSerializedAgainstOtherActorsOnTheSameBox:
    """cassini-768z. cassini-hnco (see the class above) restrained the
    reinstall to fire only on a genuine dependency change, which closed the
    common case — but said nothing about two actors on the same box BOTH
    observing that same genuine change and racing each other's rewrite of
    the one shared `uv tool install` pointer. `_run_reinstall_locked()`
    wraps the actual reinstall in a `flock` scoped to the box's own copy —
    not to any one caller's source tree — so concurrent reinstalls queue
    instead of stomping on one venv's site-packages at once.
    """

    def test_the_reinstall_command_is_wrapped_in_a_box_scoped_flock(self, tmp_path, monkeypatch):
        from cassini import sync as sync_mod

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        _box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda **k: "aaa")

        sync_mod.push_box_copy()
        assert reinstalls, "a real sync did not trigger a venv reinstall"
        cmd = reinstalls[0]
        assert cmd.startswith("flock "), f"the reinstall no longer serializes against a lock: {cmd!r}"
        assert f"$HOME/cassini/{sync_mod._REINSTALL_LOCK_FILE}" in shlex.split(cmd), (
            f"the lock is not scoped to the box's own shared copy: {cmd!r}"
        )
        assert "uv tool install" in cmd and "--reinstall" in cmd, "the real reinstall command is no longer run"

    def test_the_lock_key_is_the_same_regardless_of_which_tree_calls_it(self, tmp_path, monkeypatch):
        """The whole point: TWO different worktrees on one box must queue
        against the SAME lock file, not one keyed by each caller's own
        source root — a per-caller lock would not serialize anything."""
        from cassini import sync as sync_mod

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        _box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        fp = ["tree-one", "tree-two"]
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda **k: fp.pop(0))
        deps = ["deps-1", "deps-2"]
        monkeypatch.setattr(sync_mod, "_deps_fingerprint", lambda root: deps.pop(0))

        sync_mod.push_box_copy()
        sync_mod.push_box_copy()
        assert len(reinstalls) == 2, "both genuine dependency changes should have attempted a reinstall"
        lock_paths = {cmd.split()[2] for cmd in reinstalls}
        assert len(lock_paths) == 1, (
            f"two different trees locked two different files, serializing nothing: {lock_paths}"
        )

    def test_a_lock_that_cannot_be_acquired_in_time_is_handled_like_any_other_reinstall_failure(
        self, tmp_path, monkeypatch
    ):
        """A flock timeout (another session still holding the lock) returns a
        non-zero CompletedProcess without ever having run `uv`. That must
        flow through the exact same never-raise, don't-stamp-on-failure path
        as a real reinstall failure — not a new, separate failure mode."""
        from cassini import sync as sync_mod

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        box = {}

        def timed_out_run_remote(cmd: str, *, check: bool = True, **kw) -> subprocess.CompletedProcess:
            if cmd.startswith("cat "):
                return _ok(box.get(shlex.split(cmd)[1], ""))
            if cmd.startswith("printf "):
                tokens = shlex.split(cmd)
                gt = tokens.index(">")
                box[tokens[gt + 1]] = tokens[gt - 1]
                return _ok()
            if cmd.startswith("flock "):
                # Simulates flock's own -w timeout: never even reaches `uv`.
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()
            raise AssertionError(cmd)

        monkeypatch.setattr(sync_mod.runtime, "_run_remote", timed_out_run_remote)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda **k: "aaa")
        monkeypatch.setattr(sync_mod, "_deps_fingerprint", lambda root: "deps-1")

        sync_mod.push_box_copy()  # must not raise
        assert "~/cassini/.cassini-deps-fingerprint" not in box, "a timed-out lock was recorded as a done reinstall"


class TestTheReinstallOnlyForcesEditableWhereItIsActuallyNeeded:
    """cassini-b2fp. `_run_reinstall_locked()` used to hardcode `--editable`
    unconditionally, regardless of which branch (`on_workload_host()`) built
    the command. That was correct BEFORE cassini-98u1: push_box_copy() itself
    used to resolve its own source root from `__file__`, which only resolves
    correctly for an editable install, so the process running this code had
    to BE an editable install for push_box_copy() to work at all. cassini-98u1
    replaced that with `srccache.resolved_source_root()` (an independent git
    cache, decoupled from how THIS process is installed), so that reason is
    gone -- but a SECOND, independent reason survives it untouched:
    fingerprint.py's own comment records that the box's `*/15` reaper cron
    entrypoint (`/home/sacirunner/.local/bin/cassini reap`) is ITSELF an
    editable install pointing at `~/cassini/cassini`, specifically so the
    rsync this module already runs on every push is enough, on its own, to
    keep the cron's CODE current -- only a genuine dependency change needs
    the heavier reinstall (cassini-qay.14). Nothing about cassini-98u1
    changed that; it is a fact about the BOX's install, not about how
    push_box_copy() resolves ITS OWN root.

    The two branches this function's caller already distinguishes
    (`on_workload_host()`, used by `_transport()`/`box_root` two lines above
    the call) turn out to name exactly the two different machines/pointers at
    stake:

    - OFF the workload host (the ordinary case: a real client -- a laptop, or
      the physical host -- reaching the real box over ssh) this reinstall's
      target, `~/cassini`, is ALWAYS the box's own shared account -- the same
      one the reaper cron reads from. It never touches the calling client's
      own, separate `cassini` install. Editable here costs the caller
      nothing and is the one thing keeping the cron's cheap rsync-refresh
      working.

    - ON the workload host (either genuinely running there, or
      `CASSINI_LOCAL=1` simulating it for local dev/testing --
      `TestTheReinstallIsRestrainedToDependencyChanges`'s own
      `test_cassini_hnco_original_repro_...` test above already documents
      this exact branch as "the SAME machine every ordinary interactive
      session's `cassini` command resolves through") this reinstall's target
      is THIS SAME MACHINE's own `~/cassini` -- so forcing `--editable` here
      repoints the CALLER's OWN interactive `cassini` tool, silently undoing
      a user's explicit, standing decision to run a clean, non-editable
      install. Confirmed live (cassini-b2fp): the local install reverted to
      an editable mirror at least 3 times in one day, once serving code that
      predated cassini-98u1/srccache.py entirely and caused a crash
      misdiagnosed as an unrelated bug.
    """

    def test_on_the_workload_host_the_reinstall_does_not_force_editable(self, tmp_path, monkeypatch):
        from cassini import sync as sync_mod

        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert sync_mod.runtime.on_workload_host() is True, "test setup: this must be the local branch"

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        _box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "aaa")

        sync_mod.push_box_copy()

        assert reinstalls, "a real sync did not trigger a venv reinstall"
        assert "--editable" not in reinstalls[0], (
            "on the workload host this reinstall's target IS the calling machine's own interactive "
            f"cassini install -- forcing --editable here silently reverts a deliberately non-editable "
            f"install: {reinstalls[0]!r}"
        )

    def test_the_reinstall_exports_local_bin_onto_path(self, tmp_path, monkeypatch):
        """cassini-qwv9: `~/.local/bin` (where uv actually installs to) is
        not on PATH by default for the plain non-interactive shell this
        command runs in -- confirmed live, identical bare PATH for a brand
        new identity and for sacirunner's own long-standing one. Without
        this export, `uv tool install` here fails with 'uv: command not
        found' even when uv genuinely is installed, exactly the reported
        symptom."""
        from cassini import sync as sync_mod

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        _box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "aaa")

        sync_mod.push_box_copy()

        assert reinstalls, "a real sync did not trigger a venv reinstall"
        assert 'export PATH="$HOME/.local/bin:$PATH"' in reinstalls[0], (
            f"the reinstall command does not put uv's own install location on PATH first: {reinstalls[0]!r}"
        )

    def test_off_the_workload_host_the_reinstall_still_keeps_the_box_editable(self, tmp_path, monkeypatch):
        from cassini import sync as sync_mod

        monkeypatch.setenv("CASSINI_LOCAL", "0")
        assert sync_mod.runtime.on_workload_host() is False, "test setup: this must be the remote/ssh branch"

        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: _ok())
        _box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "aaa")

        sync_mod.push_box_copy()

        assert reinstalls, "a real sync did not trigger a venv reinstall"
        assert "--editable" in reinstalls[0], (
            "off the workload host this reinstall targets ONLY the box's own shared install, which the "
            "*/15 reaper cron reads from directly (fingerprint.py) and relies on staying editable so "
            "rsync alone keeps its code current between reinstalls -- dropping --editable here would "
            f"regress cassini-qay.14 and freeze the cron's code at whatever this reinstall lands: "
            f"{reinstalls[0]!r}"
        )

    def test_on_the_workload_host_a_box_placement_chose_gets_its_copy_and_stays_editable(self, tmp_path, monkeypatch):
        """cassini-2i57.43. On the workload host, once placement pinned
        another machine for the run, the box copy is that machine's: the copy
        goes to its `~/cassini` over the ssh hop, unexpanded so its own shell
        expands it, the fingerprints are stamped there, and the reinstall
        keeps that box's install editable, as it does from the Mac. Asking
        only `on_workload_host()` sent the copy into this machine's own home
        directory and reinstalled this machine's cassini non-editable."""
        from cassini import sync as sync_mod

        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setenv(sync_mod.runtime.HOST_ENV, "fleet-spot-1")
        monkeypatch.setenv(sync_mod.runtime.HOST_ORIGIN_ENV, "fleet-spot-1 placed by the fleet")
        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        copies: list[list[str]] = []
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: copies.append(list(a)) or _ok())
        box, reinstalls = _fake_box_runtime(monkeypatch, sync_mod)
        monkeypatch.setattr(sync_mod, "source_fingerprint", lambda root=None: "aaa")

        sync_mod.push_box_copy()

        [copy] = copies
        assert copy[-1] == "fleet-spot-1:~/cassini/" and copy[copy.index("-e") + 1].startswith("ssh "), copy
        assert box and all(path.startswith("~/cassini/") for path in box), f"stamped outside the box's ~/cassini: {box}"
        assert reinstalls and "--editable" in reinstalls[0], reinstalls


def _ok(stdout: str = ""):
    return type("R", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()


class TestTheStampIsAboutOneBoxNotAll:
    """A stamp saying "already pushed" must say WHICH box it was pushed to.

    The first version wrote a single `box-fingerprint` file, so
    `REMOTE_TEST_HOST=other-box cassini run` would read a stamp written for the
    usual box, decide the push was done, and leave the other machine silently
    without the code — no error, nothing to notice, and a reaper there running
    whatever it had.

    This is the SAME defect fixed hours earlier by making the docker context
    per-host, whose comment reads "one context name that can point at a machine
    the caller did not ask for is the addressing bug this epic exists to end".
    Reintroduced in a cache path minutes later, which is a fair measure of how
    little a lesson generalises on its own.
    """

    def test_two_hosts_do_not_share_a_stamp(self, monkeypatch):
        from cassini import sync as sync_mod

        monkeypatch.setenv("REMOTE_TEST_HOST", "box-one")
        one = sync_mod._box_stamp_path()
        monkeypatch.setenv("REMOTE_TEST_HOST", "box-two")
        assert sync_mod._box_stamp_path() != one

    def test_a_second_host_still_gets_the_push(self, tmp_path, monkeypatch):
        """The behaviour the shared stamp broke, driven end to end."""
        from cassini import sync as sync_mod

        calls = []
        monkeypatch.setattr(
            sync_mod, "_box_stamp_path", lambda: str(tmp_path / f"stamp-{os.environ['REMOTE_TEST_HOST']}")
        )
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: calls.append(a) or _ok())
        # Same incidental reinstall call as the class above (cassini-ufr) —
        # not this test's own claim, which is only about the rsync target.
        monkeypatch.setattr(sync_mod.runtime, "_run_remote", lambda *a, **k: _ok())

        monkeypatch.setenv("REMOTE_TEST_HOST", "box-one")
        sync_mod.push_box_copy()
        monkeypatch.setenv("REMOTE_TEST_HOST", "box-two")
        sync_mod.push_box_copy()

        targets = [a[-1] for a in calls]
        assert any("box-one" in t for t in targets), targets
        assert any("box-two" in t for t in targets), targets
