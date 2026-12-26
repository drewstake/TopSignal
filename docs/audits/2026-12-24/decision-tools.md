# Read-only decision tools

## 16 · Execution review

In **Trades** or the **Trades** view of **Recorders**, find the last closing
fill and select **Review path → Reconstruct trade**. The periodic position
samples and the reconstruction use separate evidence. If no periodic samples
matched, you can still request a reconstruction.
A round trip includes scale-ins and intermediate exits. Earlier partial closes,
reversals, unscoped imports and tied opposite-side timestamps are ambiguous.
The query uses up to 1,000 broker legs in 24 hours on the same authenticated
account and delivery. It compares the scoped execution IDs, times, orders,
prices, quantities, realized amounts and costs with the independent fill log.
Net is the broker gross less each leg's fees and commissions once. Missing
components or disagreement with gross reconstructed from fills withhold net.

The reader verifies the sealed ProjectX segment receipts and both checksums.
It checks the same owner and exact delivery on the recorder's non-live data
subscription, including the two seconds following the final fill for late
prints. A quote must have reached the recorder by fill time and be no more
than two seconds old. Location is the fill relative to that bid and ask.
The dollar extremes mark open quantity plus realized cash at fills and
intervening trade prints in provider time, before costs. A simultaneous
print cannot establish whether the exposure had changed.

The reader allows one scan at a time with a 12-second budget checked between
segments and 192 MiB of decompressed input. Limits, receipt silence over
five seconds, boundaries, missing quotes or prints, unverified costs and
recording conflicts exclude a result. Partial extremes describe observed
prices only. Continuous receipt does not prove exchange completeness.
Means use the last 100 distinct reviews retained in the current view,
filtered to the current account and delivery. The two pages keep separate
histories. A recheck replaces the earlier result, even when the new result
no longer qualifies. Closing the page clears the sample. There is no
strategy or order input and no new data store.

## 17 · Terminal

Use the account picker in the decision strip. A flat reading applies to
the displayed delivery. The count elsewhere flags other open positions.
The recorder supplies position, average and marked open P&L. A separate
read-only observation supplies remaining daily loss room, labeled by its
actual account or TopBot scope. A stopped guard stays labeled stopped.
Missing observations, failed reconciliation and samples aged five seconds
or more withhold values. Switching accounts clears the previous scope.
The strip never polls the broker, changes a limit or starts a bot.

The bar clock uses the chart interval and scheduled futures close. An
approximation sign identifies unmeasured or uncertain clock alignment.
The calendar uses existing observations only. A timed release needs a
fresh successful source covering the scheduled instant. Untimed dates
are listed separately. Missing calendar coverage says nothing about risk.

Open **Profiles & alerts** on a single chart. Overnight starts at 18:00 ET.
Regular hours run from 09:30 through the earlier of 16:00 and a scheduled
futures close. Choose a minute in the session for anchored VWAP. The MNQ
heatmap store supplies untruncated provider-time minutes on the exact
delivery. Each new sealed chunk carries a separate `provider-minute-v1`
aggregate. The heatmap's own receipt-time fallback stays separate.
History ends strictly before a whole-minute cutoff. The retained tape
starts at that instant. History advances after three more seconds of
sealed receipts. A later same-session print is counted in its original
minute and marks it partial. Unusable timestamps and invalid prints
leave gaps. A session with older, unverified groups uses retained tape
alone. No historical files need to be rebuilt.
Gaps, evictions and missing starts remain partial. MES has retained tape
only until independent coverage exists. No synthetic profile is made from
OHLC bars. The local crossing alert watches one fixed price, including
a named level at the time of selection. Gaps reset crossing evidence.
Leaving the single chart clears the alert.

## 18 · Conditions and opening-range protocol v1

Defined before evaluation. Use only verified ProjectX receipts on one
exact MNQ delivery. Keep January 4 through February 12, 2027 ET sealed.
Do not change collection, the registered options study or execution.

- For the selected closed minute compare median spread, ten-level depth
  on both sides combined and trailing five-second printed volume with
  the same Eastern minute in up to ten earlier completed sessions.
  Require the same feature version, all 60 observed seconds, fresh
  two-sided depth, no resets and at least three reference sessions.
  Percentile is midrank. Within the minute a shock starts below half
  median depth or at twice median spread. Recovery requires two successive
  seconds at or above 80% depth and at or below median spread. Open shocks
  at the boundary are censored. Do not infer continuity over missing data.
- Compare MNQ and MES close-to-close returns over the same last completed
  five minutes only when both complete bars per delivery are fresh,
  uncached and aligned. Do not impute missing MES history.
- Exploratory hypotheses are weaker follow-through after strong signed
  volume with little response, a failed auction or apparent replenishment
  at the first five regular minutes' high or low. Freeze the range using
  receipts from 09:30–09:35 ET. Observe 15-second windows from 09:35 to
  10:00 with the preceding minute as context. Require a touch. Use the
  direction toward the level. Infer pressure from ProjectX type labels.
  Require signed flow of at least half of volume and at most one tick
  of progress for the low-response group. Failed auctions print through
  and finish back inside. Replenishment requires a trade at the level,
  falling displayed size and subsequent restoration at the same best price.
  Visible depletion beyond classified executions is an estimate, never
  an identified cancellation, hidden order or participant.
- Choose non-overlapping events before observing outcomes. Compare a
  fade with single-use prior-week non-event touches matching the same
  delivery, level side, hour, spread, prior movement, range, volume and
  initial depth bands. Use expanding completed weeks, no future training
  and the first observed marketable quote 1 s after eligibility and 60 s
  after entry. Cross both spreads, charge 0.25 point slippage per side
  and $1.22 per MNQ round trip. Stress 2 s and 0.50 point per side.
  Use [the session resampling and minimum sample rules](research-protocol.md).
  Report unmatched events and withhold comparisons under 20 validation
  sessions. Short weekly folds cannot establish deployment eligibility.
  No result authorizes a trade.

The **Profiles & alerts** window shows the recorded minute and number of
eligible prior sessions. For the location study, run the following from
`backend` with `TOPSIGNAL_STUDY_OWNER` set to the local recorder owner and
the usual cache root. Select a delivery and completed weeks. The reader
checks both the raw tape and the matching generation of sealed book totals.
It requires continuous coverage of 09:30–10:00 ET. It prints JSON to
standard output with per-session input digests, exclusions, eligible
touches, folds and comparisons. Keep private results outside Git.

```powershell
python -m tools.study_locations --contract CON.F.US.MNQ.H27 --first 2026-12-14 --last 2026-12-18
```

The example is a coverage check. A single week cannot provide prior-week
controls. Regressions use ten generated weeks for an out-of-sample comparison
and an empty archive to check withholding. These checks establish calculation
behavior only. They provide no evidence of market performance.

## Acceptance checks

The checks below passed in order with controlled inputs. The
[production preview](../../../scripts/preview-release.cjs) also exercised
both review dialogs, the Terminal account switch and the session display.

| Item | What the checks established |
|---|---|
| 16 | The [broker and recording fixtures](../../../backend/tests/test_trade_progress_routes.py) reconciled a scaled exit, including costs. A partial close, overlapping captures, a delivery change, a print gap and a late quote could not qualify. The [comparison test](../../../frontend/src/pages/trades/ExecutionPath.test.ts) excluded incomplete and superseded paths. |
| 17 | The [snapshot tests](../../../backend/tests/test_terminal_decision.py) checked scope, expiry and untimed calendar dates. The [session tests](../../../frontend/src/pages/terminal/sessionReferences.test.ts) counted the handoff once, flagged partial coverage and suppressed crossings across gaps. |
| 18 | The [conditions tests](../../../backend/tests/test_trading_conditions.py) excluded bad seconds and censored unresolved shocks. The [paired return tests](../../../frontend/src/pages/terminal/pairedReturns.test.ts) required fresh aligned bars. The [study tests](../../../backend/tests/test_location_study.py) checked prior controls, execution delays, the session minimum and rejection of reserved dates before reading data. |
