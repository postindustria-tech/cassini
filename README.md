# cassini

A CLI for running, monitoring and archiving a project's tests on remote Linux
workers. Use an existing worker or a fleet of permanent machines and temporary
AWS or Hetzner Cloud servers. A fleet controller preserves results and retires
idle temporary workers.

Built first for `salesagent`, still its most complete profile, but not specific
to it — see "Add your own project" below. See
[`docs/architecture/topology.md`](docs/architecture/topology.md) and
[`docs/box-provisioning-checklist.md`](docs/box-provisioning-checklist.md) for
worker isolation and provisioning.

Used by more than one person against shared remote boxes. If you're
new here, read "Install" and "Remote box access" below, then skim "How you
run things" for the actual command surface.

## What's here

- **`cassini`** (`cassini/`) — the CLI: syncs a worktree to the box, launches
  full suites or selective slices, tracks run status, pulls results back.
- **`bin/sa-top`** — a legacy name: an 8-line shim that execs `cassini top`,
  whose interactive view itself now redirects to `cassini stats`.
- **`bin/salesagent-remote-run`** — the box-side dispatch/sync/slot-management
  wrapper that shells out to `cassini` (`host`, `run-base`, `wid`, `is-live`,
  `sync`, `start-run`, `follow`) — the dependency runs this direction only;
  `cassini run` never invokes it.

## Architecture

`docs/architecture/` describes cassini as it should be: the principles, the
target design for each area, how far `main` is from it, and the beads that
close each gap. Read `docs/architecture/README.md` before touching lifecycle,
reaper, sidecar, or Docker-access code; it also gives the order the open
architecture work lands in.

## Public source and deployment examples

Licensed under [Apache-2.0](LICENSE); see [NOTICE](NOTICE). Versioned packages,
checksums and release notes are available from
[GitHub Releases](https://github.com/postindustria-tech/cassini/releases).

Checked-in accounts, hostnames, addresses, ACL identities and controller SSH
keys are illustrative examples. Configure your own deployment values and
authenticated host keys before using the provisioning or team-setup scripts.
Application credentials belong outside the checkout. Raw operational logs,
private deployment data and internal agent state are not part of this source tree.

## Install

Prerequisites: [`uv`](https://docs.astral.sh/uv/), Docker (or a Docker
context reachable via SSH — see below), and SSH access to whichever remote
box you'll be pointing at (see "Remote box access").

Install the v0.2.10 wheel from the public release:

```bash
uv tool install --python 3.12 --from \
  https://github.com/postindustria-tech/cassini/releases/download/v0.2.10/cassini-0.2.10-py3-none-any.whl \
  cassini
cassini --version
```

Download the wheel and `SHA256SUMS` from the same release to verify the package
before installing. The [changelog](CHANGELOG.md) describes changes by version.

### Development checkout

For an editable development installation:

```bash
git clone https://github.com/postindustria-tech/cassini.git
cd cassini
uv tool install --editable .
ln -sf "$(pwd)/bin/sa-top" ~/.local/bin/sa-top
ln -sf "$(pwd)/bin/salesagent-remote-run" ~/.local/bin/salesagent-remote-run
```

`--editable` means the installed `cassini` command always reflects this
checkout live — `git pull` is enough to pick up changes, no reinstall needed.

### Configuration and existing installations

Keep deployment settings and credentials outside the installed package:

- `~/.config/cassini/fleet.toml` selects the controller, permanent workers and
  cloud pools.
- `~/.config/cassini/<profile name>.env` holds the private values a profile
  forwards, such as SalesAgent's GAM credentials and suite settings.
- SSH aliases, authenticated host keys and cloud credentials stay in their
  existing SSH and provider configuration files.

Project behavior comes from a project profile or Cassini's bundled integration
profile. Replacing the package can change bundled defaults. Before moving an
existing customized installation to a public release, compare its effective
profile and preserve any private overrides. `CASSINI_PROFILE` can explicitly
select a profile outside the checkout; it selects a complete profile rather
than merging individual settings. Initial team setup writes deployment
configuration and is separate from changing the installed package version.

## Remote box access

cassini itself never runs your workload locally — every `run`/`test` targets
a remote box over SSH, named by a `REMOTE_TEST_HOST` SSH alias (see "How you
run things" below). You need:

1. An entry in your own `~/.ssh/config` for that alias, reachable (directly,
   or via a VPN like Tailscale if the box isn't on the public internet).
2. A user account on the box itself with Docker access.

Ask whoever owns the box for both — this repo does not provision remote-box
access for you, and (deliberately) does not hardcode anyone's specific
IP/hostname/credentials in tracked files. `docs/box-provisioning-checklist.md`
covers how a NEW box gets set up, if you're doing that rather than joining an
existing one.

## How you run things

```bash
cassini run [args]            # launches on the box, DETACHED, returns immediately
cassini run --nodetach        # waits, exits with the suite's own code
cassini test <suite> [-k ...] # a SLICE: pytest in the app image, seconds not minutes
cassini status [id]           # daemon + manifest; no files consulted
cassini stats                 # live monitor (TUI), repaints like top(1), Ctrl-C to leave
cassini stats --once          # one JSON snapshot, for scripting/agents
cassini follow [id]           # stream an in-flight run's logs
cassini logs [id]             # dump a run's persisted log
cassini kill [id]             # by label, re-polls until the worktree is genuinely clear
cassini sync                  # mirror this worktree to the box without launching anything
cassini fleet status          # fleet workers, capacity and health
cassini fleet dashboard       # fleet and costs TUI; refreshes every five minutes
cassini fleet costs           # monetary charges, elapsed and allocated machine time
```

`REMOTE_TEST_HOST=<ssh-alias>` picks which box a command targets; unset, it
falls back to a default (see `cassini/runtime.py`). Every command's own
output states which host and worktree it actually ran against — if a run's
banner ever names code that isn't yours, that means your shell's cwd/env
differed from what you expected, not a routing bug.

**A bare `cassini run` exits 0 the moment the run LAUNCHES.** That is not a
pass. The banner says so, and `--nodetach` is how you gate on the actual
result.

### What the box does for itself

- **It keeps its copy of cassini current.** A launch syncs the box's copy of
  cassini, skips the sync when nothing changed, and stamps the source
  fingerprint per host, so a launch to another box never trusts this box's
  stamp.
- **A reaper cleans up.** `cassini reap` runs at the start of every launch and
  from the box's cron, for an idle box. It removes cassini's expired
  containers, images of worktrees that have gone dormant, and build cache
  beyond `BUILD_CACHE_KEEP_BYTES` (40 GiB). The cron records which code it
  ran, because a cron job cannot refuse to run stale code.
- **A wedged run is visible.** `cassini stats` and `cassini top` show a
  `QUIET` column, the time since the run last printed. `ELAPSED` reads the
  same for a healthy run and a stuck one; `QUIET` does not.

## Issue tracking

Report bugs and feature requests in
[GitHub Issues](https://github.com/postindustria-tech/cassini/issues).
Contributors with a configured Beads workspace can use `bd prime` for its
workflow. The internal issue database and private deployment records are not
distributed with the source or packages.

## Add your own project

A repo names its own facts in a `.cassini.toml` at its root (or
`[tool.cassini]` in its `pyproject.toml`, or `$CASSINI_PROFILE=/path/to/file.toml`
for CI/one-offs). Two fields are required, no default for either:

```toml
[tool.cassini]
compose_file = "docker-compose.yml"
service = "tests"
```

Everything else is optional, and declaring none of it is a real, safe answer
("I have not said" — cassini falls back to its own defaults rather than
silently inheriting salesagent's):

- `id_prefix` — short prefix for cassini's worktree/run ids (default `sa-`)
- `suites` — table of suite name → extra pytest args, e.g. `unit = "-m 'not slow'"`
- `needs_db` — which suites need the per-worktree Postgres sidecar
- `command` / `slice_command` / `run_command` — how a slice/full run actually
  invokes your tests, if not plain `pytest` inside `service`
- `env` / `suite_env` — environment variables a run/suite needs
- `forward_env` — names of variables a launch forwards from the caller's shell
  (a credential, a per-invocation knob). A name the shell leaves unset or empty
  is read from the profile's secrets file, `~/.config/cassini/<profile name>.env`
  (`$XDG_CONFIG_HOME/cassini/` when set): one `NAME=value` per line (NAME in
  capitals, digits and `_`), `#`
  comments and blank lines skipped, one pair of surrounding quotes stripped, a
  value on one line (put a JSON key such as `GAM_SERVICE_ACCOUNT_JSON` in
  minified; a name set twice takes the later line). It must be your own
  regular file, mode 600 (`chmod 600`), outside the repository, or the launch
  is refused with exit 2 and nothing synced. A name the profile does not
  forward is ignored and named (one set to no value is only counted). No value
  is printed or put on an argv; the banner names each key and its source.
  `cassini run`, `cassini start-run` and `cassini test` all read it, and only
  for a profile that declares `forward_env`. `cassini env` (`--json` for a
  script) shows each name a launch forwards and its source, and whether the
  file passes these checks, without printing a value
- `required_services` / `provisioning_services` — which compose services a
  run depends on vs. which mean "still booting" (both prefix-matched)
- `db` — the sidecar database image/credentials, if `needs_db` names any suite
- `idle_timeout_minutes` — how long a fleet machine may stay idle after this
  repo's full run before the fleet deletes it, in whole minutes from 1 to 60
  (default: the fleet pool's, 30). At most 60, because the run's supervisor
  that carries it is reaped an hour after the run ends (cassini-2i57.66 owns
  lifting that); a Hetzner server still stays to the end of its paid hour
- `[tool.cassini.sync] include` — gitignored paths to mirror to the box anyway
  (a pinned release bundle, a fetched fixture corpus a CI prepare step writes
  before the container runs); every other gitignored path stays excluded, e.g.
  `include = ["tests/storyboard/runner/adcp-*/"]`

`cassini/profiles/salesagent.toml` is a worked integration example;
`cassini/profile.py` documents the fields and profile selection order. Commit
non-secret project settings in `.cassini.toml` or `pyproject.toml` when they
should travel with the project. Keep credentials and installation-specific
values outside the checkout. Bundled profiles (`cassini/profiles/*.toml`) are
selected by project marker files when no explicit or project profile is found.
