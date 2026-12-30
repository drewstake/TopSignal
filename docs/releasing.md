# Releasing changes to peteamdpc

Describe the change you want and keep peteamdpc open at `http://127.0.0.1:4173/bot`.
By default, the agent makes and tests the change in the local checkout, reviews
the diff, then commits, pushes and deploys it with the command below. The agent
tells you when the served page is verified and ready to refresh. Say “local only”
to keep the work in the checkout, or specify where to stop. Leave the local app closed.

```powershell
$message = @'
Adjust dashboard spacing

## What changed
Align the dashboard chart columns at laptop widths.
## Why
The final column clipped its units.
## Impact
Only the chart grid changes.
## Validation
Focused chart tests and isolated browser preview passed. Push CI and host verification pending.
'@
$message | Set-Content -Encoding UTF8 tmp/release-message.md
npm run release -- ship --paths frontend/src/styles/workspace.css --message-file tmp/release-message.md
```

Use exact tracked paths for whole-file edits. For partial files or new files,
stage only reviewed hunks, inspect `git diff --cached`, then use
`--staged (git write-tree) --message "..."`. If unrelated hunks are already
staged in the same file, apply the intended patch in a separate clean worktree,
commit there, and pass its SHA with `--commit` from the original checkout.
Never stash, reset, add all files, or include another local commit to ship.

The command pushes to main, overlaps CI with preparation, and reports the lane
and reason. The running task, verified source, served HTML and both deployed
revisions determine eligibility. Every push still runs the complete CI workflow.
Dashboard publication requires both frontend shards, the aggregate frontend
gate, quality checks and a digest-verified production artifact from the same
main push and attempt. Partial reruns with mixed attempts cannot publish.
Unrelated jobs can finish in parallel. A known failed check blocks publication.
Check the final run result even if the dashboard was already verified.
The full lane requires every CI gate, isolated local validation and broker,
research, migration, recorder, ACL and integrity gates.

## Automatic routing

The running backend's classifier compares regular Git blobs with both the
backend and displayed dashboard. Accumulated changes must be safe in both
comparisons. The candidate cannot widen its own permissions. Examples include

- Scoped chart, Terminal, navigation and analytics spacing, typography, grid
  and color rules, including supported media queries. Theme RGB values and
  six-digit palette swatches can change. Selectors and declarations outside
  the reviewed grammar must stay fixed.
- Literal JSX text, classes and SVG paint in named components. A restricted
  TypeScript expression grammar also covers display calculations, chart
  measurements, panel sizing, ordering and appearance defaults in audited
  leaves. Read-only expressions may vary inside existing slots. Imports,
  arbitrary event handlers, side effects, account/session bindings, storage
  access, network calls and data contracts stay fixed.
- New or appended tests for reviewed components. The production build excludes
  test content from Tailwind and rejects test modules in the import graph.
  Changing an existing assertion or removing a test requires full validation.

Other changes use the full lane, including new runtime modules, ambiguous
syntax, trading controls, account management, API/auth, dependencies, migrations,
release tooling and mixed changes. Pending migrations still block routine
activation. Never weaken the classifier to publish a specific commit.
For a diagnostic comparison, from the repository root run
`node scripts/dashboard-eligibility.cjs <backend> <dashboard> <candidate>`
using exact local Git revisions. Only ship's deployed classifier is authoritative.

## Isolated visual preview

After `npm ci` and `npm --prefix frontend ci`, install the matching browser once
with `npx playwright install chromium --only-shell`. Run `npm run preview:release`
for frontend work. It type-checks, builds with production loopback settings and
private Vite inputs disabled, and tests a clean headless browser without a
listening server or live account. Every request is intercepted. WebSockets,
unexpected writes and outside requests fail the check. Only the synthetic
device sign-in can POST. The market fixtures provide candles, depth, prices,
trades and options, including stale, disconnected and recovered states.

Inspect PNGs and `report.json` under the printed `tmp/release-preview` directory.
Coverage includes Terminal at 1366×768, 1920×1080, 2560×1440 and 3440×1440,
GEX, measurement mode, divider persistence, Bot navigation and console errors.
Add a focused regression or preview action for changes outside those flows.
Review affected screens visually. Dimensions alone cannot detect every overlap.
Use `-- --dist <unpacked-build>` to inspect existing release assets. With
`-- --candles <file>`, supply a previously approved, de-identified read-only
sample of up to 2,000 chronological numeric [open, high, low, close, volume]
rows in JSON. Timestamps are simulated. Live production data requests are
excluded because some reads refresh provider caches. Never supply private
configuration, user data or full recording archives.

If you ask to prepare a change and hold it for “okay deploy”, the agent adds
`--prepare-only` to the normal ship command. This pushes, tests and stages the
exact change. On “okay deploy”, resume with `ship --commit <prepared-sha>`.
The receipt records elapsed time from both push and the deployment request.

A full release reports open research windows as soon as peteamdpc is staged.
Keep the ship command running. If you explicitly approve cutting those windows
short for this release, run `npm run release -- ship --approve-research-gaps <sha>`
in another shell. That waiting attempt uses the same prepared files and still
requires a flat broker. An ordinary deploy request waits for the windows to close.

Dashboard files use immutable commit URLs. A locked pointer switch selects
the HTML; rollback retains old asset URLs. A full release carries those URLs
forward and starts with its own dashboard. Staging creates a normal directory
under the protected frontend outside the public tree. Windows owner-only
temporary directories can drop the service's inherited read grant. The viewer
and host must both read and hash the versioned index and all assets before
publication, even on a resumed stage. Both recheck the routed page afterward.
If an immutable URL fails, inspect the service's read access and the exact
artifact receipt. Never broaden permissions or replace a published build.
Full preparation and safe-window
polling leave trading and recording active. Research gaps always require a
fresh, separate decision. Refresh peteamdpc only after the command verifies
the page and every candidate asset through the viewing connection.

**Recovery.** Rerun `npm run release -- ship --commit <sha>`. It reuses the
verified build and matching prepared release. The failing step and phase times
are in `tmp/releases/ship/<sha>/timing.json`; full test logs sit alongside it.
An interrupted full switch requires inspection of the task, STOP ownership and
activation.log before another switch. For a dashboard rollback run
`npm run release -- ship --rollback <currently-displayed-dashboard-sha>`.
The target for the first real dashboard shipment is 2–3 minutes from push
through verified viewing bytes. Record actual wall time and CI job timestamps.

Each invocation prints elapsed time, stages, CI jobs, blockers, research status
and verification. Remaining-time estimates require three or more comparable
single-attempt observations with a maximum/minimum ratio at most 1.5. Treat
safe-window waits as unbounded. Version 2 timing receipts include CI gate
duration versus residual waiting, local checks, checkout, install, transfer,
host preparation, activation and viewing verification. Child steps overlap
parent steps. Never sum the whole list. During full activation, independent
one-second viewing probes estimate API, worker health and dashboard outages
from first failure to next success. Unbounded samples report null. Intervals
include connection effects and are separate from host graceful stop and startup.
Only the old or new index counts as dashboard uptime. The viewer's temporary
connecting page can also return HTTP 200.
Dashboard continuity uses the before/after listener identities and independent
recorder samples. A receipt cannot resolve an interruption on its own.

**One-time installation.** Prepare with `ship --commit <sha> --prepare-only`.
Ask before the first production switch. On this PC, port 4173 has a separate
Study View and 4176 is the SSH forward to peteamdpc. After approval, run
`npm run release -- ship --commit <sha> --install-publisher`. If needed, it
hands static requests to peteamdpc and retains old assets for existing tabs.
The viewing handoff restores the prior viewer on failure.

**ProjectX recorder upgrade during a connection conflict.** If the old API
occupies the Market Hub slots and the verified shared-session recorder is
receiving HTTP 429, an authorized coordinated upgrade can use
`npm run release -- ship --commit <sha> --recover-market-session`. The exact
commit's CI receipt selects this mode for one activation. Preflight saves the
actual interrupted recorder status and checks broker exposure and research
windows. After graceful API shutdown, the same recorder PID and capture have
95 seconds to show two increasing durable samples with fresh MNQ depth,
quotes and trades. The switch records the restored baseline, checks the
broker again and starts the candidate. Failure to recover restores the
previous task. Final verification checks that all three market counts continued
to advance and retains both the interruption and recovery receipts.

## Connection

Install local dependencies with `npm ci`, `npm --prefix frontend ci` and the
backend test requirements in `backend/.venv`. Use authenticated Git, gh and
OpenSSH. The private `tmp/release-host.json` needs only `host`, `key`,
`repository` and `staging_root`. The command reads the running task's
protected release profile on peteamdpc, including the complete companion list.
Historical research-gap and storage-transition approvals are never inherited.
The lower-level validate/package/stage/activate commands remain available for
diagnosis and separately reviewed transitions.

## Preserved gates and recovery

- Entire source/asset archives are SHA-256 checked before extraction. Reject
  traversal, links, Windows device names, duplicate/case-colliding paths, extra
  files, secrets and local runtime/storage directories. Candidate and previous
  release paths are distinct; existing releases are never overwritten.
- Source, assets, private environment, certificates, and installed dependency
  inventories are checked again immediately before switching and after startup.
  Each inventory uses up to eight I/O workers to read and hash all files afresh;
  no timestamp, size-only shortcut or cached hash replaces content verification.
  An unchanged requirements file allows copying the previous Python environment
  into a release-owned directory with eight bounded file-copy workers. Every
  copied file is still compared with a fresh source inventory. Copy failures or
  nested links reject the candidate. Shared environment junctions are not created
  or recursively hardened. Changed runtime dependencies get a fresh environment.
- During private staging the candidate interpreter imports startup modules
  offline, with dotenv disabled and an in-memory database URL. It compiles
  verified application and dependency sources into a new `bc/` directory.
  Windows paths too long for safe ACL handling use source imports. Each
  generated file has a checked source hash and a separate SHA-256 digest of
  the complete bytecode. The regular ACL and inventory checks include every
  file in this prefix, including nested dependency paths, on both releases.
  The integrity verifier runs independently of this cache. Candidate checks,
  security validation, migrations and the API still run on every switch.
- Staging and candidate directories are private before copying configuration.
  The existing installer validates the limited service identity and every
  candidate ACL. Runtime ACL validation remains unchanged. The running release
  and its dependency environment are never modified by preparation.
  ACL checks share one fresh descriptor read per item within a validation pass,
  resolving SIDs directly. No ACL acceptance is cached across release phases.
- Database migration readiness is checked without applying migrations. Pending
  migrations, storage cutovers, changed private configuration/certificates and
  independent recorder/tool upgrades require their existing reviewed procedures
  before using this routine activation path. Follow
  [the storage policy](supabase-storage-policy.md) and
  [Windows operations](windows-24x7-operations.md); no cloud history, retention
  cleanup or backup is silently introduced by this command.
- Before requesting STOP, `check-app` imports the full candidate and validates
  its production configuration while the previous release is serving. This
  registers the routes without entering the application lifespan. Each broker
  check and the supervisor's pre-migration check run fresh validation through
  `app.runtime_security`. The API uses the same validator at startup. Broker
  checks resolve the same user credentials as the API through `app.projectx_access`.
  Preflight and rollback for an older release use its own original checks.
- Broker calls are restricted to login/account/position/order reads. Check all
  scoped accounts are eligible and simulated, configuration and runner identity
  are unchanged, no order attempt is pending/unknown, and positions/orders are
  flat before stopping and again before activation. The application security
  validator also checks local authority, authentication and production settings.
- A uniquely owned STOP marker and existing supervisor lock coordinate graceful
  shutdown. After the lock is released, a fresh Windows TCP listener snapshot
  must show both ports free on all IPv4 and IPv6 interfaces. A busy port or a
  failed read keeps the switch waiting until the existing deadline. A
  pre-existing or replaced operator STOP is never removed. The task
  keeps its existing principal, triggers, settings and arguments except release
  paths. No force-kill is used to meet a deadline.
- After preflight, a full switch sends [Recovery Watch](recovery-watch.md#planned-deployments)
  a temporary notice for worker and trade progress emails. The switch clears
  it after verification or rollback, including on errors. The notice has no
  effect on release gates, STOP ownership or independent recording.
- After startup, the broker gate accepts the existing worker safeguard that
  stops a provider-routing run with `worker_restart_requires_rearm` and disables
  its configuration. It requires the same run ID and unchanged trading settings;
  only the enabled flag and update timestamp may change. This is never accepted
  before the switch.
- Only after a full switch passes host and viewing-PC verification can `ship`
  continue the single running, opted-in, host-pinned Practice bot. It takes
  the exact dates and cutoffs from the outgoing process's active review.
  The clean stop must release the lease. The new worker must have stopped
  the same run itself. The receiving API checks the unchanged settings, host
  pin, account, delivery, exposure, pending orders, daily limits and worker
  admission again. Each remaining window needs fresh opening checks.
  Today-only approval never carries into tomorrow. Preparation, rollback,
  dashboard publication and unrelated restarts cannot initiate a transfer.
- The protected stage holds `practice-stopped.json` for an eligible stop,
  `practice-attempt.json` before the single request and `practice-resumed.json`
  after confirmation. The temporary service-readable copy is removed after
  the request. The handoff expires five minutes after capture. If confirmation
  fails, check Bot activity and reconcile the account. Never replay a start
  or roll back a verified release because a response was lost. A stopped
  bot needs a fresh owner review and Start from the dashboard.
- Verify actual frontend bytes, API liveness/readiness, worker health, broker
  configuration, independent recorder PID, all other TopSignal task definitions,
  and three recording observations over 20 seconds. Missing recording, new
  drops, capture restarts or durability regression fail verification. The API's
  local-device authentication is required for the recording check.
  All full switches allow up to 90 seconds for a fresh independent study
  heartbeat before the three required observations. The study reconnects to
  the API and publishes every 30 seconds even with all bots stopped. Active
  bots also require initial capture registration within this window. In an
  open session each processing study must also report a newly committed market
  timestamp after startup monitoring begins. A reconnect can initially report
  the last timestamp from before the stop. During
  startup the release checks independent continuity and tracks every registered
  application capture. The receipt includes the startup observations separately.
  Any loss, restart, regression, wrong scope or timeout fails the switch.
  The study must also pass the final freshness check after both intervals.
  The independent recorder's fresh status, PID, capture, error counts and durable
  event index are checked from before the switch through final verification.
  Application captures are additionally required for enabled, running bots;
  deliberately disarmed bots do not create application captures.
- If candidate startup/verification fails, restore the previous task action and
  verify it. Recheck broker exposure and release integrity before stopping a
  partially started candidate. If exposure is active or the rollback gate cannot
  be verified, stop the rollback procedure and report the error, leaving that
  candidate available to manage its position. A shutdown timeout leaves STOP
  latched for operator diagnosis. Never blindly retry an interrupted switch;
  inspect task/marker ownership and `activation.log` first.

Host receipts stay in the private staging directory: `prepared.json`,
`broker-before.json`, `broker-latest.json`, `ci.json`, `recording-verification.json`,
task XML and `activation.log`. Retain the previous release for rollback; cleanup
is deliberately a separate authorized operation.

`activation.log` includes durations for dependency preparation, integrity and
broker checks, ACL hardening/validation, migrations and graceful stop. Use these
timings to diagnose a slow release without disabling a gate. The supervisor
checks STOP during its normal health wait; shutdown deadlines and the exclusive
lock remain unchanged. Archive recovery can abandon read-only coverage planning
on shutdown, retaining received bars and its old cursor for an idempotent retry.
Both archive producers are asked to drain even if either one times out; a failed
drain still prevents the worker from releasing its lease as a clean shutdown.

The initial STOP fences broker mutations and starts worker cleanup while
Uvicorn closes HTTP connections. Once the evaluator and streams stop, the
worker drains its writers and closes retained archive connections. See
`shutdown_timing` for `archive_connections`. App lifespan shutdown joins that
same cleanup before releasing the database lease. An incomplete cleanup
retains the lease and blocks continuation. The 40-second application budget
and Uvicorn's 30-second grace period share the same start signal.

On a production stop, the broker event and sampled quote writers pause new
transfers from their durable queues into the market archive. They keep saving
incoming events while the streams close. The final broker event pass saves
any remaining in-memory events to the local FULL-synchronous SQLite queue.
The next worker resumes transfers by configured scope, even with trading
stopped. The five-second drain still requires both writers to exit and the
critical memory queue to be empty. Check `archive_event_shutdown_timeout`
for the unfinished writer and `archive_event_shutdown_unsaved` for unsaved
events. Either failure blocks automatic Practice continuation.

The trade progress recorder stops new position checks across all accounts
before signalling sockets. It reaps shared callbacks, then joins account
readers and writers concurrently, retaining the recorder lock and group
committer through the final writes. In the app log, `shutdown_timing` records
elapsed milliseconds for each component, including overlapping position
reads, socket joins and final flushes. Worker numbers are local to that stop.
Compare overlapping durations with the overall drain time instead of summing
them. A read's duration includes any time spent before shutdown began.

Long-lived browser SSE readers observe the existing shutdown request and
close subscriptions through their normal cleanup. The worker, archive and
recorder drains and Uvicorn's 30-second grace limit remain intact.
Post-start integrity hashing runs inside the first recording observation
interval. Both ten-second minimum intervals and all three samples are required.

Linux runs four isolated offline workers. Each of three Windows runners uses
four workers, keeping each file together. The plugin assigns every collected
file to exactly one group, longest estimated work first, with a reserve for
Windows script checks. New files receive a default weight. The local full
suite uses the same ordering without partitioning. Update the estimates in
`backend/windows-durations.json` from recent Windows JUnit file totals when
job times drift. Cached uv downloads speed up fresh Windows test installs
and pip checks the resulting environment. Production still uses its own
verified dependencies. PostgreSQL safety acceptance remains serial.
Manual-order and trade-history tests copy a closed, empty schema into a fresh
SQLite file for each test. Accounts, caches, real transactions, disk persistence
and observer connections remain isolated. The import expiration race uses a
test clock one microsecond before and after expiry, advancing only once the
first confirmation owns its claim. Threads, SQL updates and timeouts are real.

## Benchmarking

See the [December 16 baseline and isolated comparisons](audits/2026-12-16/release-performance.md).
The command `backend/.venv/Scripts/python scripts/benchmark-display-drain.py`
compares four idle SSE viewers on a disposable loopback fixture with identical
grace periods. It never launches the application or trading worker.

```powershell
backend/.venv/Scripts/python scripts/benchmark-backend-tests.py --workers 2 4 --repeat 2 --output tmp/windows-benchmark
```

Each complete suite runs separately on the same machine. The second round
reverses worker-count order. The runner rejects failures, source drift, different
test identities/outcomes, or different passed-subtest counts; it retains logs,
JUnit reports and timings. An unsuccessful run never claims a speedup.

The manually dispatched `Benchmark Windows tests` GitHub workflow repeats this
on a hosted Windows runner with CI's Python version. Its timing is separate from
the local measurements in the [November 10 report](audits/2026-11-10/release-speed.md).
