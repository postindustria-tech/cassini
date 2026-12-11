"""A run's wait probes the servers it created every few seconds, and says why each is not ready (cassini-2i57.58, .67).

Live burst, 2026-11-25 (spot-1795602528): EC2 accepted the create at
10:28:52, Docker was ready at 10:29:41 and cloud-init done at 10:30:16 —
yet the run's next look, at 10:31:13, still read the server provisioning,
and the run was placed only at 10:32:22: a 60-second look cadence over a
90-second boot, with the last minute unexplained because the waiting lines
said neither when they were printed nor why the server was not ready. Now,
while the run waits on a server its wait created, that server is probed
every few seconds through the pause (the same MachineProbe every look
reads it through, never a second one), each waiting line is stamped with
the wall clock and says why the server is not ready, and the probe's
first complete reading ends the pause, so the look that places the run
comes at once (cassini-2i57.58).

cassini-2i57.67: a server whose answer the look after it could not place
(a reading that did not come back, a provider phase still booting) is
probed again, not abandoned to the looks' own cadence — but only once its
pause has passed since its last probe, never at once, so no cycle of look
and probe runs without a sleep between, and its later answers leave the
next look on the look's own cadence. The watched servers are probed side
by side, as a look reads the whole fleet; the interval backs off through
the wait's minutes; and no probe runs past the time the waiting line
promises the next look by.

Every test drives the real `cassini run` through tests/test_fleet_burst.py's
`burst` fixture: a fake world behind CASSINI_FLEET_FAKE, a fake clock
standing in for the wait (tests/test_fleet_placement.py's `_FakeTime`,
which moves instead of sleeping), and the probe reaching a server by its
`fleet-<name>` alias the way ssh does.

    which machines does the wait probe between the looks?  only the servers it created, together
    how fast does a probe's answer place the run?         within seconds of its first answer, not a look's cadence
    and a server whose answer the look could not place?   probed again after its pause, on the look's own cadence
    what does a waiting line say?                          the time, and why the server is not ready
    a line per probe?                                      one per reason, not one per probe
    and a probe that errors, or never answers?             the reason on the line, and the wait goes on
    a probe that would outlast the wait?                   bounded by the time its own line promises
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import replace
from types import SimpleNamespace

from cassini import main
from cassini.fleet import context, placement
from cassini.fleet.domain import FailedAt, Machine, Observation
from tests import test_fleet_burst
from tests.fleet_world import IDLE, top_once
from tests.test_fleet_burst import EXAMPLE, _plain, _pool_of, _spot_pool, busy
from tests.test_fleet_placement import _FakeTime

# test_fleet_burst's fixture: a fleet, a fake world, and `cassini run`.
burst = test_fleet_burst.burst

FULL = {"worker-a-vm": busy(2)}


def _recording(burst, seen: list[tuple[str, float, bool]]):
    """Every fleet context a command builds reads its machines through a
    probe that records (alias, the wait clock's now, whether the reading is
    complete), on top of the alias check the `burst` fixture already wraps
    the probe in."""
    built = context.build

    def build(*args, **kwargs):
        ctx = built(*args, **kwargs)
        inner = ctx.probe

        def observe(machine):
            reading = inner.observe(machine)
            seen.append((machine.ssh_alias, placement.time.now, reading.complete))
            return reading

        return replace(ctx, probe=SimpleNamespace(observe=observe))

    burst.monkeypatch.setattr(context, "build", build)


def _probing_alongside(burst, seen: list[tuple[str, float, bool]], met: list[tuple[str, str]]):
    """As `_recording`, and while the wait has two created servers to watch,
    a reading of the one it created first waits up to a real second for a
    reading of the second begun in the same round — the wait's clock stands
    still through a round, so the clock's now names the round — recording
    that it did: the wait probes the servers it watches side by side, as a
    look reads the whole fleet, never one after another (cassini-2i57.67).
    The other's reading may have begun before or after this one's — the
    wait is on it having begun at all, so a partner that finishes first
    under load still counts and the pin cannot flake on their order."""
    built = context.build
    beside = threading.Condition()
    begun: dict[str, list[float]] = {}

    def build(*args, **kwargs):
        ctx = built(*args, **kwargs)
        inner = ctx.probe

        def observe(machine):
            alias = machine.ssh_alias
            mine = [c["name"] for c in json.loads(burst.world_file.read_text()).get("created", [])]
            other = f"fleet-{mine[1]}" if len(mine) >= 2 and alias == f"fleet-{mine[0]}" else None
            with beside:
                at = placement.time.now
                begun.setdefault(alias, []).append(at)
            reading = inner.observe(machine)
            seen.append((alias, placement.time.now, reading.complete))
            if other is not None:
                with beside:
                    if beside.wait_for(lambda: at in begun.get(other, []), timeout=1.0):
                        met.append((alias, other))
            return reading

        return replace(ctx, probe=SimpleNamespace(observe=observe))

    burst.monkeypatch.setattr(context, "build", build)


class TestTheWaitProbesTheServerItCreated:
    def test_between_the_looks_only_the_servers_this_wait_created_are_probed(self, burst):
        """The fast probe never reads the whole fleet: worker-a-vm is read
        once per look and nothing else, and the server the wait created is
        read every few seconds between them."""
        burst.write(EXAMPLE + _spot_pool(), FULL)
        seen: list[tuple[str, float, bool]] = []
        _recording(burst, seen)
        burst.boots(after=4)
        result = burst.run()
        made = burst.only_created()
        assert result.exit_code == 0, result.output
        probes = {}
        for alias, at, _complete in seen:
            probes.setdefault(alias, []).append(at)
        # Two looks: the one that created the server, and the one that
        # placed the run on it. Every other reading of worker-a-vm would be
        # a fast probe of the whole fleet.
        assert sorted(probes["worker-a-vm"]) == [1000.0, 1020.0], probes
        assert set(probes) == {"worker-a-vm", f"fleet-{made}"}, probes
        assert len(probes[f"fleet-{made}"]) >= 5, probes

    def test_the_probes_first_answer_places_the_run_within_ten_seconds(self, burst):
        """The criterion of the bead: from the probe's first complete
        reading of the created server to the run's launch, seconds, not a
        look's cadence — the pause ends at the answer, not at its tick."""
        burst.write(EXAMPLE + _spot_pool(), FULL)
        first_answer: dict[str, float] = {}
        built = context.build

        def build(*args, **kwargs):
            ctx = built(*args, **kwargs)
            inner = ctx.probe

            def observe(machine):
                reading = inner.observe(machine)
                if reading.complete and machine.ssh_alias not in first_answer:
                    first_answer[machine.ssh_alias] = placement.time.now
                return reading

            return replace(ctx, probe=SimpleNamespace(observe=observe))

        burst.monkeypatch.setattr(context, "build", build)
        placed: dict[str, float] = {}
        launch = main.launch_mod.launch

        def at_launch(*a, **k):
            placed["at"] = placement.time.now
            return launch(*a, **k)

        burst.monkeypatch.setattr(main.launch_mod, "launch", at_launch)
        clock = burst.boots()
        result = burst.run()
        made = burst.only_created()
        assert result.exit_code == 0, result.output
        assert burst.seen["launch"] == f"fleet-{made}"
        # One probe pause of a few seconds, never the whole look cadence.
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S], clock.sleeps
        assert placed["at"] - first_answer[f"fleet-{made}"] <= 10.0, (first_answer, placed)

    def test_each_waiting_line_names_the_time_and_why_the_created_server_is_not_ready(self, burst):
        burst.write(EXAMPLE + _spot_pool(), FULL)
        clock = burst.boots(after=3)
        result = burst.run()
        made = burst.only_created()
        assert result.exit_code == 0, result.output
        out = _plain(result.output)
        # The look's waiting line: stamped with the clock, and why the
        # server it created is not ready.
        assert re.search(r"\d\d:\d\d:\d\d no machine has room for a full run", out), out
        assert re.search(rf"\d\d:\d\d:\d\d {made} not ready: not read by this look yet", out), out
        # The probes between the looks: each line stamped, the reason said
        # once while it holds (cassini-2i57.67) — the reading that did not
        # come back, then the answer.
        assert out.count(f"{made} not ready: not in the fake world") == 1, out
        assert re.search(r"\d\d:\d\d:\d\d not ready", out) is None, out
        assert re.search(rf"\d\d:\d\d:\d\d {made} not ready: answered; the next look comes at once", out), out
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S] * 3, clock.sleeps


class TestAProbeThatCannotAnswer:
    def test_a_probe_that_errors_is_the_reason_on_the_line_and_the_wait_goes_on(self, burst):
        """The probe's contract is never to raise; the fake world breaks it
        anyway, and the wait reports the error as the reason and keeps its
        cadence rather than hanging on it."""
        burst.write(EXAMPLE + _spot_pool(), FULL)

        def raises_then_boots(polls: int) -> None:
            reading = IDLE if polls >= 3 else {"raises": "ssh: connect timed out"}
            burst.update(lambda w: w["machines"].update({f"fleet-{n}": reading for n in burst.created()}))

        clock = _FakeTime(on_sleep=raises_then_boots)
        burst.monkeypatch.setattr(placement, "time", clock)
        result = burst.run()
        made = burst.only_created()
        assert result.exit_code == 0, result.output
        assert burst.seen["launch"] == f"fleet-{made}"
        out = _plain(result.output)
        # The reason changes once — from no machine at all to the error —
        # and is said once for it (cassini-2i57.67).
        assert out.count(f"{made} not ready: the probe raised OSError: ssh: connect timed out") == 1, out
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S] * 3, clock.sleeps

    def test_a_probe_that_never_answers_keeps_the_looks_on_their_own_cadence(self, burst):
        """A server that never answers is probed through the pause and the
        reason is said on the line, once while it holds; the look cadence is
        kept (one full pause, then what the wait had left), and the wait
        ends at its deadline rather than hanging on the probe."""
        burst.write(EXAMPLE + _spot_pool(), FULL)

        def unreachable(polls: int) -> None:
            burst.update(
                lambda w: w["machines"].update(
                    {f"fleet-{n}": {"unreachable": "ssh: connect timed out"} for n in burst.created()}
                )
            )

        clock = _FakeTime(on_sleep=unreachable)
        burst.monkeypatch.setattr(placement, "time", clock)
        result = burst.run("--fleet-wait", "70")
        made = burst.only_created()
        assert result.exit_code == 2, result.output
        per_look = int(placement.POLL_INTERVAL_S // placement.CREATED_PROBE_PAUSE_S)
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S] * 14, clock.sleeps
        assert sum(clock.sleeps[:per_look]) == placement.POLL_INTERVAL_S, clock.sleeps
        assert sum(clock.sleeps) == 70.0, clock.sleeps
        out = _plain(result.output)
        # Thirteen probes, one line for the one reason they all share, and
        # the second look's waiting line saying it for its own reading of
        # the machine.
        assert out.count(f"{made} not ready: ssh: connect timed out") == 2, out
        assert out.count(f"{made} not ready: not in the fake world") == 1, out


class TestAProbeThatWouldOutlastTheWait:
    def test_a_probe_started_just_before_the_deadline_is_bound_by_the_time_left(self, burst):
        """The waiting line promises the next look 'in Ns at the latest',
        and no probe may run past that promise (cassini-2i57.67): a probe
        that would run to its own 120 s just before --fleet-wait's deadline
        is given the seconds left to the pause's end instead, says so, and
        the wait still ends at its deadline."""
        burst.write(EXAMPLE + _spot_pool(), FULL)
        saw: list[float] = []
        built = context.build

        def build(*args, **kwargs):
            ctx = built(*args, **kwargs)
            return replace(ctx, probe=_WouldOutlast(saw))

        burst.monkeypatch.setattr(context, "build", build)
        clock = burst.boots()
        result = burst.run("--fleet-wait", "70")
        made = burst.only_created()
        assert result.exit_code == 2, result.output
        assert "launch" not in burst.seen
        # The bound each round's probe ran under: the pause's own end, not
        # the probe's own 120 s — shrinking with the time left.
        assert saw == [60.0, 55.0, 50.0, 45.0, 40.0, 35.0, 30.0, 25.0, 20.0, 15.0, 10.0, 5.0, 5.0], saw
        assert sum(saw) <= _WouldOutlast.own_s * len(saw), saw
        # The wait ended at its deadline, never past it.
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S] * 14, clock.sleeps
        assert sum(clock.sleeps) == 70.0, clock.sleeps
        out = _plain(result.output)
        assert f"{made} not ready: no reading within 5s" in out, out


class _WouldOutlast:
    """A MachineProbe whose every reading takes its whole timeout, and can
    be bounded (cassini-2i57.67): the child `top --once` that never answers,
    standing in for the real probe's own 120 s, asked by the wait for less —
    the time to the pause's own end — and saying how much it was given."""

    own_s = 120.0

    def __init__(self, saw: list[float] | None = None, left_s: float | None = None) -> None:
        self._saw = saw if saw is not None else []
        self._left_s = _WouldOutlast.own_s if left_s is None else left_s

    def bounded(self, timeout_s: float) -> _WouldOutlast:
        left_s = min(_WouldOutlast.own_s, timeout_s)
        self._saw.append(left_s)
        return _WouldOutlast(saw=self._saw, left_s=left_s)

    def observe(self, machine: Machine) -> Observation:
        return Observation(complete=False, error=f"no reading within {self._left_s:.0f}s", failed_at=FailedAt.TRANSPORT)


class TestTheIntervalBacksOff:
    def test_the_pause_between_probes_doubles_and_triples_after_the_first_minute(self, burst):
        """The wait's first minute probes every CREATED_PROBE_PAUSE_S, its
        second every twice that, and the rest of the wait every three times
        it (cassini-2i57.67) — about 130 probes of a server in a
        thirty-minute wait, not about 360."""
        assert placement.CREATED_PROBE_INTERVALS_S == (
            placement.CREATED_PROBE_PAUSE_S,
            2 * placement.CREATED_PROBE_PAUSE_S,
            3 * placement.CREATED_PROBE_PAUSE_S,
        )

    def test_a_wait_past_its_first_minute_probes_at_the_backed_off_interval(self, burst):
        """Two minutes of waiting for a server that never answers: the
        first minute's twelve probe pauses of CREATED_PROBE_PAUSE_S, then
        the second minute's at twice that — and the wait still ends exactly
        at its deadline (cassini-2i57.67)."""
        burst.write(EXAMPLE + _spot_pool(), FULL)

        def unreachable(polls: int) -> None:
            burst.update(
                lambda w: w["machines"].update(
                    {f"fleet-{n}": {"unreachable": "ssh: connect timed out"} for n in burst.created()}
                )
            )

        clock = _FakeTime(on_sleep=unreachable)
        burst.monkeypatch.setattr(placement, "time", clock)
        result = burst.run("--fleet-wait", "130")
        assert result.exit_code == 2, result.output
        first, second = placement.CREATED_PROBE_PAUSE_S, 2 * placement.CREATED_PROBE_PAUSE_S
        assert clock.sleeps == [first] * 12 + [first, second, second, second, second, second, first, second], (
            clock.sleeps
        )
        assert sum(clock.sleeps) == 130.0, clock.sleeps


class TestAServerThatAnswersWhileItsProvidersListingLags:
    """cassini-2i57.58's own rule, held when the rule is hardest: a probe of
    the same server never runs more often than CREATED_PROBE_PAUSE_S,
    whatever it answers. A server whose probe answers while the provider's
    listing lags (EC2 is eventually consistent, or a pool listing fails
    while ssh works) was probed no more for the rest of the wait; now
    (cassini-2i57.67) it is probed again once its pause has passed since
    its answer, sleeping the remainder first — never at once, so no cycle
    of look and probe runs without a sleep between. The first answer still
    brings the next look at once; a later one only says so, the next look
    staying on the look's own cadence until the listing catches up."""

    def test_the_answered_server_is_probed_again_once_its_pause_has_passed(self, burst):
        burst.write(EXAMPLE + _spot_pool(), FULL)
        # The wait's clock: the pause after the answer's re-probe restores
        # the listing, so the look after it can finally see the server and
        # place the run.
        catches_up: list[dict] = []

        def restored(polls: int) -> None:
            if polls == 1 and catches_up:
                burst.update(lambda w: w["servers"].extend(catches_up))

        clock = _FakeTime(on_sleep=restored)
        burst.monkeypatch.setattr(placement, "time", clock)
        # The probe: the server answers as soon as it is asked, but the
        # provider's listing is made to lag — the machine is up and unlisted
        # until the wait's first real pause. Each unlisted probe costs the
        # clock a second, so a look-probe cycle with no sleep cannot spin.
        fast: list[str] = []
        probes: list[tuple[str, float]] = []
        built = context.build

        def build(*args, **kwargs):
            ctx = built(*args, **kwargs)
            inner = ctx.probe

            def observe(machine):
                world = json.loads(burst.world_file.read_text())
                mine = {c["name"] for c in world.get("created", [])}
                if machine.server is not None and machine.name in mine:
                    if machine.name not in {s["name"] for s in world["servers"]} or not catches_up:
                        world["machines"].setdefault(f"fleet-{machine.name}", IDLE)
                        for listed in world["servers"]:
                            if listed["name"] == machine.name:
                                world["servers"].remove(listed)
                                catches_up.append(listed)
                        burst.world_file.write_text(json.dumps(world))
                    if machine.name not in {s["name"] for s in world["servers"]}:
                        fast.append(machine.name)
                        clock.now += 1.0
                probes.append((machine.name, placement.time.now))
                return inner.observe(machine)

            return replace(ctx, probe=SimpleNamespace(observe=observe))

        burst.monkeypatch.setattr(context, "build", build)
        result = burst.run("--fleet-wait", "150")
        made = burst.only_created()
        assert result.exit_code == 0, result.output
        assert burst.seen["launch"] == f"fleet-{made}"
        # The probe read the server unlisted exactly once, at its answer;
        # every re-probe read it listed.
        assert fast == [made], fast
        # The re-probes: once the pause has passed since the answer (the
        # clock's second was the answer's own cost, so the remainder is
        # four of the five), then every interval through the pause — the
        # round the wait's second minute would have taken backed off past
        # the pause's end, so 1055 is the last — and the reading at 1061 is
        # the look that placed the run.
        assert [at for name, at in probes if name == made] == [1001.0] + [1005.0 + 5.0 * k for k in range(11)] + [
            1061.0
        ], probes
        # A real sleep before every re-probe, never a zero-sleep cycle of
        # look and probe; the phase fills the look's own pause.
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S - 1.0] + [placement.CREATED_PROBE_PAUSE_S] * 11 + [
            1.0
        ], clock.sleeps
        out = _plain(result.output)
        assert f"{made} not ready: answered; the next look comes at once" in out, out
        assert f"{made} not ready: answered; the next look comes on its own cadence" in out, out
        # The look that could not see it says so, and the wait probes it
        # between the looks rather than only looking again.
        assert f"{made} not ready: not read by this look yet" in out, out
        assert re.search(
            rf"probing {made} every {placement.CREATED_PROBE_PAUSE_S:.0f}s at first, then 10s and 15s", out
        ), out


class TestTwoCreatedServersAreProbedTogether:
    def test_the_servers_are_probed_in_parallel_and_the_one_that_answers_places_the_run(self, burst):
        """The wait watches two servers at once — the first judged full by
        the look that then creates the second, and a later look reading the
        first unlisted (its provider's listing lags) and the second unread —
        and probes them side by side, as a look reads the whole fleet
        (cassini-2i57.67). The first is probed again although it answered
        once, its pause having passed; the second's first answer brings the
        look that places the run on it."""
        burst.write(EXAMPLE + _spot_pool(max_servers=3, runs_per_server=2), FULL)
        taken = {"top_once": top_once(("run", "testing"), total=128.0, used=70.0)}

        # The listing lags for both servers from the wait's second phase:
        # unlisted, neither is read by a look, so only the wait's own rounds
        # read them and the rendezvous below can tell a round's reading of
        # the second from any look's.
        hidden: list[dict] = []

        def stepped(polls: int) -> None:
            names = burst.created()
            if polls == 1:
                burst.update(lambda w: w["machines"].update({f"fleet-{names[0]}": taken}))
            if polls == 2:

                def away(w: dict) -> None:
                    hidden.extend(s for s in w["servers"] if s["name"] in names[:2])
                    w.update(servers=[s for s in w["servers"] if s["name"] not in names[:2]])

                burst.update(away)
            if polls == 14:
                # The second boots, and its listing catches up: the look the
                # answer brings can see it and place the run on it.
                burst.update(lambda w: w["servers"].extend(s for s in hidden if s["name"] == names[1]))
                burst.update(lambda w: w["machines"].update({f"fleet-{names[1]}": IDLE}))

        clock = _FakeTime(on_sleep=stepped)
        burst.monkeypatch.setattr(placement, "time", clock)
        seen: list[tuple[str, float, bool]] = []
        met: list[tuple[str, str]] = []
        _probing_alongside(burst, seen, met)
        result = burst.run()
        first, second = burst.created()
        assert _pool_of(first) == _pool_of(second) == "spot"
        assert result.exit_code == 0, result.output
        assert burst.seen["launch"] == f"fleet-{second}"
        # The first server's probes: its two before the answer (the second
        # at 1005 is the look that judged it), then its re-probes in the
        # rounds it shares with the second (cassini-2i57.67) at 1065 and
        # 1075 — the wait's second minute, so the pause between them is the
        # backed-off one.
        assert [at for alias, at, _ in seen if alias == f"fleet-{first}"] == [
            1000.0,
            1005.0,
            1005.0,
            1065.0,
            1075.0,
        ], seen
        # Every round that probed the pair overlapped in real time: the
        # probes run side by side, never one after another.
        assert met == [(f"fleet-{first}", f"fleet-{second}")] * 2, met
        # No zero-sleep cycle: a pause before every round, the last at the
        # wait's backed-off interval, and the answer that ends the phase
        # comes two rounds in.
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S] * 13 + [2 * placement.CREATED_PROBE_PAUSE_S], (
            clock.sleeps
        )
        out = _plain(result.output)
        assert f"{first} not ready: answered; the next look comes on its own cadence" in out, out
        assert f"{second} not ready: answered; the next look comes at once" in out, out


class TestTheRoundAnAnswerEnds:
    def test_every_reading_of_that_round_is_counted(self, burst):
        """A round probes its machines together and, when one answers for
        the first time, ends the phase — but only after every reading of
        that round is counted (cassini-2i57.67): the machine ordered after
        the answerer was really probed, so its next probe keeps the floor
        (never at once after the look the answer brought) and its own
        answer is recorded (never mistaken for its first, which would
        bring a second look at once with no sleep between the two). The
        interval is pinned to CREATED_PROBE_PAUSE_S throughout the wait so
        the round's bookkeeping is what this measures, the backoff's
        cadence being TestTheIntervalBacksOff's own."""
        burst.write(EXAMPLE + _spot_pool(max_servers=3, runs_per_server=2), FULL)
        burst.monkeypatch.setattr(placement, "CREATED_PROBE_INTERVALS_S", (placement.CREATED_PROBE_PAUSE_S,) * 3)
        taken = {"top_once": top_once(("run", "testing"), total=128.0, used=70.0)}
        # The listing lags for both while the answer's round is undone.
        hidden: list[dict] = []

        def stepped(polls: int) -> None:
            names = burst.created()
            if polls == 12:
                # The first server becomes readable only after the round
                # that preceded the look that judges it: its answer waits
                # for a round it shares with the second.
                burst.update(lambda w: w["machines"].update({f"fleet-{names[0]}": taken}))
            if polls == 13:
                burst.update(
                    lambda w: w["machines"].update({f"fleet-{names[0]}": {"unreachable": "ssh: connect timed out"}})
                )
            if polls == 25:

                def away(w: dict) -> None:
                    hidden.extend(s for s in w["servers"] if s["name"] in names[:2])
                    w.update(servers=[s for s in w["servers"] if s["name"] not in names[:2]])
                    w["machines"].update({f"fleet-{names[0]}": taken, f"fleet-{names[1]}": IDLE})

                burst.update(away)
            if polls == 26:
                burst.update(lambda w: w["servers"].extend(hidden))

        clock = _FakeTime(on_sleep=stepped)
        burst.monkeypatch.setattr(placement, "time", clock)
        seen: list[tuple[str, float, bool]] = []
        _recording(burst, seen)
        result = burst.run()
        first, second = burst.created()
        assert result.exit_code == 0, result.output
        assert burst.seen["launch"] == f"fleet-{second}"
        # One look per phase, and never two at the same clock instant: the
        # second's answer after the round the first's ended brings no look
        # at once — a machine the round really probed is not unanswered.
        assert [at for alias, at, _ in seen if alias == "worker-a-vm"] == [
            1000.0,
            1060.0,
            1120.0,
            1125.0,
            1185.0,
        ], seen
        # The second's probe in the round the first's answer ended is its
        # last for that clock instant — the next is a full interval later,
        # never at once after the look the answer brought.
        assert [at for alias, at, complete in seen if alias == f"fleet-{second}" and at == 1125.0] == [1125.0], seen
        assert seen.count((f"fleet-{second}", 1125.0, True)) == 1, seen
        # A pause before every round, including the first of the phase the
        # answer's look began.
        assert clock.sleeps == [placement.CREATED_PROBE_PAUSE_S] * 37, clock.sleeps
        out = _plain(result.output)
        assert out.count(f"{first} not ready: answered; the next look comes at once") == 1, out
        assert out.count(f"{second} not ready: answered; the next look comes at once") == 1, out
        assert f"{second} not ready: answered; the next look comes on its own cadence" in out, out
