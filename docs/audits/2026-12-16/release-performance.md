# Release performance baseline and validation

The measurement cutoff was 7e454bb on December 16 Eastern time. These numbers
predate the rollout. Use the new commit's timing receipt for production results.

## Production baseline

Of 75 SHA-named local timing files, 61 had both a verified timestamp and a
route. All 61 used full activation. Comparing each recorded backend with its
candidate via Git gave 25 frontend-only changes, including three CSS-only.
The classifier replay used both recorded serving revisions. The new policy
would have selected the dashboard for 937f6a6, 3841186, ddf97f3 (all three
CSS changes) and 7e454bb (Terminal plus regression tests). The other 21
included changes outside the new grammar, such as API-facing components,
account state, existing test rewrites and structural changes. This replay
measures eligibility only. The old receipts never measured a dashboard switch.

| Metric | Median seconds | Population |
| --- | ---: | --- |
| Push through verified viewing bytes | 485.2 | Last 20 verified, including waits and retries |
| Same, single invocation and switch wait at most 20 seconds | 466.7 | 11 of those 20 |
| Frontend-only push through verification | 434.2 | All 25 |
| Later of frontend test and quality completion from CI creation | 96.0 | All 25 |
| Same frontend gate | 114.5 | Last 20 overall |
| Full CI gate | 261.0 | Last 20 overall |
| Successful validation and packaging step | 93.0 | Last 20 including resumed steps |
| Successful staging step | 88.6 | Last 20 including resumed steps |
| Residual successful CI wait | 37.9 | Last 20 including resumed steps |
| Successful guarded activation | 157.9 | Last 20 |
| Final viewing verification | 20.9 | Last 20 |
| Graceful stop | 40.1 | 20 latest host activation logs |

The CI gate overlaps host inspection, local testing/build and staging. Tests,
lint, scripts, audits and build already ran in a bounded pool. The full bundle
and isolated release-owned dependencies are validated even if CI finishes
early. Preflight, shutdown, the second broker read, integrity checks, security
validation, checked migrations, API startup and worker readiness are ordered.
The 20-second recording interval used to start after another integrity scan.
Final verification checks the task and source again, then reads every asset.
These medians are neither additive nor measurements of service downtime.

In 19 of the last 20 runs a Windows test job finished last among substantive
jobs (12 bot, 7 remaining). Database migrations finished last once. Windows
compatibility and verify are aggregate gates. Median aggregate job execution
time per run was 7.03 Windows and 6.24 Linux runner-minutes, excluding queues,
without billing rounding. The new matrix adds one Windows test job, one Linux
suite and an aggregate gate. These trade additional startup and cache work for
a shorter critical path. The repository is public and uses standard runners
under [GitHub's included usage](https://docs.github.com/en/actions/concepts/billing-and-usage).
No larger runners or billing settings were selected.

In [the final baseline run](https://github.com/drewstake/TopSignal/actions/runs/49970681870)
the two Windows installs took 32 and 43 seconds and pytest took 107 and 190
seconds. The first group also had 33 seconds of Node setup, audit and scripts.
Windows timing weights use the median summed per-file JUnit time from runs
49956348025, 49963757882, 49964928483, 49969041472 and 49970681870. Files under
one second use the default. The dashboard ZIP's GitHub digest and all 43
inventory entries passed inspection. Its build ran concurrently with backend
CI, but eligibility prevented use of the artifact.

## Isolated measurements

- Four idle SSE viewers on a disposable Starlette/Uvicorn server took 30.609
  seconds to stop without cooperative drain and 1.046 with drain (96.6% less).
  Host logs showed four tasks cancelled at the 30-second limit before the
  application shutdown began. The active server must already have the drain
  code to benefit. An idle fixture cannot predict worker or process shutdown.
- On the same Windows PC with Python 3.12, fresh environments using pip and uv
  took 42.12 and 6.47 seconds respectively (84.6% less). Cache warmth was
  uncontrolled. Both passed pip check and produced identical freeze lists.
  This comparison excludes bootstrapping uv. CI uses Python 3.11.
- On unchanged 7e454bb, the old and new Windows groups ran separately on one
  PC, four workers per group. Old pytest wall times were 56.42 and 54.88
  seconds. The new groups took 28.94, 29.05 and 44.76 seconds. Excluding setup
  and scripts, the slowest group fell 20.7% and aggregate wall time fell 7.7%.
  The JUnit multiset matched across the full suite and both partitions
  (3,650 passed, 22 skipped, eight passed subtests). The observed slowest
  groups cannot be equated to deployment time.
- A stress comparison running all three groups concurrently on this one PC
  failed test_authentication_and_401_retry_share_one_budget. The loopback
  fixture saw the login and 401 request, but the 400 ms shared budget ran
  out before the second login. The test requires all three calls and retains
  its original time and outcome assertions. The focused tests and separate
  runner simulations passed. Avoid 12 concurrent workers on the viewing PC.
- Two local Vitest shards covered 155 distinct files, 686 + 636 tests and
  zero pending cases, matching the baseline 1,322. Both ran on the same PC.
  The isolated browser preview passed the four viewport checks, interaction,
  persistence, stale, disconnected and recovery scenarios.
- On a warm repeat with the same files, verification of the prior source
  manifest took 1.718 versus 0.373 seconds. Inventory of 8,734 local Python
  files took 4.169 versus 2.030 seconds. All content is still hashed afresh.

Regression fixtures cover unknown paths, mixed changes, migrations, trading
controls, API incompatibility, stale/failed CI, asset integrity, interrupted
switches, process/recorder changes, STOP ownership, rollback and rollback
refusal with exposure. No live rollback, order, manual rearm, migration,
research gap or additional production restart is needed for benchmarking.

## Findings during rollout

The [first verified full switch](https://github.com/drewstake/TopSignal/actions/runs/49976582966)
took 379.8 seconds from push. Its outgoing server still used the original
shutdown path. The 40.5-second stop coincided with 70.5 seconds of API and
73.1 seconds of worker unavailability observed through the viewer. The first
dashboard outage probe counted an HTTP 200 connecting page as available.
Later probes require the previous or candidate HTML digest.

The first dashboard publication passed CI and rolled back automatically at
the served-file gate. Windows had dropped the limited service's read grant
under an owner-only temporary folder. Staging now inherits the hardened
frontend ACL outside dist. Both the viewer and the service read every
immutable URL before the switch. A regression uses a separate reader identity
on dummy files. The Windows test also checks that no write or delete rights
were inherited.

Five hosted runs on the three-group matrix (49976124214, 49976582966,
49977435237, 49978112367 and 49978689634) measured a median 96.8 seconds
of JUnit time in test_trade_history_sync. All five completed Windows pytest,
including two runs subsequently blocked by script fixtures. Reusing the
closed empty schema reduced one local ten-test comparison from 4.71 seconds
to 3.08. Hosted results must be measured separately.

An import race failed locally before it could reach the database contention
under test. The disposable database recorded expiration 425 ms after preview
creation against a 250 ms test lifetime. Driving the service clock from the
claim event preserves the conditional update race and its original assertions.
The three cases also passed with 450 ms of injected delay before dispatch.
The production lifetime and database implementation are unchanged.
