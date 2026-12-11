#!/usr/bin/env bash
# Install or remove the example cron entries that run the fleet controller
# and rebake the fleet image (cassini-9rx5.23, .41; docs/architecture/fleet.md,
# "Controller" and "Bake").
#
#     scripts/fleet-cron.sh install            # dry run: prints the lines and what would change
#     scripts/fleet-cron.sh install --apply    # writes them into this user's crontab
#     scripts/fleet-cron.sh install --pool burst --pool spot --apply   # rebake these pools
#     scripts/fleet-cron.sh remove             # dry run
#     scripts/fleet-cron.sh remove --apply     # takes them out again
#     scripts/fleet-cron.sh rebake             # dry run of the bake the rebake lines run
#     scripts/fleet-cron.sh rebake --apply [--if-changed] [--pool NAME]...
#
# The reconcile entry runs `cassini fleet reconcile --apply` every two
# minutes under `flock -n`, so a tick that comes while the previous one
# still runs (a long archive copy) is skipped instead of running beside it.
# Each tick appends to the log: a "== <date>" line, the controller's output,
# and "== exit <n>". Exit 75 means the tick was skipped because the
# previous one held the lock.
#
# A provider-only lease reaper runs on odd minutes under its own lock and
# bounded log, independent of main reconciliation (cassini-zly5). Seed healthy
# existing workers with complete applying controller observations before
# installing it; missing controller observations fall back to provider creation.
#
# Two rebake entries run this script's `rebake --apply` under their own
# lock and log, so a bake of half an hour never holds up reconcile: weekly
# on Sunday at 03:37 (fresh base images and OS packages), and hourly at
# minute 7 with --if-changed. `rebake` runs `cassini fleet bake` once per
# --pool (the bake's default pool without one), every pool whatever another
# returned, and decides nothing itself (cassini-2i57.17): the command reads
# what it pre-builds from salesagent's profile, resolves main's head and the
# digest of its build inputs, bakes with --if-changed only when the pool's
# newest ready image was baked from other inputs, and holds inputs whose
# bake failed until they change or the weekly bake tries them. So the
# hourly tick and the same `cassini fleet bake --if-changed --apply` typed
# by hand decide the same. The install's git goes first on the bake's PATH,
# since the command runs git itself. Without --apply it is a dry run of the
# bake. The exit is 1 when any pool's bake failed, else the first other
# nonzero exit, else 0, as the bake's own table puts a failure over a
# refusal.
#
#     tail -F ~/.local/state/cassini/fleet-reconcile.log
#     tail -F ~/.local/state/cassini/fleet-bake.log
#
# Each line bounds its log (cassini-9rx5.24): before its tick appends, a log
# past 10 MiB moves to <log>.1, replacing the one there, so a log and the one
# before it hold about 20 MiB at most. The move can never stop a tick: one
# that fails leaves the log where it is, and the tick appends to it. The
# shell opens the log before flock runs, so a tick that moves the log while
# an earlier one still writes (the hourly rebake during the weekly bake)
# leaves the earlier tick's last lines in <log>.1. Follow a log with tail -F,
# which reopens it by name after a move.
#
# Every path in the lines is absolute and resolved when the script runs,
# because cron's PATH (/usr/bin:/bin) finds neither a uv-installed cassini
# nor anything in ~/.local/bin. CASSINI_BIN, FLOCK_BIN, GIT_BIN and
# BASH_BIN name other binaries. Each line ends in a marker comment, which
# cron's /bin/sh ignores: `# cassini-fleet-reconcile` or
# `# cassini-fleet-rebake` or `# cassini-fleet-reap`. The script finds its own entries by those
# markers and leaves every other line of the crontab as it is.

set -euo pipefail

MARKER="# cassini-fleet-reconcile"
REBAKE_MARKER="# cassini-fleet-rebake"
REAP_MARKER="# cassini-fleet-reap"
# The size, in bytes, past which a line moves its log aside: 10 MiB.
LOG_BOUND=10485760

usage() {
  echo "usage: $0 install|remove [--pool NAME]... [--apply]" >&2
  echo "       $0 rebake [--if-changed] [--pool NAME]... [--apply]" >&2
  exit 2
}

action=""
apply=0
if_changed=0
pools=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    install | remove | rebake)
      [ -z "$action" ] || usage
      action="$1"
      ;;
    --apply) apply=1 ;;
    --if-changed) if_changed=1 ;;
    --pool)
      [ "$#" -ge 2 ] || usage
      # A pool name is a lowercase DNS label (cassini/fleet/config.py), so
      # it is one plain word in a cron line.
      case "$2" in
        "" | -* | *[![:lower:][:digit:]-]*)
          echo "$0: --pool '$2' is not a pool name (a lowercase DNS label)" >&2
          exit 2
          ;;
      esac
      pools="$pools $2"
      shift
      ;;
    -h | --help)
      sed -n '2,61p' "$0"
      exit 0
      ;;
    *)
      echo "$0: unknown argument: $1" >&2
      usage
      ;;
  esac
  shift
done
[ -n "$action" ] || usage
if [ "$if_changed" -eq 1 ] && [ "$action" != "rebake" ]; then
  echo "$0: --if-changed belongs to rebake" >&2
  usage
fi

# A path cron's sh reads as one word, with no character crontab treats
# specially (% ends a crontab command).
plain() {
  case "$2" in
    /*) ;;
    *)
      echo "$0: $1 must be an absolute path, not '$2'" >&2
      exit 1
      ;;
  esac
  case "$2" in
    *[!A-Za-z0-9._/+-]*)
      echo "$0: $1 '$2' holds a character the cron line would need quoted; use a plainer path" >&2
      exit 1
      ;;
  esac
}

# The absolute path of an executable: the override when one is given, else
# the one PATH finds.
resolve() {
  local name="$1" knob="$2" given="$3" found
  if [ -n "$given" ]; then
    found="$given"
  else
    found="$(command -v "$name" || true)"
  fi
  if [ -z "$found" ] || [ ! -f "$found" ] || [ ! -x "$found" ]; then
    if [ -n "$given" ]; then
      echo "$0: $name: $given is not an executable file" >&2
    else
      echo "$0: no $name on PATH ($PATH); install it, or name it in $knob" >&2
    fi
    exit 1
  fi
  case "$found" in
    /*) ;;
    *) found="$(cd "$(dirname "$found")" && pwd)/$(basename "$found")" ;;
  esac
  plain "$name" "$found"
  printf '%s\n' "$found"
}

state="${XDG_STATE_HOME:-$HOME/.local/state}/cassini"
plain "the state directory" "$state"

if [ "$action" = "rebake" ]; then
  cassini="$(resolve cassini CASSINI_BIN "${CASSINI_BIN:-}")"
  git="$(resolve git GIT_BIN "${GIT_BIN:-}")"
  # The bake reads its repository with git; cron's PATH is /usr/bin:/bin.
  PATH="$(dirname "$git"):$PATH"
  export PATH
  flags=()
  [ "$if_changed" -eq 0 ] || flags+=(--if-changed)
  [ "$apply" -eq 0 ] || flags+=(--apply)
  status=0
  # One bake per pool, every pool whatever another returned.
  bake_pool() {
    local rc=0
    "$cassini" fleet bake "$@" ${flags[@]+"${flags[@]}"} || rc=$?
    if [ "$rc" -eq 1 ] || [ "$status" -eq 0 ]; then
      status="$rc"
    fi
  }
  if [ -z "$pools" ]; then
    bake_pool
  fi
  for pool in $pools; do
    bake_pool --pool "$pool"
  done
  [ "$apply" -eq 1 ] || echo "dry run: the bake changed nothing; pass --apply to bake"
  exit "$status"
fi

err="$(mktemp)"
trap 'rm -f "$err"' EXIT

# This user's crontab, or nothing when there is none. Any other failure
# stops the script: writing a crontab over one it could not read would
# drop every line in it.
current=""
if ! current="$(crontab -l 2>"$err")"; then
  if grep -qi "no crontab" "$err"; then
    current=""
  else
    echo "$0: crontab -l failed, so nothing was changed: $(cat "$err")" >&2
    exit 1
  fi
fi
ours="$(printf '%s\n' "$current" | grep -F -e "$MARKER" -e "$REBAKE_MARKER" -e "$REAP_MARKER" || true)"
others="$(printf '%s\n' "$current" | grep -vF -e "$MARKER" -e "$REBAKE_MARKER" -e "$REAP_MARKER" || true)"

write_crontab() {
  if [ -n "$1" ]; then
    printf '%s\n' "$1" | crontab -
  else
    printf '' | crontab -
  fi
}

if [ "$action" = "remove" ]; then
  if [ -z "$ours" ]; then
    echo "not installed: no Cassini scheduler marker in the crontab; nothing to change"
    exit 0
  fi
  echo "remove from the crontab:"
  printf '%s\n' "$ours" | sed 's/^/- /'
  if [ "$apply" -eq 0 ]; then
    echo "dry run: nothing changed; pass --apply to write the crontab"
    exit 0
  fi
  write_crontab "$others"
  echo "removed; the logs and the lock files are left where they are"
  exit 0
fi

cassini="$(resolve cassini CASSINI_BIN "${CASSINI_BIN:-}")"
flock="$(resolve flock FLOCK_BIN "${FLOCK_BIN:-}")"
git="$(resolve git GIT_BIN "${GIT_BIN:-}")"
bash="$(resolve bash BASH_BIN "${BASH_BIN:-}")"
self="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
plain "this script" "$self"
lock="$state/fleet-reconcile.lock"
log="$state/fleet-reconcile.log"
bake_lock="$state/fleet-bake.lock"
bake_log="$state/fleet-bake.log"
reap_lock="$state/fleet-reap.lock"
reap_log="$state/fleet-reap.log"
# The clause each line runs before its tick (cassini-9rx5.24): a log past
# LOG_BOUND moves to <log>.1, replacing the one there. Every branch
# succeeds, so a move that fails never stops the tick. Unquoted, the count
# loses the spaces macOS's wc pads it with; the path is plain (above), and
# the clause holds no %, which ends a crontab command.
bounded() {
  printf '{ [ ! -f %s ] || [ $(wc -c < %s) -le %s ] || mv -f %s %s.1 || true; }' "$1" "$1" "$LOG_BOUND" "$1" "$1"
}
# Each tick makes the state directory first: the log redirect needs it
# before anything runs, so a directory removed after install would
# otherwise stop every tick silently (cassini-9rx5.29). Then it bounds its
# log, and only then appends to it.
line="*/2 * * * * mkdir -p $state && $(bounded "$log") && { echo \"== \$(date -u)\"; $flock -n -E 75 $lock $cassini fleet reconcile --apply; echo \"== exit \$?\"; } >> $log 2>&1 $MARKER"
# Offset from reconciliation and under a different lock: a hung observation
# or copy must not prevent provider-only controller-lease expiry.
reap_line="1-59/2 * * * * mkdir -p $state && $(bounded "$reap_log") && { echo \"== \$(date -u)\"; $flock -n -E 75 $reap_lock $cassini fleet reap --apply; echo \"== exit \$?\"; } >> $reap_log 2>&1 $REAP_MARKER"
passed=""
for pool in $pools; do passed="$passed --pool $pool"; done
rebake="CASSINI_BIN=$cassini GIT_BIN=$git $flock -n -E 75 $bake_lock $bash $self rebake"
weekly="37 3 * * 0 mkdir -p $state && $(bounded "$bake_log") && { echo \"== \$(date -u)\"; $rebake --apply$passed; echo \"== exit \$?\"; } >> $bake_log 2>&1 $REBAKE_MARKER"
hourly="7 * * * * mkdir -p $state && $(bounded "$bake_log") && { echo \"== \$(date -u)\"; $rebake --if-changed --apply$passed; echo \"== exit \$?\"; } >> $bake_log 2>&1 $REBAKE_MARKER"
lines="$(printf '%s\n%s\n%s\n%s' "$line" "$weekly" "$hourly" "$reap_line")"

echo "cron entry, every two minutes, skipped while the previous one holds the lock:"
printf '%s\n' "$line"
echo "independent provider-only lease expiry, every two minutes under its own lock:"
printf '%s\n' "$reap_line"
echo "rebake entries, weekly and hourly when salesagent's build inputs changed, under their own lock:"
printf '%s\n' "$weekly" "$hourly"
echo "cassini: $cassini"
echo "flock: $flock"
echo "git: $git"
echo "lock: $lock"
echo "log: $log (moved to $log.1 past 10 MiB)"
echo "bake lock: $bake_lock"
echo "bake log: $bake_log (moved to $bake_log.1 past 10 MiB)"

if [ "$ours" = "$lines" ]; then
  echo "already installed: nothing to change"
  exit 0
fi
if [ -n "$ours" ]; then
  echo "replace in the crontab:"
  printf '%s\n' "$ours" | sed 's/^/- /'
  printf '%s\n' "$lines" | sed 's/^/+ /'
else
  echo "add to the crontab:"
  printf '%s\n' "$lines" | sed 's/^/+ /'
fi
if [ "$apply" -eq 0 ]; then
  echo "dry run: nothing changed; pass --apply to write the crontab"
  exit 0
fi
mkdir -p "$state"
if [ -n "$others" ]; then
  write_crontab "$(printf '%s\n%s' "$others" "$lines")"
else
  write_crontab "$lines"
fi
echo "installed; follow them with: tail -F $log $bake_log $reap_log"
