"""The harness can build a world under EITHER mirror root, over a real daemon.

This is a PRECONDITION for cassini-fudf.3's proof, not a nicety. Before it:

  - `/srv/sa-tests` appeared nowhere in tests/capture.py or tests/worlds.py
    except a single comment. A `Spec` is a module-level constant and cannot
    interpolate the runtime wid, so no world could express `{SLICE_ROOT}/{wid}`
    at ALL, and `capture.py`'s `project=wid` was not overridable, so no world
    could express two different compose projects either.
  - `A_SLICE_BESIDE_A_FULL_RUN` said "different root on the box" in PROSE while
    both of its supervisors landed under `/srv/sa-runs` with the same project.
  - `_run_ours` never passed `workdir=` to `labels.build`, so no captured
    supervisor carried a `cassini.workdir` label at all -- even though every
    real one does (lifecycle.start_run stamps it). The LABEL half of the
    ownership chain was unexercised too.

So a proof that "kill / reap / is_live all agree" would have passed with the
single-root bug fully intact: the slice half of the population it exists to
cover was not in any world. These tests fail if that regresses.
"""

from __future__ import annotations

import json

import pytest

from cassini import labels as lbl
from cassini import model
from tests import capture

pytestmark = pytest.mark.capture

requires_daemon = pytest.mark.skipif(not capture.daemon_name(), reason="no local Docker daemon")


def _labels_of(host: str, cid: str) -> dict[str, str]:
    """Read labels as JSON, the way production does -- never the comma-joined
    `{{.Labels}}` form, which cannot be split unambiguously."""
    out = capture._docker("inspect", "--format", "{{json .Config.Labels}}", cid, host=host)
    return dict(json.loads(out.strip()))


@requires_daemon
def test_the_slice_supervisor_really_lives_under_the_slice_root(scenario_daemon, built_worlds) -> None:
    """The claim A_SLICE_BESIDE_A_FULL_RUN made in prose is now true in Docker."""
    w = built_worlds["slice-beside-a-full-run"]
    slice_wd = _labels_of(scenario_daemon.host, w.ids["supervisor-slice"]).get(lbl.WORKDIR, "")
    run_wd = _labels_of(scenario_daemon.host, w.ids["supervisor-run"]).get(lbl.WORKDIR, "")

    assert slice_wd.startswith(model.SLICE_ROOT + "/"), f"slice supervisor workdir was {slice_wd!r}"
    assert run_wd.startswith(model.RUN_ROOT + "/"), f"run supervisor workdir was {run_wd!r}"
    assert slice_wd != run_wd, "the two roots must not collapse to one path"


@requires_daemon
def test_a_captured_supervisor_carries_the_workdir_label_production_stamps(scenario_daemon, built_worlds) -> None:
    """Without this, the supervisor-label -> workdir hop of the ownership chain
    is never exercised by any world, however many worlds exist."""
    w = built_worlds["slice-beside-a-full-run"]
    for key in ("supervisor-run", "supervisor-slice"):
        labels = _labels_of(scenario_daemon.host, w.ids[key])
        assert lbl.WORKDIR in labels, f"{key} carries no {lbl.WORKDIR}; real supervisors always do"
        assert labels[lbl.WORKDIR], f"{key}'s {lbl.WORKDIR} is empty"


@requires_daemon
def test_both_roots_resolve_to_the_same_wid_through_the_one_rule(scenario_daemon, built_worlds) -> None:
    """Two roots, one identity -- which is exactly why a single-root reader was
    blind to half the population rather than merely incomplete."""
    w = built_worlds["slice-beside-a-full-run"]
    host = scenario_daemon.host
    slice_wd = _labels_of(host, w.ids["supervisor-slice"])[lbl.WORKDIR]
    run_wd = _labels_of(host, w.ids["supervisor-run"])[lbl.WORKDIR]

    assert model.wid_from_workdir(slice_wd) == w.wid
    assert model.wid_from_workdir(run_wd) == w.wid


@requires_daemon
def test_the_root_tells_the_two_runs_apart_when_the_wid_cannot(scenario_daemon, built_worlds) -> None:
    """The kind is derivable from the root, which is what makes a `kind=` scope
    answerable for a container attributed by workdir (it carries no
    cassini.kind label of its own)."""
    w = built_worlds["slice-beside-a-full-run"]
    host = scenario_daemon.host
    slice_wd = _labels_of(host, w.ids["supervisor-slice"])[lbl.WORKDIR]
    run_wd = _labels_of(host, w.ids["supervisor-run"])[lbl.WORKDIR]

    assert model.kind_from_workdir(slice_wd) is lbl.Kind.TEST
    assert model.kind_from_workdir(run_wd) is lbl.Kind.RUN


def test_the_harness_can_express_a_second_compose_project() -> None:
    """Pure check on the declaration surface: `project` was hardcoded to the
    wid, so the two-projects-one-worktree collision (cassini-b90) could not be
    built at all. No daemon needed -- this is about what a Spec can SAY."""
    r = capture.Res("work", "work", "w-1", project="adcp-test-30")
    assert r.project == "adcp-test-30"
    assert capture.Res("other", "work", "w-2").project is None, "default must still mean 'the wid'"


def test_the_harness_defaults_have_not_silently_moved() -> None:
    """A world that says nothing must still mean what every existing world meant."""
    r = capture.Res("work", "work", "w-1")
    assert r.root == model.RUN_ROOT
    assert r.workdir is None
