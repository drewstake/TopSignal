# Reviewing Nasdaq participation and MNQ sweeps

Open **Terminal → Context → Stocks** for participation and **Sweeps** for the most recent event. The observer uses the existing independent ProjectX MNQ recorder and Webull market data. It has no order, bot, account selection or position management path. Closing the browser or hiding the overlays has no effect on sampling.

## What the numbers measure

The basket is NVDA, AAPL, MSFT, AMZN, GOOGL, META, AVGO and TSLA. QQQ is shown separately. Each covered stock has the same weight. A point-in-time index weights feed would be required for a capitalization-weighted series. Adding more stocks would change the population, so compare any future expansion as a separate basket with the original eight running alongside it.

- Up, down and flat use the change from the most recent observation at least 60 seconds ago. The average is in basis points across covered stocks. Missing names leave a gap. Relative strength subtracts the matching MNQ return in basis points. Opposite signs flag divergence. A flat return does not establish divergence.
- The current equity mark must be at most three seconds old. Level 1 midpoints and last trades can differ, especially in thinner sessions. New highs and lows are relative to the preceding five minutes of observed marks. Distinct provider timestamps supply range history. A mark or receipt gap over ten seconds restarts that instrument's history.
- Volume, buy and sell cover observed prints in the last 15 seconds. Only [Webull's B and S classifications](https://developer.webull.com/apis/docs/market-data-api/enumerations/) enter buy and sell. Other shares remain in total volume. A spike compares this volume to one quarter of the prior 60 seconds' total. Missing or zero denominators give no ratio.
- Sampled VWAP divides the last minute's observed price-times-size by observed shares. It requires turnover on each included positive-volume sample. This is a rolling estimate and can miss trades. Provider VWAP takes precedence if supplied. Neither quote size nor a snapshot's cumulative volume supplies executed shares.

The study applies the existing equity calendar with the [OpenAPI extended session](https://developer.webull.com/apis/docs/market-data-api/faq/) from 04:00 to 20:00 ET and a [17:00 cutoff on shortened days](https://www.webull.com/help/faq/11110-U-S-Market-Closures). Histories restart on the calendar date or a change between premarket, regular, evening and closed. The closed label describes equities. MNQ and independently timed [options observations](context-options.md) may still be present. Afternoon equity marks never fill overnight gaps.

## Event definitions

From `mnq-provider-v2` onward, the sampled range starts five minutes before
the MNQ provider time of the break. Freeze equity extremes at the last
distinct MNQ provider timestamp **before** the break. Require a stock mark
within three seconds before that cutoff. Check every subsequent observed
equity price through the first mark at or after the new MNQ timestamp,
allowing at most three seconds and only data already received. Preserve
excursions that reversed while the MNQ update was in transit. An absent
name, missing endpoint or stale input leaves the comparison unavailable.
The event retains the cutoff, MNQ timestamp, age at receipt and qualifying
stock timestamps. The Stocks view reports ages at the sample, with the
recorder contract and QQQ separate. Keep earlier archived events under
their original definition when comparing versions.

A **break** requires a new MNQ midpoint at least one tick outside its prior five-minute range. The observer freezes the breached level and each equity's own high or low. A **reclaim** is a return at least one tick inside that level within 30 seconds. Only one break is tracked at a time. A missing MNQ mark, delivery change or disconnect invalidates the pending comparison. The underlying recorder normally publishes about every five seconds. The observer rejects marks older than seven seconds. It can miss fast sweeps, true highs and lows, and moves between publications.

A stock **held** if it never went beyond its corresponding frozen extreme through the observed event. Missing names stay unknown. If MNQ breaks a low and seven of eight hold, the result is 7/8 and the breadth divergence flag is set. A strict majority with all eight observed is required. QQQ is measured independently. A reclaim with a QQQ volume ratio above two and more classified shares pushing toward the break than against it is marked as possible absorption. This proxy cannot identify resting orders, actual passive liquidity, or a tradeable reversal.

The panel shows the latest event for up to a minute. Before uses the most recent observation 15 to 18 seconds before the initial break. During is the event itself. After uses the first available observation 15 to 18 seconds later, once known. A new event replaces the panel summary. Reclaims preserve the original break time and prior context. The gross premium column counts observed call and put premium over one minute without a directional assumption.

## Read-only replay

Use the deployed backend directory with its configured market cache. The tool binds to the recorder owner, reads compressed frames from `webull-context-v1/<owner-hash>/context.sqlite3` in small pages, and emits JSON to standard output. It neither writes the database nor requests market data. Keep the output private. These timestamps illustrate the command format. Use an actual timestamp from the event list for review.

```powershell
.\.venv\Scripts\python.exe -B tools/context_report.py events --day 2026-12-23
.\.venv\Scripts\python.exe -B tools/context_report.py review --at 2026-12-23T19:05:35-05:00
.\.venv\Scripts\python.exe -B tools/context_report.py evaluate --start 2026-12-23 --split 2027-01-25 --end 2027-02-26
```

`events` lists first observations on an Eastern calendar date. `review` returns the available frames from one minute before through the following minute, including constituent activity, MNQ quotes, sampled option models and flow. Check the time offsets for missing frames. Use the frame's availability time for decisions. Provider timestamps measure source age. Later data, including subsequent reclaims and the after summary, cannot qualify an earlier event.

## Prospective evaluation

Choose the holdout start before inspecting outcomes. The example uses January 25, 2027 as the first untouched day. Development precedes the split and the last date is inclusive. A report covers at most 92 calendar days. It leaves the separate [QQQ and DOM study](options-study.md) protocol and holdout unchanged. Do not tune on the holdout or infer a durable advantage from a selected subgroup.

1. Compare break continuation and reclaim reversal as independent hypothetical studies. Enter one MNQ in the break direction or against it on a reclaim. Skip overlapping observations of the same kind. Break and reclaim outcomes may overlap each other.
2. Freeze each condition on the first event frame. Start on the first distinct book with provider time at least one second after availability. Exit on the first new book at least 60 seconds after entry. Cross the actual sampled spread and add one adverse tick each way, $2 per point and $1.22 estimated round-trip costs. These are research assumptions. There is no fill guarantee, order queue, stop or target simulation.
3. Exclude incomplete windows, missing or invalid books, stale or regressing timestamps, distinct sample gaps over ten seconds, delivery changes, and windows crossing a session or split boundary. The report counts exclusions. Irregular sampling and data loss can bias comparisons.
4. Compare `yes` with `no` for each individual condition first. Unknown is counted separately. Examine majority participation and individual stocks, QQQ range and pressure, volume spikes, rolling VWAP breadth, directional SPX/SPY support and wall reactions, inverse VIX option IV, observed large prints, IV increases, and NDX walls inside the observed excursion. SPX cash and parity estimates have separate subgroups. NDX requires both sides and a valid basis. Overlap requires an available comparison source. An absent print sample cannot establish zero flow.
5. Treat `stocks_qqq` and `stocks_qqq_spx` as exploratory intersections of fully observed directional conditions. Stock support means most stocks also broke in the continuation study or most held for the reversal study. QQQ support follows the same convention. Comparison direction uses the contemporaneous one-minute MNQ move. These conditions have no statistical weights or automated trading effect.

For each session and cohort inspect sample size, net win fraction, average net dollars, and profit factor (gross positive outcomes divided by absolute negative outcomes, undefined without losses). Mean MAE and MFE are the average worst adverse and best favorable midpoint excursions from simulated entry in points. Rates measure the fraction of terminal marks at least one tick inside the original level (reversal) or beyond it (continuation). A near-level finish may satisfy neither. Breaks also report the fraction reclaimed within 30 seconds. Sweep success is the fraction of positive net reversal simulations after a reclaim. These are descriptive sample frequencies. Review independent sessions, missingness and competing hypotheses before drawing conclusions.
