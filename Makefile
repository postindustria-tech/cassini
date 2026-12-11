.PHONY: quality quality-fast format lint lint-fix typecheck test test-fast sync done

# Every test run leaves a Python CPU and memory profile (cassini-4xff), so the
# hook's cost has a history to compare against after each change. pyinstrument
# runs inside every pytest process (controller and each xdist worker) and
# tracemalloc records each test's peak -- in-process, because macOS lets no
# profiler attach to another process without root. Docker is not profiled: it
# is an external dependency and shows as wall time on the frame waiting for it.
#
# PROFILE=0 turns the profiling off; it removes no check. Each run writes
# $(PROFILE_HISTORY)/<UTC>/{fast,capture}/ plus ranking.txt and memory.tsv. The
# summaries are kept forever; the raw pyinstrument sessions of all but the
# newest $(PROFILE_KEEP_RAW) runs are pruned (the disk is shared and nearly full).
PROFILE ?= 1
PROFILE_HISTORY ?= test-results/hook-profile
PROFILE_KEEP_RAW ?= 5
PROFILE_RUN := $(PROFILE_HISTORY)/$(shell date -u +%Y%m%dT%H%M%SZ)
ifeq ($(PROFILE),1)
profile_args = -p tests.profiling_plugin --profile-dir=$(PROFILE_RUN)/$(1) --junitxml=$(PROFILE_RUN)/$(1)/junit.xml
profile_report = uv run python -m tests.profiling_plugin report $(PROFILE_RUN); \
	uv run python -m tests.profiling_plugin prune $(PROFILE_HISTORY) --keep-raw $(PROFILE_KEEP_RAW)
else
profile_args =
profile_report = true
endif

quality: format lint typecheck test ## Run all quality gates (pre-commit) -- the authoritative gate
	@echo "All quality gates passed!"

quality-fast: format lint typecheck test-fast ## Fast gate for a /team executor's own worktree -- see test-fast
	@echo "Fast quality gates passed! (capture/tui NOT run -- see test-fast)"

sync: ## Install/update the dev environment
	uv sync

format: ## Format code with ruff
	uv run ruff format .

lint: ## Check linting
	uv run ruff check .

lint-fix: ## Auto-fix safe lint issues
	uv run ruff check --fix .

done: ## Print each architecture area's definition-of-done verdict; RUN=1 also runs the named tests
	uv run python -m tests.architecture_done $(if $(RUN),--run,)

typecheck: ## Run mypy type checking
	uv run mypy cassini/

test: ## Run the test suite
	# Split, not a blanket -n auto: measured 341s -> 270.6s, safely (cassini-88w).
	# `serial` keeps real process/socket deadline checks out of xdist load.
	# It changes scheduling only: normal network and fixture guards still apply.
	# `capture`/`tui`-marked tests touch a REAL shared daemon/terminal (this
	# machine's own Docker daemon, worker-vm/worker-a-vm, a real tmux pty) and
	# several of them assert EXACT state against it (an exact container count,
	# "unchanged between two polls") -- an assumption of exclusive access this
	# multi-session machine does not grant. A blanket `-n auto` broke that
	# assumption in four confirmed ways (self-collision between this run's own
	# workers, not just ambient load -- see cassini-88w's notes) and once
	# actively blocked another session's commit on this same shared checkout.
	#
	# The other ~862 tests are pure logic with no shared-resource dependency,
	# so they parallelize cleanly: 22s instead of their share of a 341s serial
	# run. The capture/tui set (~64 tests, including two fixtures that each
	# build a real Docker world from an empty dind daemon) stays serial,
	# unchanged from today's known-safe behavior.
	# `dind` is capture's own other half (cassini-i9ec) -- named separately so a
	# file that needs the real daemon with no other reason to carry `capture`
	# still gets excluded from the fast phase and picked up here.
	#
	# A failing batch still writes its profile summary before the target fails:
	# the run that failed is often the one worth reading.
	uv run pytest -m "not capture and not dind and not tui and not serial" -n auto --dist loadscope $(call profile_args,fast) \
		|| { $(profile_report); exit 1; }
	uv run pytest -m "capture or tui or dind or serial" $(call profile_args,capture) || { $(profile_report); exit 1; }
	@$(profile_report)

test-fast: ## The ~862 tests with no shared-daemon/terminal dependency -- safe from ANY worktree
	# For /team executors specifically: unlike a project's own DB (spinnable N
	# times, one per worktree, cassini-stark's model), capture/tui/dind tests
	# validate THIS MACHINE'S ONE REAL Docker daemon (and sometimes worker-vm/
	# worker-a-vm) -- not something a second worktree can get its own private
	# copy of. Running them from more than one worktree at once is exactly what
	# cassini-88w broke. So an executor's own done-bar is THIS target, never
	# `test`/`quality` -- the capture/tui/dind batch is the team lead's job,
	# once, on the merged tree.
	#
	# `fakedocker`-marked tests (cassini-i9ec) are NOT excluded here on purpose:
	# they shell out to their OWN fake docker on tmp_path/PATH, reaching no
	# shared resource at all, so they belong in this fast/parallel/any-worktree
	# batch despite the name-association with "docker" that once excluded them.
	# A short real-process deadline opts into serial explicitly, independently
	# of fakedocker; that marker changes no fixture or network permissions.
	uv run pytest -m "not capture and not dind and not tui and not serial" -n auto --dist loadscope $(call profile_args,fast) \
		|| { $(profile_report); exit 1; }
	@$(profile_report)
