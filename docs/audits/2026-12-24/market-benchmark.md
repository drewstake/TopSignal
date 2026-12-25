# Market path benchmark · 2026-12-25

## Reproduction

Use the locked backend and front-end dependencies, root Playwright and installed Chromium. Run from the checkout root with application code at `a2c5a7b` for the reference. For that checkout copy the two current harness files into `scripts`. On the updated checkout choose a variant below. No broker, account, stored market data, user browser profile or development server is required.

```powershell
$python = 'backend/.venv/Scripts/python.exe'
& $python -B scripts/benchmark-market.py tmp/before.json
& $python -B scripts/benchmark-market.py tmp/repeat.json --compare tmp/before.json
```

Add `--host-clock tmp/release-host.json` to measure clock skew using the pinned host connection. Only this optional probe connects outside loopback. It sends sixteen timestamp requests and keeps the shortest round trip, with half the RTT plus 17 ms for timestamp precision as the uncertainty allowance. The reference measured host minus viewing PC at +207.3 ±34.9 ms and +204.4 ±33.7 ms. Do not subtract unsynchronized wall clocks for latency.

## Measurement boundary

Each synthetic input has 4,371 events with ordinary activity, a 1,250/s open, 9,300/s news burst, a reconnect and a slower period. A deterministic stall blocks Chromium's main thread for 35 ms. The two desks share that thread. Every run exercises one desk, two desks and two desks with a history outage. A stubbed transport counts a 401 retry and repeated 429s while simulated exit checks run every 100 ms. All successful runs require 82 protective/reconciliation calls and a net 256 cents after fees. The independent fixture recorder writes ordered raw data to temporary FULL-synchronous SQLite and compares every row after reopening. No production stores are opened.

Python uses a monotonic performance counter. Chromium synchronizes its performance clock over 12 loopback exchanges per desk. Reported paint latency ends at the second animation frame after a DOM update on the 200 ms cadence. This bounds the paint opportunity, without measuring physical scanout. The production Python book, SSE encoding, browser parser, ladder and depth sampling run over an isolated WebSocket carrier. Network middleware, real broker latency, live chart GPU load and production recorder throughput need separate host measurements. CPU is Python process time as a percentage of one core. Memory is peak Python RSS and sampled Chromium heap. Disk timings include the durable insert and commit.

The [reference](market-before.json) and [repeat](market-repeat.json) contain the input digest, hardware, browser version, distributions and parity evidence. Two desks produced 8,742 messages, 24 discovery calls and 24 identical chain detail builds. The reference and repeat had p95 queue ages of 1.28 and 1.18 ms. Their p95 receipt-to-paint times were 213.7 and 210.5 ms. Cadence dominates this fixture. Worker p99 drift stayed below 5 ms in the two healthy dual-desk runs.

Both runs had zero book or recording losses. The comparison checks every sequence, book levels at 128-event checkpoints and at completion, raw recording contents, required provider requests including payloads, net accounting and overlay outputs. Negative controls changing each of these five digests or values were rejected. Keep per-run working files under ignored `tmp/`. Only aggregate results and synthetic hashes belong in Git.

## Item 15 comparisons

Choose each row using `--experiment` on the updated checkout. The first two files predate the optimizations. Each subsequent run uses the same versioned fixture. The table covers two workspaces in normal operation except for the history column, which shows actual attempts during simulated 429s, including the initial authentication retry. Each link also includes the single-desk and failure runs.

```powershell
$python = 'backend/.venv/Scripts/python.exe'
foreach ($variant in 'budget','discovery','batch','overlay','detail','revision','combined') {
  & $python -B scripts/benchmark-market.py "tmp/$variant.json" --compare docs/audits/2026-12-24/market-before.json --experiment $variant
  if ($LASTEXITCODE) { throw "Parity failed for $variant" }
}
```

| Variant | Searches | History in outage | Writes | Detail builds | Option bytes | Renders / samples | Queue p95 ms | Paint p95 ms | CPU % |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| [before](market-before.json) | 24 | 25 | 8,742 | 24 | 2,093,424 | 40/40 | 1.28 | 213.7 | 28.6 |
| [repeat](market-repeat.json) | 24 | 25 | 8,742 | 24 | 2,093,424 | 40/40 | 1.18 | 210.5 | 24.4 |
| [budget](market-budget.json) | 24 | 5 | 8,742 | 24 | 2,093,424 | 40/40 | 1.43 | 206.5 | 29.0 |
| [discovery](market-discovery.json) | 1 | 25 | 8,742 | 24 | 2,093,424 | 40/40 | 1.31 | 201.7 | 26.3 |
| [batch](market-batch.json) | 24 | 25 | 2,042 | 24 | 2,093,424 | 40/40 | 2.26 | 218.4 | 17.9 |
| [overlay](market-overlay.json) | 24 | 25 | 8,742 | 0 | 480,240 | 40/40 | 1.27 | 205.8 | 32.0 |
| [detail](market-detail.json) | 24 | 25 | 8,742 | 2 | 177,386 | 40/40 | 1.26 | 208.6 | 25.9 |
| [revision](market-revision.json) | 24 | 25 | 8,742 | 24 | 2,093,424 | 40/40 | 1.98 | 212.7 | 30.1 |
| [combined](market-combined.json) | 1 | 4 | 2,024 | 1 | 110,089 | 38/40 | 2.29 | 204.3 | 18.7 |

- The API process shares per-provider-identity accounting across clients and threads. Its authenticated system health report exposes aggregate route, consumer, start, retry, deferral and limit counts. Independent processes have separate counters. Background requests yield at 60% of the audited history and general limits. Chart and interactive reads yield at 80%. Required requests retain their existing broker checks and deadlines. There is no sleeping inside the admission lock. In the limit test the protected requests still reached the transport. The shorter cooldown run sent four history attempts, versus five in the standalone budget run. Timing near a cooldown boundary can change the count.
- Only chart discovery can read cached active contracts. The 128-entry cache expires after 60 seconds or a trading-day change, and separates credentials, live mode and root. Fresh roll checks supersede chart results. Ambiguous, failed and empty results invalidate the entry. Direct execution and repair lookups remain fresh.
- The stream retains individual SSE events and groups up to 96 into one write. An empty queue can wait 8 ms after its first delta. A snapshot or state change ends the group. The two-desk workload saved 77% of writes with roughly 1 ms added p95 queue age. The combined run reduced CPU use and repeated work. Paint latency varies between runs and remains above 150 ms at the 200 ms presentation cadence.
- Compact overlays preserve neighboring strike prices and delivery identities. Detailed chains follow panel visibility. A matching publication avoids rebuilding the series. In the combined run the first workspace requested an overlay and the second requested full detail. The hidden path saved payload bytes even though its standalone CPU measurement was noisy.
- Revision checks avoid sorting or publishing unchanged books and preserve staleness, one-frame deltas and independent resting-depth updates. The isolated trial skipped one single-desk render and no two-desk renders. The combined trial skipped two of 40 dual-desk samples. This small saving does not establish a frame-rate improvement.
- Every run passed the five parity checks, including the failing optional provider. With worker deadline drift and loop lag in the measured range there was no evidence here to justify executor isolation. No execution book, indicator, database durability or trading policy was replaced.
