# Test strategy

How cassini proves its behaviour, and the rules its test harness follows.

## Design

### Three kinds of test

- **Logic tests** take data in and return decisions, with no daemon at all.
  `reaper.plan()`, the `model` readings, and `labels.derive_expiry()` are pure
  functions, and their tests pass values. A logic test never shells out to
  `docker`.
- **Replay tests** run cassini against traffic recorded from a real daemon. A
  recording stays valid until something it depends on changes; then it is
  re-recorded, never edited by hand.
- **Real-daemon tests** prove what cassini does to, or reads from, a daemon,
  against a real one. They cover what cannot be replayed: a hijacked call that
  carries input (`attach` or `exec` with `-i`), BuildKit's `/session` and gRPC
  traffic (`build`, and `builder prune` through buildx: a two-way `POST /grpc`
  that does not replay from recorded bytes), and the drift check that keeps
  recordings honest. A
  hijack that carries no input, such as the attach of a foreground `docker run`,
  is a one-way byte stream and replays (measured below).

No test invents Docker's replies. A scripted fake `docker`, or a stubbed
transport that returns made-up output, proves agreement with the author's belief
about Docker, not with Docker.

### Replay: recordings that stay realistic

- **Record at the Docker Engine API, with the real `docker` CLI in the loop.**
  Point `DOCKER_HOST=tcp://127.0.0.1:<port>` at a recording reverse proxy in
  front of a disposable dind daemon. `tests/engine_replay.py` is that proxy: it
  records in front of the daemon and replays from the recording, in-process, on
  an ephemeral port per test. Because the real CLI runs on every replay,
  cassini's `--format` templates and `--filter` arguments run for real. Not
  mitmproxy: its reverse mode cannot carry the CLI's hijacked attach (see
  Decisions below).
- **Key a recording by the request, never by its age.** The key is the method,
  the path with its API-version prefix (a CLI or API upgrade forces a
  re-record), the sorted query, the body hash, and a count for repeated
  identical requests. A request with no recording fails with "re-record
  scenario X".
- **Re-record one scenario at a time, whole.** `tests/capture.py --scenario X`
  rebuilds that scenario's world in a fresh dind daemon and rewrites its file,
  so the ids inside one recording stay consistent.
- **Commit raw bytes; normalise only when comparing.** Ids become `<id1>`,
  `<id2>` in order of first appearance, timestamps become a placeholder, and CPU
  and memory figures reduce to their type. A list whose order the CLI does not
  keep is sorted: `docker run` sends its `Env` in a different order on each
  invocation. The same comparison makes a re-record's diff readable.
- **Detect drift against real daemons.** On a schedule, and on any change to
  `lifecycle.py`, a job re-records every scenario against the pinned dind
  version, the latest `docker:dind`, and the box's daemon version (read-only
  scenarios only), normalises, and diffs. No diff means the recordings are
  fresh; a diff opens a bead with the new recordings attached.
  `python tests/capture.py --scenario X --check` is that comparison for one
  scenario against one daemon.
- **Record non-HTTP channels at the subprocess level:** the `_run_remote` shell
  scripts and the raw `/info` over `dial-stdio`, keyed by an argument hash, with
  the same diff job.

### Replay decisions, measured

Measured on 2026-11-23 on the development Mac: docker CLI 29.4.0 (API 1.54),
`docker:29-dind` resolving to 29.10.0 (API 1.57), worker-vm and worker-a-vm
on 29.7.2 (API 1.55). cassini-5zqh holds the raw numbers.

- **The recorder is our own proxy, not mitmproxy.** Through mitmproxy 12.3.1 in
  reverse mode, a foreground `docker run` never returned (killed after 565 s).
  The CLI upgrades `POST /containers/{id}/attach` with `Upgrade: tcp` and, with
  no stdin to send, half-closes its side; mitmproxy closed both connections
  3 ms after the `101`, so the output and the exit never arrived. A slice's
  `docker run` is that call. `tests/engine_replay.py` handles HTTP/1.1 framing
  (`Content-Length`, chunked, read-to-close, `101`) and passes the half-close
  on. Through it the same `docker run` records and replays, with exit code 3
  and its stdout and stderr intact. Hoverfly was not tried: it is a second
  binary to provision, and the requirement it would have to meet is the same
  half-close.
- **The fast gate depends on the `docker` CLI on `PATH`, not on a pinned
  binary.** It already does: 245 fast-batch tests run the poll's script locally
  (cassini-ja8l). A pin is unnecessary because the CLI negotiates its API
  version down to the one in the recorded `/_ping` reply, so every CLI at or
  above the recorded version asks for the same `/v1.54/...` paths. A CLI that
  asks anything else fails by name: with `DOCKER_API_VERSION=1.50`, a replayed
  `docker ps` failed with "no recording in scenario … for GET
  /v1.50/containers/json?all=1; re-record scenario …".
- **The fast gate runs no proxy process.** The replay server is a thread in the
  test process. Starting and stopping it costs a median of 0.7 ms (p90 1.0 ms).
  A replayed `docker ps` costs a median of 12.3 ms (p90 15.3 ms), against
  24.8 ms (p90 37.1 ms) straight to a dind daemon, over 20 runs each. The cost
  is the CLI process, not the replay.
- **The drift job tracks three daemon versions.** The pinned version is an exact
  tag, `docker:29.10.0-dind`, because `docker:29-dind` moves (today it is the
  same 29.10.0 as `docker:dind`). The latest is `docker:dind`. The box version is
  what `docker version` reports on worker-vm and worker-a-vm (29.7.2 on both
  today), as `docker:<version>-dind` for scenarios that write, and the box
  itself for read-only ones. All three answer the 1.54 CLI on the same paths, so
  a drift diff is about reply content, not about keys.
- **A request count is enough for loops the daemon's answers drive; a decision
  that compares a recorded timestamp with the wall clock needs the clock
  passed in.** Identical requests are answered in recorded order, so a loop
  that asks until the daemon says "ready" stops after the same number of
  questions. The sidecar's `pg_isready` wait runs inside a single `exec`, and a
  slice's read of its own start asks until the daemon reports one
  (cassini-rmo4.2). `reap_expired()` is different: it compares a recording's
  Docker timestamps plus a TTL with the current time, so the set of `rm`
  requests it makes depends on when the replay runs. Its replay passes `now=`,
  the instant saved with the recording (cassini-ay66, cassini-rmo4.2), instead
  of freezing `datetime`. A label that cassini stamps at request time is handled by the key
  instead: request bodies are normalised before they are hashed, so a create
  stamped with today's expiry matches the one recorded with an earlier one.
- **The API recording covers the ssh transport; an `ssh -L` tunnel is not
  needed.** A recording made over `tcp://` replayed with
  `DOCKER_HOST=ssh://replayhost` and an `ssh` stand-in that pipes stdin and
  stdout to the replay port, as `docker system dial-stdio` does. All 19
  exchanges matched, including the attach, with no misses and nothing unused.
  The CLI's own contribution is the argv it runs,
  `ssh -o ConnectTimeout=30 -T -- <host> docker system dial-stdio`, which is a
  subprocess-level channel like `_run_remote`.

### Each real-daemon test owns its world

1. A test, or an xdist worker, gets an isolated real daemon
   (`capture._isolated_daemon` starts one in dind in about 38 seconds, so start
   it once per worker, not once per test), or it creates only resources that
   carry its own labels.
2. A test asserts only on what it owns: its own labelled containers, never the
   whole daemon's container count or an empty stderr over every container.
3. Serial execution is not isolation. It hides contamination inside one hook run
   and does nothing about another session using the same daemon.

When every test owns its world, the fast and capture batches run in parallel,
and the two batches overlap.

### Harness rules

The test harness follows the same rules it demands of production code:

- **Bounded waits.** Every wait and every docker call in a test helper has a
  timeout.
- **No work at import time.** Daemon availability is evaluated lazily, once per
  session, never by a module-level `skipif` that runs `docker info` in every
  xdist worker.
- **A negative control for every guard.** A structural guard proves its rule
  only when a fixture that breaks only that rule makes it fail.
- **Ratchets only shrink.** An allowlist or a baseline count can go down, never
  up.
- **A flaky test is a defect.** Never raise a threshold or add a retry.

### Gates and evidence

- `make quality`, which `.githooks/pre-commit` runs, is the authoritative gate.
  `make quality-fast` is a worktree executor's own bar, and the lead runs the
  full gate once on the merged tree.
- Every `make test` and `make test-fast` run leaves a Python CPU and memory
  profile under `test-results/hook-profile/<UTC>/` (`tests/profiling_plugin.py`;
  `PROFILE=0` turns it off). Measure any change to the gate's cost against that
  history.
- The gate's cost comes down by removing repeated work, never by skipping,
  deselecting, retrying, or raising a timeout.

## Done when

The test strategy is done when every line names a passing test and the gaps
table is empty:

| Done when | Test | Bead |
|---|---|---|
| Every query flag cassini issues has a real captured command behind it. | `tests/test_captured_command_ratchet.py::test_every_query_flag_has_a_real_captured_command_behind_it` | none |
| Every architecture page's done list names tests that exist. | `tests/test_guards_architecture_done.py::test_every_named_test_exists` | none |
| No test replaces `daemon._cli`: the fake-reply ceiling is zero, and `SLF001` has no `tests/` exemption. | no test yet | cassini-3f38 |
| A fast-batch test needs no real daemon and reaches no remote box. | no test yet | cassini-ja8l, cassini-psvj, cassini-0e7c |
| Each test worker gets its own real daemon, so two full gates on one machine both pass. | no test yet | cassini-ja8l, cassini-i3lx |
| The drift check runs on a schedule against pinned dind, latest dind, and the boxes' daemons. | no test yet | cassini-tnfo |
| Every test helper's Docker call has a timeout, and no test module calls Docker at import. | no test yet | cassini-3071, cassini-4xff |
| `pytest-timeout` bounds every test in the gate. | no test yet | cassini-ncu0.1 |
| Every guard runs in every clone; none skips for a missing export file. | no test yet | cassini-109k |
| The full gate passes twice in a row on a loaded machine, with no rerun. | no test yet | cassini-01qm, cassini-uhr9, cassini-iu9g, cassini-1z3f, cassini-ibyq |

## Gaps on `main`

The following gaps separate `main` from the design:

| Gap | Where | Bead |
|---|---|---|
| 245 fast-batch tests in 23 modules run the real poll script (`Observer.poll()`) against the local daemon through a local-shell stand-in for ssh, unmarked, 14 at a time: 72% of the fast batch's test time. | 23 test modules | cassini-ja8l |
| Capture tests assert exact global daemon state and fail when another session changes it. | `test_capture_freshness.py` | cassini-i3lx |
| The capture batch runs serially as its isolation. | `Makefile` | cassini-ja8l, cassini-i3lx |
| The write-side recording (`qay8_write_side.json`, 22 drivers) is still replayed in argv order by a stand-in for `daemon._cli`. Its build drivers (`start_run`, `ensure_image`, `_assert_image_matches_source`) need real-daemon tests, because BuildKit's gRPC does not replay. | `tests/capture.py`, `tests/test_write_side_queries.py` | cassini-3f38 |
| Six scenarios (`slice-exits`, `slice-supervised`, `kill`, `compose-stack`, `reap`, `start-run`) are recorded at the Engine API, and the drift check runs by hand; no job runs it on a schedule or against the three daemon versions. | `tests/engine_scenarios.py` | cassini-tnfo |
| One `real_purge` test runs a clean `purge_stale_data()` against a fake `daemon._cli` (its `builder prune` is BuildKit gRPC), and `fakedocker` tests script the poll parser's partial replies. | `tests/test_lifecycle.py`, `tests/test_write_side_queries.py`, `tests/test_poll_census.py` | cassini-3f38 |
| 87 test sites in 12 modules still replace `daemon._cli` with a stand-in. `tests/test_guards_no_new_docker_reply_fakes.py` holds each module to a ceiling that only falls, and the `tests/*` `SLF001` exemption stays until the count reaches zero. | 12 test modules | cassini-3f38 |
| Nine modules call `capture.daemon_name()` at import: 96 `docker info` calls per fast batch for deselected tests. | 9 test modules | cassini-4xff |
| Test helpers' docker calls have no timeout. | `tests/` | cassini-3071 |
| A fast-batch test needs the real local daemon. | `tests/test_capture_selection.py` | cassini-psvj |
| The stale-bead docstring guard skips when `.beads/issues.jsonl` is absent, so it is inert in most clones. | `tests/test_guards_stale_bead_pinned_docstrings.py` | cassini-109k |
| No `pytest-timeout`, so a hung test stops the gate with no bound. | `pyproject.toml` | cassini-ncu0.1 |
