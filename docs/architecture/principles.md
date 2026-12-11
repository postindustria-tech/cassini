# Principles

These principles hold across every part of cassini. Each one comes from a
defect the project paid for, and each page in this directory applies them.
When a design choice is unclear, choose the option that keeps these true.

## Facts and state

**Ask the daemon; do not remember.** A fact written down at creation, such as a
label, a file, or a stamp, is a second source of truth that reality can outrun.
Derive it when someone asks, from what Docker already keeps (`State.StartedAt`,
`State.FinishedAt`, the container list). Source: cassini-5kal.

**Labels record identity, not policy.** What a resource is (its owner, role,
worktree, and run) stays true for its lifetime, so a label can hold it. How long
the resource may live is policy, and policy belongs in code evaluated at read
time. Sources: cassini-rmo4.3, cassini-7d5r.

**One owner per fact, and no second inventory.** When two places record the same
fact, they drift. Keep one record and derive the rest. Sources: cassini-txgi
(one owner for the Postgres facts), `fleet.md` (the provider's labels are
the inventory, not an infrastructure-as-code state file).

**A mutable stamp must fail safe.** When a stamp is unavoidable, a missed update
may only make it older, and the stamp alone never justifies a destructive
action. Source: `fleet.md`, sources of truth.

**A single source of truth is not a single query.** One definition can still
cost many round trips. Verify a change's latency, round trips, and file
descriptors, not only its answers. Source: bd memory
`cassini-single-source-of-truth-is-not-single`.

## Identity and evidence

**Identity, not proxy.** Answer "does this belong to this run" by reading a
recorded identity, such as a run id that `manifest.read_verified()` checks.
Never answer it from timing, existence, a boolean, or a stamp; that family of
proxies failed four times in one day. Source: bd memory
`cassini-shared-directory-no-ownership-marker`.

**Read ownership; never guess it.** When reading cannot resolve an owner, the
answer is "unattributed", never the most likely candidate. Source:
cassini-rmo4.4.

**Absence, error, and zero are three different values.** A failed read is a
different type from an empty one, and `None` must be unable to satisfy a
comparison. A literal default on a value derived from a probe is a defect.
Source: cassini-18ht.

**A non-observation is not a determination.** A caught exception yields
`UNKNOWN` with an error that separates "cassini failed" from "the box failed",
never a confident `NO`. Sources: cassini-lzgr, cassini-n1g1.

**Refuse to act, but keep answering honestly.** A write path refuses when the
target is ambiguous. A read path reports `UNKNOWN`. Sources: cassini-ockg, cassini-lzgr.

**No verdict without a witness.** Only a code path that observed the thing may
issue a verdict about it: a report needs tests that ran and a run id that
matches. Sources: cassini-s9p9, cassini-fiut.

**Completeness cannot be judged from the rows received.** Get the count from the
source, because a partial answer looks correct row by row. Source: bd memory
`cassini-a-docker-format-field-that-errors-on`.

## Structure

**Remove the capability, not the call sites.** A convention decays: seven closed
tickets each moved Docker calls into one place, and each decayed. Make the
illegal state unrepresentable, and enforce it mechanically, with a type or a
linter. A guard test that counts violations measures the debt instead of
repaying it. Source: cassini-ry7g.

**Hand out a capability; do not publish it.** Code that needs the daemon, or a
particular host, receives it as a parameter. It does not import a global or
mutate a process-wide setting. Sources: cassini-ry7g, `fleet/probe.py` on
`feature/fleet`.

**A module that nothing may import must not hold decisions.** A decision placed
there forces every other consumer to re-implement it. Decisions are records, and
a renderer only chooses how to show them. Source: cassini-zz1l.

**A comment that says "mirrors X" reports a bug.** Import the twin, or
interpolate the fact, or register the copy in a list that can only shrink.
Source: cassini-0j54.

**Fix the defect in the layer that owns the artifact.** A runner owns the
reports it writes, and a target repository owns its compose project name. Prefer
a two-character fix in the owning repository to a 600-line workaround in
cassini. Source: cassini-aixo.

**Whoever starts a process owns its death.** A daemon's processes belong to the
daemon's service manager, not to a downstream sweep that guesses ownership.
Source: cassini-tjzo.

**A documented "no" is a decision.** Record a rejected option and its reason
where the next reader looks, such as in the module docstring, so a later audit
does not reopen it. Source: `slots.py`'s docstring.

## Operation

**Design for the crash path.** Clean-up runs unconditionally (clean at start, a
TTL sweep) and acts on facts that survive a reboot. An exit trap does not run
after `SIGKILL`. Source: cassini-cuhw.

**On an unstable box, a long-lived process is a cache.** It resyncs from the
daemon after its own death and is never the only record. Source: cassini-7d5r.3.

**Never oversubscribe a machine.** Two full runs on one box took twice as long
and hit the OOM killer, while a second machine cost 7% more. Admission measures
the resource that runs out, not the number of runs. Sources: bd memory
`cassini-fleet-optimizes-for-fastest-execution`, cassini-78ep, cassini-tjzo.

## Evidence and tests

**Test Docker behaviour against a real daemon.** A fake docker turns the test
into fiction. Replay a recording of a real daemon, or run against one.

**Fix contamination by test design, not by serial execution.** Each test or
worker owns its world, an isolated daemon or resources it alone labels, and
asserts only on what it owns. Serial execution hides shared-state contamination
and does not remove it. Source: cassini-i3lx.

**Prove behaviour where the acceptance lives.** A green test at the wrong
boundary is not proof: an environment variable present in one process's
dictionary did not reach the container two hops away. Source: bd memory
`cassini-v1l-a-unit-test-asserting-an-env`.

**A flaky test is a defect.** Never raise a threshold or add a retry. Find the
shared dependency and remove it. Source: bd memory
`cassini-a-flaky-test-is-a-defect-we-introduced`.

**A golden file captured from regressed code specifies the regression.** Derive
expected values, and record real output only from a known-good daemon.

**Measure before you build, and record both sides of the comparison.** A spike
that recorded only one side cannot be scored. Sources: cassini-7d5r.1, bd memory
`cassini-measure-the-case-that-hurts-not-the`.

**Do not close a bead on a green suite or on one passing run.** Acceptance is a
live experiment with a control. Source: cassini-atty.

**Re-verify an audit against the code before acting on it, and audit an old
branch by reading `main`'s code, not by commit hash.** Cherry-picks and history
rewrites change hashes. Source: bd memory
`cassini-branch-salvage-sha-comparison-blind-to-cherry-picks`.
