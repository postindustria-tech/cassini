# Fleet dashboard

Run `cassini fleet dashboard` in an interactive terminal. It reads immediately
and refreshes every five minutes. Press `r` for an earlier refresh, `1`, `2`, or
`3` to select Fleet, Runs, or Costs, and `q` to quit. A slow read completes before
another refresh starts. `--interval 60` changes the refresh period (minimum 30
seconds); `--since 2026-12-01` limits accounting to that UTC date onward.

The Fleet tab includes configured permanent workers, cloud workers, and current
image builders. Worker health, capacity, load and memory use the same observations
as `cassini fleet status`. Missing observations show unknown capacity. The Runs
tab includes live runs and held launch reservations whose supervisor may not have
started. Builder presence and state come from provider inventory; an old open
billing lifetime cannot make a deleted builder appear live. Builders are not
probed as run workers.

Costs are recorded charges from the controller's durable accounting, grouped by
machine and category. They include retained historical machines as well as
current ones. The default scope is all retained accounting history. Refreshing
the dashboard does not request prices or reconcile cloud bills. Normal fleet
observation refreshes local SSH aliases as `fleet status` does; this command does
not create, delete, or change machines.

Known totals keep currencies separate. Catalogue amounts are estimates, not an
invoice. Unknown and partly priced amounts are never zero; missing attribution,
unpriced resources and incomplete timing remain visible. In-flight usage may not
have a final charge yet. The read timestamp records when this client read the
sources, not when every underlying charge was measured. `cassini fleet costs
--json` exposes the full accounting details and issues.

Inventory and accounting failures are shown independently. A failed pool is
unknown rather than empty; displayed counts describe the inventory successfully
read. If an entire refresh fails, the last displayed snapshot is labelled stale.
For scripts and redirected output use `cassini fleet status --json` and
`cassini fleet costs --json`; the interactive dashboard refuses to start without
a terminal.
