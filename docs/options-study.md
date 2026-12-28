# Options Intelligence and the DOM study

See [Webull market context](webull-context.md) for the additional equity
snapshots and trade polling for the basket, reserved option budgets, NDX and SPX
estimates, volatility, participation and sweep research. The QQQ capture
below describes the primary subscription and archive.

This is a private, observational study. QQQ levels prefer Webull with Public as secondary. Other levels come from the separate [native NQ model](nasdaq-gex.md). Neither the trading worker nor the independent recorder reads the study. No API order permissions, routing changes, account changes, billing changes, or scheduled-task changes are needed.

## SPY and QQQ wall rejections

On MNQ and NQ, Terminal keeps QQQ walls and shows the latest qualifying SPY reclaim or rejection in the chart header. The SPY button also toggles visibility. Green indicates a reclaim from above and red a rejection from below. Either can occur at a call or put wall. The indicator uses the same observed SPY reaction as the study below. It lasts up to ten seconds after the return, subject to continuous fresh coverage. “No confirmation” means the observed window contained no current reaction. “Waiting” means coverage is incomplete. This is SPY context only and does not require a simultaneous QQQ signal.

Select the active MES delivery in Terminal for dashed red call and green put lines. The SPY toggle controls the primary 0DTE walls on MES and the confirmation indicator on Nasdaq charts. Terminal estimates each MES price by multiplying the SPY strike by the median of up to eleven recent MES/SPY midpoint ratios and rounding to a quarter point. Quotes must be within 1.5 seconds of each other and the MES spread must be at most one point. The estimate disappears if the order book, ETF quote or wall is stale. The chart uses the selected contract's existing ProjectX order book. The study uses actual ETF prices and continues with the layer off or the browser closed.

This forward study starts with the first observed SPY session after activation. It never supplies a signal to trading. The production collector uses the recorder owner, even with no open browser or armed account. Setup comparisons require the worker's existing observation history.

Webull's [stock depth endpoint](https://developer.webull.com/apis/docs/reference/quotes/) supplies SPY best quotes at up to 120 requests per minute with a separate endpoint budget. Public supplies the same-day SPY chain on a ten-second cadence with bounded recovery through the existing authenticated account pacer. SPY yields to queued QQQ requests. A provider throttle still applies to the whole Public account. No additional subscription, login or order path is installed.

Use the top same-day call and put by gamma times open interest, with the same strike tie rules as QQQ. SPY requires fresh positive-sided quotes within 15 seconds and valid gamma and OI for at least 90% of the listed strikes within 1% of spot on each side, with at least five strikes per side. Far strikes with missing data are excluded. Levels expire 30 seconds after the oldest included quote. No wall is attached to an earlier receipt. Both ETFs use observed midpoints, with a five-cent maximum spread and two-second quote-age limit.

At each eligible MNQ confirmation, read only the preceding 30 seconds of ETF receipts. For a short, the midpoint must come from below, touch or cross the wall, then fall at least five cents below it. Reverse this for a long. Require the same primary wall throughout the reaction and a return within the final ten seconds before confirmation. QQQ must match the setup strike and option type. SPY can react at either primary wall. A change of capture, invalid sample or gap over three seconds interrupts the sequence. Without a fresh observed reaction, incomplete coverage is unknown. The report separates both, QQQ only, SPY only, neither and unknown. This definition is a research assumption.

From the deployed backend, query up to 92 calendar days using the scoped practice account and configuration.

```powershell
.\.venv\Scripts\python.exe -B tools/spy_wall_report.py --account $account --config $config --start 2026-12-21 --end 2026-12-31
```

Compare win fraction and mean net dollars per scored signal between both and QQQ only. A missing difference means at least one group has no completed outcomes. Current uses first confirmations. Directional adds the first opposite-direction confirmation per strike and option type each Eastern day, including after an expired signal. Both exclude observations suppressed during the 126-second wait. Only completed one-MNQ sampled simulations count toward outcomes. Hypothetical trades can overlap and omit broker and final execution checks. Avoid summing them as portfolio P&L. Check sample sizes, missing observations and session coverage before drawing conclusions.

Inspect `spy-walls-v1/<owner-hash>/status.json` under the private market cache and check that both tables in `study.sqlite3` advance during regular equity hours. The archive contains compact wall pairs, coverage and quote receipts. Budget roughly 4–8 MiB per full session. SQLite stops growing at 2 GiB and capture pauses below 10 GiB free. No automatic deletion. Verify full-cache backup coverage separately.

## Data review on December 16, 2026

At 10:59 ET on peteamdpc, the existing archive had 216 publications beginning at 10:20:11 ET. In the last 180, median sweep time was 6.968 s, p95 was 8.500 s and the median publication interval was 10.038 s. The longest gap was 120.605 s. The median age of the older underlying was 3.194 s. There were 180 same-day, 179 week and 173 all-expiry results. Median used-row fractions were 99.7%, 97.5% and 92.9%, respectively. These are conditional on publication. Failed cycles were absent from v1. A full list at that time contained 31 expirations. A change in market activity also changes coverage.

The checkout already ranked walls, modeled a guarded flip, synchronized the QQQ and MNQ midpoints and archived compact calculated summaries. The parser discarded timestamps of trades, individual bid/ask fields, delta and volume. The displayed live levels followed the current feed even when scrolling back in time. Use **Trades → Review path** or **Recorders → Recorded live signal replay** for historical levels.

| Source | Coverage, latency and accuracy | Reliability and price in USD |
| --- | --- | --- |
| Public Individual | [Chains per expiry](https://public.com/api/docs/resources/market-data/get-option-chain) include volume, OI, timestamped bid/ask and last, IV and Greeks. The [trade socket](https://public.com/api/docs/streaming/trades) describes the subscriber's own executions. QQQ is a proxy for NQ with tracking and basis error. | [Free API](https://public.com/api) for eligible personal accounts. [10 requests/s per account](https://public.com/api/docs/faq). Now secondary for QQQ levels. |
| Webull OpenAPI | [Snapshots](https://developer.webull.com/apis/docs/reference/option-snapshot/) accept 20 US option symbols per GET. The primary scanner prioritizes same-day series. Near-ATM comparisons reuse actual observations from each source. | [300 production starts/min per applicable endpoint](https://developer.webull.com/apis/docs/rate-limits/). US options require [OPRA Real-Time Non-Display](https://developer.webull.com/apis/docs/market-data-api/overview/). Retail app subscriptions are separate. |
| Databento | [GLBX.MDP3](https://databento.com/datasets/GLBX.MDP3) native CME definitions, top-of-book, trades and [statistics](https://databento.com/docs/schemas/statistics). Suitable for investigating the ETF proxy error and getting trade-based flow. | [Standard at $199/month](https://databento.com/blog/updates-to-subscription-pricing) with [personal CME fees included for up to two devices](https://databento.com/docs/portal/live-data). The same guide lists commercial licensing at $973/exchange before other applicable charges. Confirm eligibility for funded-account use, non-display analytics and retention before provisioning. |
| CME Group | [Direct JSON WebSocket](https://www.cmegroup.com/market-data/real-time-futures-and-options-data-api.html) with top-of-book conflated to 500 ms, prints and statistics. | Tiered from $0.50/GB plus applicable ILA fees. Request a license and usage estimate before comparing total cost. |
| Interactive Brokers | [CME L1](https://www.interactivebrokers.com/en/pricing/market-data-pricing.php) can support a small live sample. [Initial allocation](https://www.interactivebrokers.com/support/faq/content/many-lines-market-data-receive-35803725) is 100 shared lines. | $1.55/month non-professional L1 headline. Verify brokerage account, API permissions, NQ futures-option coverage and non-display eligibility. It cannot supply this entire chain concurrently on 100 lines. |

For a licensed NQ pilot, first filter the [instrument definitions by actual underlying and security type](https://databento.com/docs/examples/options/options-with-underlying). A single parent can miss distinct daily and weekly roots. Check the [weekly](https://www.cmegroup.com/trading/equity-index/e-mini-nasdaq-100-weekly-options.html) and [other expiry specifications](https://www.cmegroup.com/markets/equities/nasdaq/e-mini-nasdaq-100/specs/options). Join dated delivery marks, option quotes and open-interest statistic 9 by instrument identity and receipt. Keep corrections as new observations. Check bid/ask and IV quality using the existing Black-76 native model and its delivery basis and exact fixing rules. Use the existing authorized quotes import for a limited pilot. A continuous full-chain stream requires separate capacity and licensing review. No CME network collector is enabled. Compare wall distance, coverage and reaction outcomes on identical timestamps before considering a provider change.

## Webull Nasdaq Basic capture

The production API worker records the owner's QQQ ETF best bid and offer with sizes and time and sales through the [Webull streaming API](https://developer.webull.com/apis/docs/market-data-api/data-streaming-api/). The [Nasdaq Basic Non-Display permission](https://developer.webull.com/apis/docs/market-data-api/overview/) covers equity Level 1. Options data needs separate OPRA entitlement. QQQ has a dedicated connection for quote and tick topics. SPY and the eight stocks use separate HTTP routes to avoid displacing QQQ. The documented [streaming categories](https://developer.webull.com/apis/docs/market-data-api/data-streaming-api/) include US ETFs. No US option stream is assumed. Unused symbol slots cannot substitute for option snapshots. The collector makes no order calls or subscription management path.

For first setup, run `backend/.venv/Scripts/pythonw.exe scripts/connect-webull.py` on the viewing PC. Use the owner's production market data credentials. Never send them through chat, Git, logs or command arguments. The window pipes the two masked values over the existing verified SSH connection into the current release. Complete any [phone verification](https://developer.webull.com/apis/docs/authentication/token/) within five minutes. The host seals the credential in `runtime/webull-qqq-tape-v1.fernet` with the recorder owner binding, SYSTEM and Administrators full access and service read access. Setup refuses to overwrite an existing file. No automatic token creation by the worker or changes to account security. Review an expired or revoked key with the owner before replacing it.

After setup the worker detects the file within ten seconds. Check `TOPSIGNAL_DATABENTO_CACHE_DIR/webull-qqq-tape-v1/<owner-hash>/status.json` for a recent heartbeat, state, durable quote and tick counts, receipt times, provider drop report, rejected messages, uncommitted rows and failures. Check for advancing rows of both kinds in the adjacent `qqq.sqlite3` events table during active trading. A subscription acknowledgment alone does not establish live coverage. The worker reconnects with a new capture ID and resubscribes. Credentials and raw responses stay out of status.

Use receipt time in UTC epoch nanoseconds for availability. Webull timestamps, session, price, size, volume and side retain the incoming string representation. Duplicate-looking events may be distinct. The feed has no unique trade identifier and Webull documents a push limit, so completeness and aggressor intent are unverified. No gap filling. Use privately within entitlement terms.

At six messages per second for 16 hours and about 180 bytes per indexed row, allow roughly 60 MiB per day. Monitor actual usage. The SQLite file stops growing at 8 GiB and capture pauses below 10 GiB free. No automatic deletion. Full-cache online SQLite backup scope includes this dataset. Check off-device receipts separately.

## Webull OPRA QQQ trades

Webull supplies primary live QQQ inputs and the only individual [option trades](https://developer.webull.com/apis/docs/reference/option-tick/). Both use the existing sealed Webull tape credential. No order calls. No comparison credential is needed.

The full standard QQQ directory begins two minutes before each open and refreshes ten minutes after each complete listing. QQQ chain and SPY wall sampling run from 07:30 to 09:25 Eastern and resume at 09:30. The warmed QQQ inventory and priority strikes guide new reads. Early quote ages, volume comparisons and publication gap measurements reset at the bell. The regular print reader and closing reconciliation retain their existing hours. Both directory callers share 48 starts per rolling 60 seconds against the documented 60. Early pages can seed polling. Only the final inventory authorizes Webull-only coverage. The option snapshot and tick routes each pace 270 starts per 60 seconds against their own 300, with no catch-up bursts. The non-display subscribe route is conservatively paced at 48 against 300. All Webull calls within each route share the [app-key budget](https://developer.webull.com/apis/docs/rate-limits/), including repairs and expanded trade reads. A 429 pauses that route for at least a minute and respects longer Retry-After values.

Snapshot and option tick pacing use a high-resolution monotonic clock and short sleeps to avoid losing a Windows timer tick on each request. Endpoint spacing, rolling limits, latency and retry deadlines use that same clock. This does not change provider, local receipt or wall publication timestamps. Shutdown is checked again before admission, and long backoffs remain interruptible.

During a 0DTE session one dispatcher keeps up to three reusable HTTP connections busy, never requesting an in-flight contract twice. Batches take up to 20 symbols. The nearest 14 calls and puts combined and primary and secondary wall contracts return on a short rotation. Refresh the center as QQQ moves. Rank the remaining pass by gamma × OI, trade activity, gamma, OI, volume and quote age. Finish each pass including quiet strikes. Limit extra hole repairs and use observed dispatch cadence to budget later expirations. Normally a quarter to half of starts go to a broad rotation, plus spare batch slots. When a large same-day inventory needs more than three quarters of the nominal snapshot budget for a ten-second pass including nearby repeats, the broad reserve can fall to one in eight starts. A ten-second pass is a target. The 15-second quote limit always applies, even if a pass takes longer. Non-0DTE days retain the nearest-expiry rotation. A new request cannot change an old provider timestamp.

On December 17 the list contained 11,034 contracts, 386 expiring today. That takes 552 requests for every date or 20 for one 0DTE pass. At 270 starts/min these represent 122.7 and 4.44 seconds of sustained capacity respectively, before hot repeats, response latency, errors and competing expirations. Public therefore still collects the entire chain by date about every ten seconds. The [Public trade socket](https://public.com/api/docs/streaming/trades) carries account executions. No second option stream is used.

Each trade cycle reserves up to 44 reads for 15 paired strikes nearest spot at the first expiry and seven at the next, refreshed each minute. Of ten activity slots, up to three prioritize cumulative volume increases of at least 600 contracts since a successful read. Track Webull and Public separately and take the larger estimate. A contract can trade in many small increments and still overflow a print window. Volume counts contracts and only approximates the number of trade prints. Remaining activity slots rank single increases and waiting time. Up to 16 total activity slots include the oldest pending trades. Spare slots up to 22 additional reads rotate over all series. If a successful core or activity read has already covered a symbol in the current broad pass, move its extra read to the end of that pass. Never defer failed reads on that basis.

Allow at least 14.5 seconds for 66 reads plus retries and overhead. Initial reads cover up to 1,200 prints. Revisits try 100 and expand to 1,200 on lost overlap. After a 90-second close grace period the worker makes one full snapshot pass and requests final windows for core and active contracts. A late startup can use the after-hours ETF price. Blank open interest remains null in both archives. Contracts can still trigger trade reads but require a usable row with known open interest for the levels model.

On a post-grace restart, refresh the directory and check up to 2,048 recent Webull closing batches in the local archive. Skip only returned symbols from this session's closing pass. Read missing and newly listed symbols normally. Requeue trade activity from the original receipts, leaving all live quote caches empty. The trade reader independently skips completed closing polls. In the snapshot status file, `resumed` counts previously recorded contracts and `returned` counts new rows. An unreadable archive sets `resume_failed` and falls back to a fresh pass.

Under `qqq-chain-v1/<owner-hash>/` in the private market cache, `webull.sqlite3` and `public.sqlite3` each hold a `batches` table. Each row includes UTC nanoseconds at Webull batch or Public sweep receipt, mode, counts and a zlib-compressed JSON projection with columns, rows and missing symbols. Public counts only successfully parsed rows. New batches preserve per-expiry HTTP receipts in `receipts_ns`. Use only observations received by the cutoff and the actual wall publication time for historical decisions. Webull uses a bounded 64-batch queue, commits up to eight responses together and preserves separate clocks, omissions and empty batches. Inspect queue depth and lost counts before asserting completeness. Webull records missing requests. Quote and trade times are UTC epoch seconds. Webull supplies one quote timestamp. Check `directory/status.json` and `snapshots/status.json` for progress. With the 115-minute premarket session, budget about 1.8–3.6 GiB/day at 50–100 compressed bytes each for about 34.5 million Public and up to 2.81 million Webull observations, plus closing backfill and database overhead. Each source has a 64 GiB cap and 10 GiB free-space floor. Monitor growth and verify full-cache backups. No automatic deletion or raw API body storage.

Under `TOPSIGNAL_DATABENTO_CACHE_DIR/webull-qqq-options-v1/<owner-hash>/`, inspect `status.json` for the last sweep and `options.sqlite3` for the archive. In `prints`, `trade_ms` is exchange trade time and `received_ns` is the host's first observation in UTC epoch nanoseconds. Use the latter for as-of research and exclude `mode='backfill'` for live-only studies. The OSI symbol carries expiry, right and strike. Volume counts contracts. Preserve Webull's side code without inferring opening activity or dealer inventory. No execution ID is supplied. For identical symbol, time, price, volume and side retain the largest multiplicity observed in one window. This cannot resolve vendor corrections or missing prints. In `polls`, `window_cut=1` flags possible truncation at the oldest edge. Check actual poll intervals too. An empty window or absent contract does not establish zero trading.

At 500,000 prints and 100,000 polls per day, budget roughly 60 MiB per day at 100 bytes per row. Check actual growth before the 24 GiB SQLite cap or 10 GiB free-space floor. No automatic deletion. The full-cache SQLite backup scope applies. Keep data private within the owner's subscription terms.

### Print reconciliation and recovery

The [Webull tick endpoint](https://developer.webull.com/apis/docs/reference/option-tick/)
returns up to 1,200 recent prints and documents no historical paging cursor.
Store actual [premarket QQQ executions](https://www.webull.com/help/faq/11127-Extended-Hours-Options-Trading)
seen in overlapping responses from 07:30 inclusive through 09:25 exclusive
Eastern in `premarket_prints`. The opening break, previous dates and
other sessions stay excluded. These rows never enter the regular-session
`prints` table, live flow, wall calculations or trading inputs. This
captures available overlap only. Earlier prints can already be out of range.

The same HTTP print worker checks a recent, validated QQQ midpoint and
looks up standard pairs near it during five one-minute start windows.
At 08:00, 09:00 and 09:15 ET it samples up to 44 contracts. At 08:30
and 09:25:05 it includes up to 21 paired strikes at each of the first
two expirations. Each pass stops selecting contracts after 90 seconds.
There is no late catch-up pass. These reads use the existing shared
directory and tick limits. Group early rows by mode to distinguish
first observations in these passes from later overlap. The worst case
of 300 full, distinct windows adds 360,000 early prints, about 41 MiB
at 120 bytes each before SQLite overhead. Overlapping rows retain
their first receipt and normally reduce this substantially.

An active series with 80 or more new regular prints goes directly to
1,200 on the next visit. This saves a preliminary 100-row request on
bursts. The print worker keeps its SQLite connection across batches
to avoid a last-close WAL checkpoint on every turn. Each poll still
commits with full synchronization. Automatic checkpoints, the size cap,
capacity checks on every batch and shutdown close remain in effect.

`poll_gaps` records consecutive in-session receipts more than five seconds
apart. For up to 15 minutes after a gap, prioritize deep reads of contracts
with observed Webull activity since the gap began. Up to six non-core
contracts per cycle get this priority. Up to four more slots can repair
known deficits. Both come from the ten activity slots. The core, fair
rotation, route budgets and original receipt times stay protected.

`reconciliation` keeps one checkpoint per session and contract. Compare
Webull cumulative volume with the sum of unique observed quantities through
the snapshot's own last-trade millisecond. Include the separate premarket
rows. An increased quantity, a missing print or a window cut can require
another overlap. A positive deficit or a cut queues up to two full-depth
repairs, first eligible after two seconds and then after 15. New snapshots
can resolve a pending difference before retry. A restart restores pending
work and recent gap endpoints without restoring stale valuations. The
post-grace pass waits for closing snapshots or the end of the snapshot pass.

Review `status.json` and group checkpoints by status. A match means the
observed quantity agrees through that timestamp. Identical executions,
provider corrections and unavailable older rows still limit completeness.
Excess, missing closing evidence and unresolved differences remain explicit.
No synthetic executions, inferred prices or changed first receipts are used.
Budget about 3 MiB per day at 20,000 premarket prints and 6,000 checkpoints
of roughly 120 bytes each, plus index and WAL overhead within the existing
options cap. Verify actual growth and the next full-cache backup.

### SPY wall availability

An unsuccessful refresh retains the last validated wall until its original
deadline. All existing quote, coverage, session, delivery and as-of checks
still apply. A failed validation or transient transport error gets early
rechecks after one and three seconds, followed by the regular ten-second
cadence. Limit SPY to eight starts per rolling minute, sharing Public's
existing account pacer. An access failure waits a minute and throttles
respect the account cooldown. The QQQ collector remains the sole owner
of Public session renewal. See [collection diagnostics](webull-context.md#diagnosing-interruptions).

For insufficient near-spot coverage with stale quotes, request up to
20 affected or aging series on the next auxiliary Webull snapshot slot.
The existing worker checks the same-day SPY directory and has a 3.5-second
response window. If necessary, [Public option quotes](https://public.com/api/docs/resources/market-data/get-quotes)
can use the existing SPY budget at most once per 30 seconds. A busy
Public pacer yields immediately. Replacements must cover the exact
series with a complete, valid quote, gamma and open interest. Recheck
both sides and the original series count at the new receipt using a
current midpoint. A repair cannot refresh an old timestamp or extend
an earlier publication. Both feeds can still report the same stale quote.
Context events under `spy_refresh` separate initial rejection, replacements
by source and successful validation. Check actual publications and quote
links in the SPY study before counting a successful recovery.

## Webull and Public agreement

The live check uses the already normalized Webull and Public inputs available at the same valuation. It samples up to 20 nearby same-day series and makes no extra provider request. Standalone verification using the separately sealed comparison credential remains isolated. Never put credentials or provider bodies in logs, Git or the frontend.

Snapshot GETs follow [Webull's signing guide](https://developer.webull.com/apis/docs/authentication/signature/). No redirects. The comparison requires exact OSIs, freshness within 15 seconds and provider timestamps within two seconds. Midpoints also require both Public sides inside that window. Disagreement alone cannot identify which provider is correct and the comparison cannot authorize a row or alter a wall.

Compare median ages on the same synchronized contracts. A sample with Webull data can have zero matches. Public's front-chain request duration stays with the summary. Inspect endpoint latency independently from quote age. Feed health keeps bounded process counters, rolling starts and at most 120 recent timings per route. The scanner overwrites a compact status receipt. See [delivery and freshness](qqq-options-levels.md#delivery-mapping-and-freshness) for publication and archive clocks.

## Reading the panel

- Each wall's strength is its fraction of its side's measured GEX. Compare that strike's dollars with the observation at or just before 1, 5 and 15 minutes ago, within 20 s. Shifts compare rank-one QQQ strikes. Net and flip changes are separate. A missing prior strike has unknown change. Clusters group listed strikes within $1 of a gross peak and avoid overlapping windows. All comparisons require the same session, dates and futures delivery.
- [Public's model](https://public.com/api/docs/additional-info/greeks) uses Black-Scholes Greeks and an American IV solver. The check recomputes delta and gamma using supplied IV, ACT/365.25, a 0.000002-year floor before the equity close, and zero carry. Dividends, rates, clocks and early exercise can cause genuine differences. Missing inputs remain missing. Gamma error is OI-weighted absolute error divided by covered gross. Delta error is mean absolute error on comparable series. Delta, vanna and charm in shares assume long calls and short puts. Vanna is per volatility point and charm per elapsed calendar day. The latter is a local derivative, especially unstable near expiry.
- The front move is spot × mean IV of the closest paired strikes within 1% × square root of years to the equity close, mapped to points. Skew is OTM put IV minus call IV nearest absolute 0.25 delta, within 0.08 each. No suitable pair means no estimate.
- Medium quality requires 80% modeled gross coverage, at most 25% gamma error and 75% row coverage. High requires 98%, 10% and 95%, complete near-spot inputs and no invalid rows. Otherwise confidence is low. Under the dealer convention, net/gross above +10% suggests mean reversion, or pinning near a wall with at least half of gross in 0DTE. Below −10% suggests acceleration, or breakout risk near a wall. Near means within 0.1% of spot with 15% of side GEX. Low quality yields an uncertain regime. These are hypotheses.
- On matching series from consecutive valuations up to 25 s apart, reprice in sequence for spot, IV, elapsed time and reported OI. The residual includes changes in coverage, missing IV and disagreement with Public. Attribution depends on repricing order. [Daily OI](https://www.optionseducation.org/referencelibrary/faq/general-information) cannot identify new intraday positions.
- Flow uses nondecreasing session volume on comparable fresh rows with gamma. The first observation and gaps establish a baseline. Report high activity at 100+ contracts and at least twice positive OI. Premium estimates use a newly timestamped last price × volume increase × 100. Only a last price at bid or ask with both quote times at most 2 s earlier gets a sell or buy estimate. Signed gamma uses that side estimate times gamma × volume increase × spot squared. This measures a possible pressure change. Opening, closing, actual trade sequence, dealer side and true inventory are unobserved. A multi-trade interval can be misclassified. The levels archive stores calculated aggregates. Normalized chain inputs are archived separately. The displayed contract volume leaders stay in memory.

## Prospective protocol qqq-dom-v1

The API observer reads the existing owner-specific worker audit and imbalance stores and owner-matched blocked-signal receipts. SQLite cursors and immutable links to the exact QQQ publication commit together in the local market cache. Check clocks come before audit commits. Verified entry and exit use broker fill times. Worker and independent qualifications use their own local event times. A NULL link indicates unavailable evidence. Gaps, absent scopes and rolls never borrow later snapshots. Signal and fill records stay separate. Verified multi-fill orders follow TopBot's existing first-entry and final-exit convention. The observer cannot delay an order with a synchronous write.

Run the installed backend interpreter on peteamdpc from the release's backend directory, with the configured cache root and an enrolled account. The tool reads only local stores and returns aggregates.

```powershell
.venv/Scripts/python.exe -B tools/options_study.py --root D:/TopSignal/data/databento --account 29593203
```

Exploration starts December 16, 2026 ET. The fixed out-of-sample period is January 4 through February 12, 2027 ET, with the report withheld until February 13. Preserve these rules and dates for this version. Keep the worker sample and the primary independent sample separate. Realized P&L by entry regime is descriptive. It cannot establish a counterfactual outcome.

For an immediate forward check, separately report the subset from 11:25 ET on December 16 to that day's options close using the same fixed rule. This interval was chosen before examining those outcomes. It overlaps the exploratory window and cannot substitute for independent sessions.

Follow each 10% / 30 s DOM qualification at the executable side for one MNQ. Compare the 120 s baseline with skipping entry or exiting at 30 s when a primary wall lies within 10 points ahead. All other signals retain baseline results. Skips contribute zero, so the denominator stays paired. Reserve 122 seconds before reading outcomes. Require both exit marks and fresh entry context. Include spread and $1.22 round trip, with no extra latency or slippage in this screen. Recheck promising cases against the latency-aware bracket replay. Report exclusions, incremental dollars per signal and a 4,000-draw whole-session bootstrap interval where available. Treat fewer than 20 sessions, 100 matched signals or 20 in either subgroup as insufficient. The primary test is the independent skip rule. The alternate exit and subgroup analyses are exploratory.

Separately, sample wall approaches from outside five points to within five. Use the wall published in the preceding snapshot, require publication before the approaching price timestamp, then freeze that level for 120 s. A touch requires a recorded midpoint reaching or crossing it. A terminal mark at least five points beyond is a breakout, five back is a rejection. Report near, no-touch and interrupted windows separately. The 10 s snapshots can miss intra-sweep crossings. DOM reaction labels use only the terminal executable mark and distinguish retreat from a confirmed rejection. Do not transfer MNQ dollar results to NQ or infer a trading edge without held-out evidence.

Both DOM reports show how many otherwise eligible observations near a wall and elsewhere have complete outcomes. They group exclusions by the first missing horizon and original reason. Unequal rates can bias the results. The separate slippage sensitivity adds one adverse tick each way to each simulated trade. A skipped trade avoids this cost. Neither diagnostic changes the primary rule or holdout.

## Independent recorder sensitivity check

The independent imbalance subscription and the standalone depth recorder have different clocks, connections and gaps. To measure the effect of missing outcomes, keep each original qualification and its classification at decision time. Price **all three** marks separately on the standalone MNQ book. Never replace a missing mark in the primary study. Keep Worker and Independent decisions separate, even where they share an outcome recording.

Use one MNQ at the first recorded bid and ask at least 250 ms after each decision, decision plus 30 seconds and decision plus 120 seconds. Reject waits over two seconds. Require the correct contract, one verified stream, continuous clean observations, positive displayed size, no missing full second and no gap over two seconds from qualification through the last mark. A long pays the ask and sells at the bid. A short sells at the bid and pays the ask. Include $1.22 round trip. The ten-point test uses the original executable decision price and walls known then. An entry that later crosses this threshold never changes selection.

Keep an additional prospective subset from **14:00 through 16:00 ET on December 16, 2026**, fixed before that period began. Report only mature observations and retain the original 122-second reservation. This is an overlapping single-session diagnostic. The January–February holdout and its primary result stay unchanged.

Run one day at a time from the installed backend. The command opens local databases read-only, verifies the relevant sealed totals segments and bypasses coverage cache writes. It runs on demand and leaves the original marks untouched. The daily NQ variant requires the same eligible native history as the original study.

```powershell
.venv/Scripts/python.exe -B tools/options_recorder_check.py --root D:/TopSignal/data/databento --account 29593203 --day 2026-12-16
.venv/Scripts/python.exe -B tools/options_recorder_check.py --root D:/TopSignal/data/databento --account 29593203 --day 2026-12-11 --native
```

The report shows coverage on both recordings, either alone or neither. Compare paired baseline differences on shared decisions to distinguish repricing from a change in the sample. The recorder-only subset tells how the original exclusions affect the result. The two baselines share signals and are correlated. Never pool them. A day in progress can lack the most recent sealed segment. A later run can include it after verification. Displayed prices and sizes are recorded observations, with no guarantee of an actual fill or evidence about queue position.

## Native NQ daily history

**Recorders → Recorded live signal replay** shows a separate **NQ daily** disclosure at qualification, entry when inputs change, and resolved exits. The displayed walls come from same-session expirations in the [native NQ model](nasdaq-gex.md). Rank call and put exposure separately across the full included chain. The chart's gross ranking can select other strikes. Replay requires the actual receipt and any known publication before or at the event. Later imports, later corrections, reconstructions and expired or mismatched marks are ineligible. The mark must come from the matching recorded MNQ delivery within 90 seconds. The five-day input limits still apply. Daily open interest and IV are held fixed for repricing. The disclosure gives the chain date, expiration, mark age, exposure and unknown OI timestamps. This calculation uses no live NQ options feed.

For a separate historical check, run the following from the installed backend. Dates are inclusive and must have ended in New York.

```powershell
.venv/Scripts/python.exe -B tools/options_study.py --root D:/TopSignal/data/databento --account 29593203 --native-window 2026-12-09 2026-12-11
```

The native check applies the same 10-point rule, costs, overlap policy and exit horizons to the equity regular session and reserves the full 122 seconds before the close. It excludes missing native history and cannot access the reserved dates before the QQQ holdout opens. Report this as exploratory evidence. The December check uses a single December 8 revision received on December 9 and simulated MNQ fills. It cannot establish an edge in live native NQ options or validate the ETF mapping. Never combine its sample counts with the QQQ study.
