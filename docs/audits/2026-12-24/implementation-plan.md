# TopSignal implementation plan from the December 24 audits

**Planning only · Checked December 25, 2026 · No implementation or deployment**

Start with two ways an exit can act on the wrong position. Exposure can change
between reads in a single pass, or an old exit can regain authority after
verified flatness. Fix emergency flattening before exposing it in the routed UI.
Check recovery and recording evidence alongside that work. Then repair the
market data used by TopBot and Terminal before adding trading tools.

## What changed on main

Both [AI 1](engineering-and-product-audit.md) and [AI 2](independent-engineering-and-product-audit.md)
reviewed `0bbc45c81c45a4759060498fa7baeee8d4130bd0`. Local and GitHub `main`
matched at [`66b39241be028f612cdea0edc65ce1987e242943`](https://github.com/drewstake/TopSignal/commit/66b39241be028f612cdea0edc65ce1987e242943).
The [single intervening commit](https://github.com/drewstake/TopSignal/compare/0bbc45c81c45a4759060498fa7baeee8d4130bd0...66b39241be028f612cdea0edc65ce1987e242943)
changes ten files. Status below reflects source and regression coverage on that
commit. Deployment, production frequency and current host health are unverified.

| Status | Audit item | Evidence on main and remaining scope |
|---|---|---|
| Fixed for the reported dates | AI 1 #16, part of AI 2 F15 | [market.ts](../../../frontend/src/pages/terminal/market.ts#L295) looks back one additional session when the initial request has no prior bars. [Tests](../../../frontend/src/pages/terminal/terminal.test.ts#L98) cover the December 27 and January 3 reopenings. Keep them. General calendar parity and incomplete prior sessions remain in item 10. |
| Fixed for published Terminal levels | AI 1 #17 | [terminal_options.py](../../../backend/app/services/terminal_options.py#L52) flags expired summaries and reprices remaining expirations where possible. [options.ts](../../../frontend/src/pages/terminal/options.ts#L204) excludes expired projections from the shared level list while retaining the closed record. [Backend tests](../../../backend/tests/test_qqq_levels.py#L81) cover close, mixed filters and restart. |
| Fixed for chart labels | AI 1 #17, part of AI 2 F22 | Closed QQQ and non-live native NQ levels carry date or state information, including [narrow badges](../../../frontend/src/pages/terminal/Chart.test.tsx#L264). The [chain date tests](../../../frontend/src/pages/terminal/terminal.test.ts#L216) cover both sources. Matching exposure horizons and age of inputs remain in item 12. |
| Still open | AI 2 F17 | [Chart.tsx](../../../frontend/src/pages/terminal/Chart.tsx#L202) and [OptionsPanel.tsx](../../../frontend/src/pages/terminal/OptionsPanel.tsx#L251) can reuse a saved `:strike:` object after its publication disappears. Expiring the normal level list does not clear that selection. |
| Still open | Execution, book, footprint, recorder and research defects below | The intervening commit left the broker paths, book reconstruction, trade replay, independent recorder and study logic unchanged. The options change concerns Terminal display. It does not change eligibility for reclaim. |

## Order of work

Numbers indicate priority within each milestone. Each item has an acceptance
check. Keep fixes and their regressions together and separate unrelated display,
recording and execution changes into independently reviewable releases.

**Time-sensitive dependency.** Before the January 4 study window, identify
the versions of each input and eligibility rule the study will use. Apply the
holdout safeguards in item 13 from the first change that affects those inputs.

| Priority | Work | Dependency or decision |
|---|---|---|
| P0 · 1–4 | Broker authority, emergency recovery and practice eligibility | Start with a deterministic fake broker. Resolve before expanding automation. |
| P1 · 5–7 | Operational visibility, recording and recovery | Begin the evidence checks in 5 immediately. They can proceed alongside P0. |
| P1 · 8–12 | Market data, charts and strategy inputs | Independent display fixes can proceed earlier. Change execution inputs only after replay and comparison in observation mode. |
| P2 · 13–15 | Historical validity, benchmarking and performance | Capture baselines early. Preserve study versions before changing the data they consume. |
| P3 · 16–18 | Discretionary decision tools | Start each tool once its named data dependencies pass. |

## P0 · Keep broker authority tied to the intended exposure

### 1. Recheck exposure at the last read before an ordinary close

**Independent review finding · High change risk.** The [exit manager](../../../backend/app/services/topbot_time_exit.py#L281)
checks direction and size. The [close helper](../../../backend/app/services/bot_service.py#L13279)
reads again but closes any nonzero quantity for that account and delivery.
In the isolated review, a validated long 1 followed by short 1 or long 2 still
requested a mock close. This can occur within one pass, before any verified-flat
state exists.

- Carry account, exact delivery, entry identity, expected direction and attributable remaining quantity into the helper. Review both callers, including `bot_service.py:1861`.
- Compare the latest exposure against the authorized entry and fills. Reconcile partial fills. On conflicting or unprovable ownership, block unrelated closes and cancellations, preserve protection and surface a critical reconciliation state.
- Keep the final account, emergency-latch and worker-lease checks. A second read cannot guarantee atomicity between the read and the provider action. Reconcile the result and never blindly retry an ambiguous mutation.

**Acceptance.** Extend [test_topbot_time_exit.py](../../../backend/tests/test_topbot_time_exit.py)
with long 1 → short 1, long 1 → long 2, long 1 → flat, flat → new position,
same-sized replacement, attributable partial fill and unrelated residual orders.
Assert exact broker calls, including zero unauthorized calls, and retain a
successful unchanged-position control. Repeat with ownership lost at dispatch.

### 2. Make verified flatness irreversible for that exit obligation

**AI 2 F02 · High change risk.** In [topbot_time_exit.py](../../../backend/app/services/topbot_time_exit.py#L358),
missing fills in [finalize](../../../backend/app/services/topbot_runner.py#L306)
can return a verified-flat runner to the pending management queue. A later
same-contract position or order can then be affected by the old obligation.

- Persist broker management completion separately from fill accounting. After verified flatness, allow only read-only fill reconciliation for that obligation, including after an exception, restart or lease handoff.
- Separate “blocks a new entry” from “may mutate the broker.” Audit `WorkerExitScan`, [worker dispatch](../../../backend/app/bot_worker.py#L550), all `pending_exits` consumers, manual tests, rollover, config deletion and operator status. Preserve existing entry blocks while evidence is unresolved.
- Define recovery for legacy pending rows with verified-flat evidence and crashes around commit. Route ambiguous legacy state to explicit review. Do not infer success from missing data.

**Acceptance.** Verify flat, withhold fills, restart, introduce a new same-contract
position and order, then deliver late or duplicate fills. The old obligation must
issue **zero further broker mutations** and finalize accounting at most once.
Demonstrate that a genuinely unclosed position still receives authorized management.

### 3. Repair emergency flattening, then make it reachable

**AI 1 #7, #26 · AI 2 F01, F03 · High change risk.** The
[account-wide path](../../../backend/app/services/bot_service.py#L13350) can remove
protection and fail before closing. The [runbook](../../windows-24x7-operations.md#L585)
references a control in the unused workspace.

Correct the runbook first so operators know which actions are available while
the repair is underway. Stopping new entries leaves an existing position open.

1. Model the operation per delivery under one durable account emergency intent. Distinguish exposure-increasing, protective, linked and unknown orders. Verify provider semantics for linked orders, partial fills and racing cancellations before selecting mutation order.
2. Preserve verified protection while exposure remains. Re-read after material transitions and ambiguous replies. Report residual exposure, missing protection and unknowns explicitly. Require verified zero positions **and** zero working orders before success.
3. Test contention before intent insertion and after intent commit separately. Preserve the [shared account lock](../../../backend/app/services/bot_service.py#L2154) or prove equivalent serialization. Make abandoned pre-call work recoverable without enabling concurrent owners. Retain durable audit evidence through failures.
4. Only after the failure matrix passes, add a separately confirmed account-wide action to [BotPage](../../../frontend/src/pages/bot/BotPage.tsx). Show exact scope, progress and unresolved results. Keep “Stop new entries” distinct. Update the runbook and test the actual routed page.

**Acceptance.** Extend [execution safety](../../../backend/tests/test_bot_execution_safety.py#L3897)
and [route tests](../../../backend/tests/test_bot_emergency_flatten_route.py).
Inject a successful stop cancellation followed by a failed unrelated cancellation,
read timeouts, partial closes, fills during cleanup, lost acknowledgements, audit
failure, duplicate clicks and lease loss. Add a PostgreSQL contention test past
the five-second lock timeout. Verify no false success or duplicated mutation.

### 4. Require positive practice eligibility for new exposure

**AI 1 #10, #26 · Account classification still needs verification.** Check
provider classification, permitted host use and copy relationships through an
authorized review before relying on any account for automation. The reviewed
code does not establish how any particular XFA is classified.

Enforce an owner-scoped, explicit practice-account allowlist alongside fresh
provider eligibility on start, restart, auto-resume and final entry dispatch.
Keep the existing default disarm behavior and the [opt-in recovery checks](../../../backend/app/bot_worker.py#L1953).
Review authorized reductions separately so an entry restriction cannot strand
an existing obligation. Retain broker, ownership, lease and audit safeguards.

**Acceptance.** Cover approved practice, simulated funded, live, unknown,
stale, reassigned and copy-linked fixtures. Deny unapproved entries at every
boundary and verify authorized protection remains available.

## P1 · Protect availability and recording

### 5. Establish recovery evidence, failure alerts and release visibility

**AI 1 #8–12, #24 · AI 2 F35.** Start with a lightweight inventory of dated
receipts, last successful writes, remaining capacity and observed growth.
The [November maintenance receipt](../2026-11-13/storage-maintenance.md#L61)
distinguishes a full-cache restore from focused backups. Neither proves current
recoverability. Treat missing evidence as unknown.

- Track PostgreSQL, protected configuration and authentication, raw depth, trade progress, options, worker evidence, Databento sources and preserved Journal archives separately. Record generation, scope, verification and last isolated restore. Preserve existing material and capacity reserves.
- Alert independently of the API and viewing PC on missing host heartbeat, stalled recorder, unhealthy worker, unresolved exposure, archive pressure and failed backups. Distinguish transport activity from valid data. Deduplicate incidents and report recovery.
- Review scheduling for **full** releases. Local receipts showed 29 of 55 activation attempts starting in regular hours and 676 seconds of viewing-path API unavailability on December 23. Propose staging during active trading and widening flatness checks to monitored accounts outside the bot scope. Keep dashboard eligibility and every existing gate intact.

**Acceptance.** Demonstrate an alert and recovery with the viewer offline,
simulate a full release during a manual position, and verify a representative
session plus execution records in an isolated restore. Follow the
[archive procedure](../../topbot-market-archive.md#L338) before any catch-up or
schedule change. Escalate missing recovery coverage or imminent exhaustion immediately.

### 6. Keep optional work and storage failures out of critical capture

**AI 1 #12, #22–24 · AI 2 F26–F27.** Split into three independently tested changes.

| Change | Acceptance check |
|---|---|
| Protect [raw depth intake](../../../backend/tools/record_market_depth.py#L298) from slow contract lookup, optional totals and derivation errors. Preserve raw order, checksums, bounded memory, explicit gaps and verified rollover. | Delay and fail discovery, inject a totals exception and stall disk writes. Keep valid capture on the verified delivery where safe. Mark uncertain roll coverage and actual loss. Never silently cross deliveries. |
| Give [trade-progress lifecycle events](../../../backend/app/services/trade_progress_recorder.py#L154) separate capacity and durable ordering. Coalesce expendable quote work first. Drain critical events on shutdown. | Saturate the 20,000-event queue with quotes around an order, fill, cancellation and close. Reconcile event IDs and position history after recovery. Make any unrecoverable interval explicit. |
| Isolate Webull tape and Public chain archive failures. Show last successful data separately from polling status. Bound depth-index markers and session-flow caches and fall back to uncached reads where possible. | Force tiny page limits, failed commits, a ping-only feed and recovery. Check health transitions, bounded reconnects and continued eligible reads. Preserve archive-dependent strategy gates. Existing point-cache eviction must still work. |

### 7. Bound deadline delays and shutdown work

**AI 1 #25–27 · AI 2 F03, F30.** Refresh injectable UTC time at each
[exit evaluation](../../../backend/app/bot_worker.py#L550) and after blocking
preflight work. Use monotonic durations for queue, lock, provider and verification
time. Stop admitting new entries first during shutdown. Coordinate protective
obligations and critical writer drains under the supervisor deadline. Separate
frontend recovery from API restarts where safe.

**Acceptance.** Delay the first of two due exits and verify the second sees real
elapsed time. Block auxiliary joins beyond the current 45-second stop budget,
lose a heartbeat and terminate the static server separately. Prove ownership
remains exclusive, no unauthorized entry occurs, and recovery retains unfinished work.

## P1 · Repair data before relying on signals

### 8. Keep live, subscriber and replay books consistent

**AI 1 #13, #20 · AI 2 F04, F09–F11.** Fix mutation detection in
[live depth](../../../backend/app/services/projectx_order_book.py#L120) and
[recorded reconstruction](../../../backend/tools/depth_book.py#L100). Publish
every externally visible change, including removals when a best quote moves.
Label incomplete, rebuilding, stale, one-sided and crossed books. Distinguish
cached liquidity and show the depth used for imbalance.

**Acceptance.** Replay best bid 100 → previously observed 99 and equal-timestamp
size 10 → 8 → 10. Compare book and subscriber state after every event, including
resets, retransmissions and overflow. Mark ambiguous sequences explicitly.
Replay two bids, one ask and a 31-second-old best quote with fresh deeper
updates. Compare stricter eligibility in shadow mode against the
[current observed-depth rule](../../topbot-contrarian.md). Version any change to trading behavior.

### 9. Make footprint resubscription idempotent and account for tape loss

**AI 1 #2, #15 · AI 2 F12–F14.** Fix [tape replay](../../../frontend/src/pages/terminal/market.ts#L125)
against the [20,000-ID footprint limit](../../../frontend/src/pages/bot/footprint.ts#L6).
Use an explicit replay boundary or rebuild from a consistent snapshot. Preserve
coverage through reconnects. Separately test bounded trade batching under burst
load, gap intervals, unknown direction and historical heatmap occupancy.

**Acceptance.** Reattach the same book repeatedly at 19,999, 20,000, 20,001,
60,000 and 62,001 prints. Verify totals by side, price and candle against unique
retained evidence. The 20,001 case must stay at 20,001. Account for every
received or dropped event on overflow. Subtract only repaired gap intervals.
For observed delta D and unknown volume U, show the range D ± U separately
from unbounded uncertainty due to missing prints.

### 10. Enforce exact delivery, truthful bars and complete sessions

**AI 1 #1, #16, #18, #20–21 · AI 2 F05–F08, F15–F16.** Split into this order.

1. Separate explicit contract requests from active-symbol discovery in the
   [API](../../../backend/app/main.py#L2577) and [chart](../../../frontend/src/pages/bot/BotSignalChart.tsx#L4043).
   Never prune valid closed history on an incomplete, capped or empty refresh without proof of coverage.
2. Aggregate observed trades before display throttling. Track first trade, extremes, last, volume, event time, revision and gaps. Distinguish provider refresh, cache fallback and provisional data. Let authoritative corrections supersede erroneous extremes.
3. Use a common market clock with uncertainty, a versioned calendar and explicit session coverage. Give forming bars a freshness budget. Distinguish session and regular-hours VWAP from viewport and timeframe approximations.

**Acceptance.** Reject M27 bars on H27. Keep prior history after empty, truncated
or failed reads. Replay 100 prior close → 105 first trade, a sub-250 ms sweep,
late prints and a boundary correction. Check the 09:30:01 partial at 09:34:41.
Test clock skew, missing closing buckets, half-days, historical exceptions and
the existing holiday tests across 1m, 5m and 15m views.

### 11. Bind option selections and signals to defensible inputs

**AI 1 #4, #17 · AI 2 F17, F19–F22.** First fix the copied-strike fallback
identified above. Resolve selections against each publication using underlying,
delivery, scope, expiry and strike. Clear or visibly retire unavailable selections.
Separately evaluate near-spot coverage by side, missing dominant strikes, rank
stability, synchronized mapping residuals and frozen setup prices. Keep display
publication and committed reclaim eligibility separate.

**Acceptance.** Select a strike, change the basis, remove it, expire it, lose the
feed and roll the contract. No old price may remain apparently current. Remove
the leading call and reduce coverage to two usable contracts out of 162. Show
degraded coverage and withhold unreliable ranks from proposed eligibility.
Compare mapping uncertainty to the two-to-five-point setup band before choosing
thresholds. Preserve original publications and the sealed study in item 13.

### 12. Align breadth, options and confirmation measurements

**AI 1 #3, #5–6, #20 · AI 2 F21–F23.** Align stock ranges to the last valid MNQ
observation before a break. Report sample age, valid names and underlying market.
Compare fixed expirations or matched contracts for NDX. Distinguish individual
prints, snapshot-inferred premium, cash VIX, options IV and modeled positioning.
Demote uncalibrated reaction and overlap indicators pending placebo results.

**Acceptance.** Repeat an eight-stock lockstep breakout with delayed MNQ and
missing observations. Expect agreement or unavailable status. Rotate a frozen
chain without manufacturing a matched-universe change. Compare a 100-contract
volume jump against actual tick evidence and test shifted wall locations.

## P2 · Establish reproducible evidence and tune measured bottlenecks

The [research record](research-protocol.md) fixes the study boundaries and the
[market benchmark](market-benchmark.md) records the baseline, comparisons and
limits of these measurements.

### 13. Correct historical timing and preserve the holdout

**AI 1 #28, §§7–8 · AI 2 F25, F31–F34, §16.** Version changed features and
retain original inputs. Separate viewer removal from genuine research interruption.
Record event, receipt, calculation, publication, commit and consumer eligibility
times as applicable. Use the relevant availability time in each replay.

**Acceptance.** Closing the last viewer must preserve continuous research when
the feed remains healthy. A real disconnect must invalidate coverage. A new
thin-depth episode starts at zero. An entirely absent five-minute bucket is
classified explicitly without inferring an outage. A late headline cannot be
“known” before receipt. Show scanner warm-up and feed scope. Add session-level
intervals and effective sample counts to the imbalance report.

Keep **January 4 through February 12, 2027 ET** sealed under the existing
[options study protocol](../../../backend/tools/options_study.py#L185). Before
changing a wall definition or recording format, preserve the registered version
or run the new version separately. Log hypotheses, variants, costs and pass
criteria before evaluation. Use walk-forward development, non-overlapping
windows, matched placebos, executable prices, fees, slippage, delayed fills and
whole-session resampling. A change to a display alone must not rewrite study history.

### 14. Build the benchmark before selecting optimizations

**AI 1 §6 · AI 2 §§10.1–10.3.** Capture a baseline before changing each relevant
path. Use a deterministic fixture with ordinary trading, open/news bursts,
reconnects, a slow consumer and one or two workspaces. Include background
history, recording and simulated exit checks. Keep private data outside Git.

**Acceptance.** Produce repeatable before/after results with input version,
hardware, p50/p95/p99 and worst queue age, receipt-to-paint latency, loop lag,
worker deadline drift, commit latency, provider requests, CPU, memory and losses.
Use monotonic timing within processes and quantify cross-machine clock error.
Reject any speedup that changes required broker calls, book parity, accounting
or recording integrity.

### 15. Reduce contention in measured order

**AI 1 #27, P1–P8 · AI 2 F24, F28–F29, F36.** Start with request accounting
across consumers, including retries. Reserve capacity for authorized protection
and reconciliation. Test bounded contract discovery caching with roll invalidation,
ordered depth batches, compact overlay reads, visible-only chain detail and
revision-based rendering. Consider executor isolation if the benchmark shows
worker contention. Extract duplicate book and indicator code only behind parity tests.

**Acceptance.** Under a simulated rate limit, optional work yields first.
Unchanged publications avoid repeated detail work. Compare each optimization
separately against item 14, including behavior when optional services fail.

## P3 · Build tools on verified data

See [decision tools and the opening-range study protocol](decision-tools.md)
for usage, coverage limits and validation scope.

| Order | Product and dependencies | First useful release and pass condition |
|---|---|---|
| 16 | **Personal execution review** · AI 1 §8, AI 2 §14.9 · 6, 8, 10, 13 | Reconstruct individual trades against the exact recorded delivery. Show fills, fees, spread, location, adverse and favorable excursion and coverage. Reconcile broker quantities and net P&L, flag gaps or ambiguous attribution, and exclude incomplete paths from aggregate comparisons. |
| 17 | **Decision strip and session references** · AI 1 #19, §8, AI 2 F14–F15 · 4, 6, 9, 10 | Show account-scoped position, average, P&L, loss room, bar clock and next verified event. Mark stale account data unavailable and keep date-only events untimed. Add regular and overnight profiles, anchored VWAP and level alerts. Verify account switching, partial coverage and an overlap-free historical/live handoff. |
| 18 | **Trading conditions and location studies** · AI 1 §8, AI 2 §14 · 8–14 | Start with time-of-day spread, depth and volume percentiles plus liquidity recovery after shocks. Then test aggressive volume versus response, failed auctions and replenishment at named levels. Add synchronized MNQ/MES returns only with matching coverage. Compare out of sample against matched controls. Keep inferred groups and cancellation estimates clearly labeled. |

## Boundaries for future implementation

- **Start with a regression.** Reproduce item 1 with a fake broker and an unchanged-position control. Reuse the fixture for items 2 and 3. Keep a regression with every fix and review execution changes independently.
- **Evidence first.** Treat undocumented ProjectX sequence and type-5 volume behavior as hypotheses. Verify reset, gateway and delivery boundaries before using them for deduplication or session totals. Do not merge conflicting counts by taking the maximum, promote sentinel timestamps to fresh depth or infer order identity from aggregate size.
- **Preserve authority and storage.** Local PostgreSQL on peteamdpc remains the sole execution authority. Preserve cloud fences, protected stores, archives and independent capture. Keep API and recorder priority 4 and optional work lower. Follow the [storage policy](../../supabase-storage-policy.md) and [recovery procedure](../../supabase-retirement.md). No automatic purge, schedule enablement, recording durability reduction or new data purchase is part of this plan.
- **Release one reviewed scope at a time.** Follow [AGENTS.md](../../../AGENTS.md) and the [release runbook](../../releasing.md). For display changes, run focused tests and `npm run preview:release`, then inspect affected screenshots. Let `ship` select the lane. Preserve broker and research gates, never auto-approve gaps or rearm trading, and verify the served page and eventual CI outcome. Stop on a failed safety check and preserve unresolved obligations through recovery.
