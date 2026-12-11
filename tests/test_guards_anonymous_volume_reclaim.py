"""A container the harness removes takes its anonymous volumes with it.

`docker rm -f` deletes a container and leaves behind every anonymous volume it
declared. The dind image this harness runs isolated daemons from declares one
for the inner docker data root:

    docker image inspect docker:29-dind --format '{{json .Config.Volumes}}'
    -> {"/var/lib/docker":{}}

That volume holds every image and layer pulled inside that dind, so each
isolated daemon leaves several gigabytes behind. Measured on the development
machine before this fix: 767 volumes, 765 of them anonymous, about 355 GB
reclaimable, and the count rose across a single day's work. The workload box,
which runs cassini but never the recorder, held 12 volumes with 6 anonymous --
so the leak belongs to the harness, not to cassini's own reaper, and this guard
covers `tests/` for that reason (cassini-28zz).

Two things are checked, because either alone is weak. The structural scan proves
every removal site asks for the volumes. The behavioral test proves asking works
and that the flag is what does it -- a scan alone would pass just as happily if
`-v` stopped reclaiming anything.
"""

from __future__ import annotations

import ast
import os
import pathlib
import uuid

import pytest

from tests import capture

TESTS = pathlib.Path(__file__).parent
REMOVERS = {"_docker", "_cli"}


def _callee(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _args(node: ast.Call) -> list[str]:
    out = []
    for a in node.args:
        if isinstance(a, ast.Constant) and isinstance(a.value, str):
            out.append(a.value)
        elif isinstance(a, ast.List):
            out += [e.value for e in a.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return out


def removals_without_v(source: str) -> list[int]:
    """Lines removing a CONTAINER without asking for its anonymous volumes.

    Container removals only. `docker network rm` and `docker volume rm` reject
    `-v`, and a guard that demanded it there would be wrong in a way somebody
    fixes by adding an exemption.
    """
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or _callee(node) not in REMOVERS:
            continue
        args = _args(node)
        if args[:2] == ["rm", "-f"] and "-v" not in args:
            found.append(node.lineno)
    return found


class TestEveryHarnessRemovalReclaimsItsVolumes:
    def test_the_harness_is_clean(self):
        offenders = {}
        this_file = pathlib.Path(__file__).name
        for path in sorted(TESTS.rglob("*.py")):
            if path.name == this_file:
                # This file removes a container without -v ON PURPOSE, once, to
                # reproduce the leak and prove the flag is what prevents it. The
                # guard caught it, which is the guard working; skipping exactly
                # this file is narrower than weakening the rule, and the meta
                # tests below still prove the scan fires on the real pattern.
                continue
            lines = removals_without_v(path.read_text())
            if lines:
                offenders[path.name] = lines
        assert not offenders, (
            "a container is removed without -v, so its anonymous volumes outlive it forever. "
            f"On this machine that reached 765 orphaned volumes and ~355GB: {offenders}"
        )


class TestTheGuardCatchesThings:
    """Negative meta-tests. A guard that cannot fail is decoration."""

    def test_it_catches_a_bare_removal(self):
        assert removals_without_v('_docker("rm", "-f", cid, check=False)\n') == [1]

    def test_it_catches_a_list_form_removal(self):
        assert removals_without_v('daemon._cli(["rm", "-f", cid], check=False)\n') == [1]

    def test_it_accepts_a_removal_that_asks_for_the_volumes(self):
        assert removals_without_v('_docker("rm", "-f", "-v", cid, check=False)\n') == []

    @pytest.mark.parametrize(
        "src",
        [
            '_docker("network", "rm", net, check=False)\n',
            '_docker("volume", "rm", vol, check=False)\n',
            '_docker("image", "rm", img, check=False)\n',
        ],
    )
    def test_it_leaves_non_container_removals_alone(self, src):
        """docker rejects -v on these. A guard that demanded it here would be
        wrong in a way somebody fixes by adding an exemption, and an exemption
        is how a guard stops meaning anything."""
        assert removals_without_v(src) == []

    def test_it_does_not_fire_on_an_assertion_about_argv(self):
        """Would-be-missed in the other direction. Several tests assert
        `argv[:2] == ["rm", "-f"]` about what cassini issues. Those are claims,
        not removals, and flagging them would make the guard unfixable."""
        assert removals_without_v('assert argv[:2] == ["rm", "-f"]\n') == []


@pytest.mark.capture
class TestAskingForTheVolumesActuallyReclaimsThem:
    """The behavioral half, against this machine's own daemon.

    The structural scan proves the flag is present. Only this proves the flag
    does anything -- and the pair of cases proves it is the flag doing it, not
    docker reclaiming anonymous volumes on its own.
    """

    @staticmethod
    def _volumes() -> set[str]:
        return {v for v in capture._docker("volume", "ls", "--format", "{{.Name}}").splitlines() if v.strip()}

    def _make_container_with_an_anonymous_volume(self) -> tuple[str, set[str]]:
        capture.require_local_daemon()
        before = self._volumes()
        cid = capture._docker(
            "run",
            "-d",
            "--label",
            f"{capture.CAPTURE_LABEL}=vol-{uuid.uuid4().hex[:8]}",
            # The PID label is what sweep_abandoned_capture_containers() needs to
            # prove the creator is gone. Without it, a container killed mid-test is
            # unreachable by any cleanup and leaks permanently (cassini-0sy) -- so a
            # test about leaking would itself leak.
            # tests/test_guards_capture_daemon_ownership.py caught that on the first
            # run, which is the guard earning its place.
            "--label",
            f"{capture.CAPTURE_PID_LABEL}={os.getpid()}",
            "-v",
            "/data",
            "busybox:latest",
            "sleep",
            "30",
        ).strip()
        made = self._volumes() - before
        assert made, "docker created no anonymous volume, so this test proves nothing"
        return cid, made

    def test_removing_with_v_reclaims_the_volume(self):
        cid, made = self._make_container_with_an_anonymous_volume()
        capture._docker("rm", "-f", "-v", cid, check=False)
        assert not (made & self._volumes()), f"the anonymous volume {made} outlived its container"

    def test_removing_without_v_leaves_it_behind(self):
        """The mutation, run for real: this is the leak, reproduced. It also
        stops the test above passing for some reason other than the flag."""
        cid, made = self._make_container_with_an_anonymous_volume()
        try:
            capture._docker("rm", "-f", cid, check=False)
            assert made & self._volumes(), (
                "docker reclaimed an anonymous volume without -v, so the premise of this guard is "
                "wrong and cassini-28zz should be re-examined"
            )
        finally:
            for vol in made:
                capture._docker("volume", "rm", vol, check=False)
