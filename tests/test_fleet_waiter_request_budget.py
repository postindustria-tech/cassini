"""Count every actual HTTP read/write made by twelve ordinary full-fleet looks."""

from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from cassini.fleet import context, reconcile, service
from cassini.fleet.domain import Observation, ObservedRun
from tests import test_fleet_hetzner as hetzner_http
from tests.fleet_world import pool, stamp

api = hetzner_http.api


def test_twelve_waiters_do_not_rewrite_every_workers_heartbeat(tmp_path, monkeypatch, api):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    path = tmp_path / "fleet.toml"
    path.write_text(pool(max_servers=3))
    now = datetime.now(timezone.utc)
    for number in (1, 2, 3):
        api.add_server(
            f"burst-{number}",
            {
                **hetzner_http.FLEET_LABELS,
                "cassini.seen-at": stamp(now - timedelta(hours=1)),
            },
        )

    class Occupied:
        def observe(self, machine):
            return Observation(
                complete=True,
                runs=(
                    ObservedRun("one", "run", "testing", run_id="one"),
                    ObservedRun("two", "run", "testing", run_id="two"),
                ),
            )

    ctx = replace(context.build(path), probe=Occupied())
    clock = [now.timestamp()]
    cached = getattr(ctx, "inventory_cache", None)
    if cached is not None:
        cached.store.clock = lambda: clock[0]
    for index in range(12):
        clock[0] = (now + timedelta(seconds=index)).timestamp()
        look = service.place(context=ctx, now=now + timedelta(seconds=index))
        assert look.chosen is None and look.status.full_runs == 6
        assert reconcile.stamp_placement(look) == ()
        growth = reconcile.grow_for_run(look)
        assert growth.full and not growth.created
    actual = Counter(request["method"] for request in api.requests)
    assert actual == {"GET": 15, "PUT": 3}, actual
    assert len(api.requests) == 18


def test_twelve_simultaneous_old_looks_share_one_heartbeat_write_per_worker(tmp_path, monkeypatch, api):
    import os
    import subprocess
    import sys
    import time

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    path = tmp_path / "fleet.toml"
    path.write_text(pool(max_servers=3))
    now = datetime.now(timezone.utc)
    for number in (1, 2, 3):
        api.add_server(
            f"burst-{number}",
            {
                **hetzner_http.FLEET_LABELS,
                "cassini.seen-at": stamp(now - timedelta(hours=1)),
            },
        )
    ready = tmp_path / "ready"
    ready.mkdir()
    go = tmp_path / "go"
    script = """
import sys,time
from pathlib import Path
from dataclasses import replace
from datetime import datetime,timedelta
from cassini.fleet import context,reconcile,service
from cassini.fleet.domain import Observation,ObservedRun
class Occupied:
 def observe(self,machine):
  runs=(ObservedRun("one","run","testing",run_id="one"),ObservedRun("two","run","testing",run_id="two"))
  return Observation(complete=True,runs=runs)
ctx=replace(context.build(Path(sys.argv[1])),probe=Occupied())
base=datetime.fromisoformat(sys.argv[5]);index=int(sys.argv[4])
ctx.inventory_cache.store.clock=lambda:base.timestamp()
look=service.place(context=ctx,now=base+timedelta(seconds=index))
assert look.chosen is None
(Path(sys.argv[2])/str(index)).touch()
while not Path(sys.argv[3]).exists(): time.sleep(.01)
assert reconcile.stamp_placement(look)==()
growth=reconcile.grow_for_run(look)
assert growth.full and not growth.created
"""
    children = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(path), str(ready), str(go), str(index), now.isoformat()],
            env=dict(os.environ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for index in range(12)
    ]
    try:
        until = time.monotonic() + 60
        while len(list(ready.iterdir())) != 12 and time.monotonic() < until:
            if any(child.poll() not in (None, 0) for child in children):
                break
            time.sleep(0.01)
        assert len(list(ready.iterdir())) == 12
        assert len(api.requests) == 1
        go.touch()
        for child in children:
            out, err = child.communicate(timeout=45)
            assert child.returncode == 0, (out, err)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()
    actual = Counter(request["method"] for request in api.requests)
    assert actual == {"GET": 25, "PUT": 3}, actual
    assert len(api.requests) == 28
