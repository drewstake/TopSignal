# TopBot QQQ wall reclaim v2

This practice strategy is opt-in per MNQ account through the saved TopBot revision `qqq_wall_reclaim_v2`. A deployment alone leaves current selections unchanged. Stop and Start preserve the selection. The earlier imbalance strategy remains available for other configurations. Existing trades retain the exit plan saved at entry.

The daily loss limit and the proposed stop budget use this bot's net realized and open P&L across runs in the same New York trading session. Only fills linked to a submitted entry for this owner, account and configuration count. A bracket or manual close of a bot position still counts. Manual trades opened separately can neither spend nor replenish the loss budget. Mixed or unverifiable fills block new entries while existing protection continues.

The profit target still uses whole-account P&L. Account exposure, working orders, cooldowns and broker restrictions still apply. A daily stop recorded before the change stays in force until the normal 6 p.m. New York reset.

## Signal

- Start at 09:30 New York. Entry approval ends by 14:30, with the final 126 seconds reserved. Normal exchange, daily P&L, position, account and worker checks still apply.
- Sample the worker's continuous MNQ book on incoming updates at least 250 ms apart. Require an uncrossed book, ten levels on each side and both best quotes at most two seconds old. A reset, a sequence break or a missing clock second clears the approach.
- Use the current owner's successfully archived same-day QQQ publication for the exact MNQ delivery. Require both rank-one call and put levels, synchronized inputs less than 20 seconds old and contributing quotes less than 30 seconds old. Incomplete refreshes and unavailable inputs block entry. The [options study](options-study.md) and later historical downloads cannot trigger trades.
- While a complete same-day refresh is being saved, both publications must pass the checks above. If both primary strikes match, the previous committed levels remain usable. If only the opposite strike changes, an existing approach, touch or confirmed signal can continue on its own unchanged strike and option type. This exception cannot start a new setup. The original prices and expiration deadlines still apply. A failed write or feed interruption blocks entries until a successful refresh commits.
- As the midpoint moves from more than five points away to within five, freeze the level from the prior observation. Resolve ties by distance, lower price, then calls. Cancel if the setup's own primary strike changes, the book or publication becomes unusable, the price leaves the band or 30 seconds elapse without a reclaim.
- Require a touch or cross followed by a two-point return to the original side. A bounce from above signals a buy. A rejection from below signals a sell. The spread must be no wider than one point at recovery.
- Record (bid size − ask size) / (bid size + ask size) across the nearest ten levels on each side for review. Neutral, weak and opposing readings all qualify. New setups carry `imbalance_required=false`. The saved 10% threshold still applies to the independent imbalance study. Older history can show skips under the previous `weak_imbalance` rule.
- The worker saves each confirmation before releasing it once for risk and order checks. The signal expires after two seconds. Recheck the band, direction of the price move, quotes, spread and wall before dispatch.
- Only a verified entry fill starts the 126-second wait across all walls. Measure it from the broker's entry timestamp. One fill also uses that strike and option type for the New York calendar day in either direction, even after the position closes. After the wait, require a fresh approach.
- An expired signal, risk block, rejection, acknowledgement or unfilled cancellation cannot start or extend that wait. A new attempt requires a fresh setup. Pending or unknown submissions still block entries until reconciliation. Separate rejection, loss, position and session safeguards still apply.
- The worker rebuilds the used list and wait from this bot's verified practice entries across runs and deliveries, including after restarts. Older confirmation-based waits are ignored. Historical setup and trade records remain unchanged.

## Entry timing

The worker can keep one HTTPS connection open for the wall account's position, trade history, open order and account checks. Each request reads fresh broker data. The two position reads still surround the full daily fill history. Credentials, account and endpoint must match, and the connection expires for reuse after 12 seconds idle or 60 seconds total. Proxied requests, authentication and all order mutations use the original transport. A failed read is never replayed on a new socket. The existing one-time authorization refresh on an explicit 401 still applies.

For a confirmation that reaches the first worker book check, the history API includes `recheck.confirmation_ms` from the signal clock to that check, plus `ready` and `after_checkpoint_ms` with the individual stage durations. Early expiries can have no recheck. Include those in the count of missed opportunities. Report submission, acknowledgement and fill times separately. The 250 ms performance goal does not change signal validity or the simulation delay.

On a confirmation the worker runs the full broker and P&L checks. Under the journal write lock it can verify an identical flat result against a successful observation at most ten seconds old. Only the observation timestamp may differ. This leaves the displayed last-write time unchanged. Regular polls, final preflight, changed values, positions, errors and stop transitions keep their synchronous writes. The audit journal stays in its existing location.

The PostgreSQL worker compares every visible live order attempt's table, ID and row version each cycle. It can avoid decoding historical order JSON only if those versions exactly match a scan that proved there were no pending exits. The proof expires after 60 seconds. A change, a pending exit, startup recovery, an uncertain transaction range or more than 4,096 live rows requires the full scan. Final entry admission still queries pending exits directly.

The original `pnl_commit` interval now splits into `pnl_book`, `pnl_calculation`, `journal_lock_and_read`, optional `flat_state_verified` and `pnl_commit`. Sum those stages for comparisons with older samples.

Run the offline comparison from the backend directory in PowerShell. The test uses a local TLS server with 75 ms of simulated connection setup and 40 ms per response. It measures a prepared confirmation through lease renewal, local SQLite scheduling and the first book recheck, with a fresh position, trade and position response each time. The first sample is reported separately. The fixture excludes a busy worker's queue delay, live PostgreSQL, background streams and actual broker latency.

```powershell
$env:WALL_BENCH_SAMPLES = '24'
try {
    .\.venv\Scripts\python.exe -m pytest tests/test_wall_entry_latency.py::test_wall_worker_latency -q -s
} finally {
    Remove-Item Env:WALL_BENCH_SAMPLES
}
```

## Exits and review

The default is one MNQ and a fixed broker bracket of 24 points of risk and 36 points to target (96 and 144 ticks). Each order saves its configured stop and target. There is no trailing or break-even adjustment.

With the host-pinned Practice bot stopped, select **Review practice account**. During an eligible session the default is **Today only**. The latest possible entry on a normal day is 14:27:54 New York. Entry approval expires at 14:30. After the last possible entry the review offers upcoming sessions only.

To schedule automatic Practice entries, choose up to five trading days under **Entry schedule**. Check the dates and daily cutoffs, confirm the account, copier, direct personal PC and automatic orders, then approve. Select **Start practice bot** separately. Check that the page shows **Practice scheduled** or **Practice session verified**. Approval alone leaves the bot stopped.

This uses one continuous run on the trading PC. The browser can close. At or after 09:30 New York on each selected date, the worker checks that the same Practice account is active, visible, eligible and flat with no working orders, unresolved submissions or pending exits. A fresh verified session enables detection of new setups. The worker still requires current regular-session quotes and all normal risk and order checks. Premarket collection cannot start the bot.

A verified full deployment can continue an already-running Practice bot with automatic resume enabled. The new run keeps only the original dates that still have time for an entry. It checks the account, unchanged strategy and risk limits, and requires a flat account with no working orders. The worker verifies the session again before entries. **Today only** still ends today.

**Stop new entries**, an unplanned service or worker restart, a daily stop, a failed opening check or a blocked run cancels the remaining dates. Review and Start again to resume. Revoke an unused approval with **Revoke approval**. Dates never renew automatically. Between windows, monitoring and independent position protection continue. At the final cutoff the scheduled run stops and any protected trade keeps its saved exits.

Earlier account limits, the equity close and the buffered futures flat deadline can shorten the entry window. A 13:00 equity close moves the last possible entry to 12:57:54. The worker checks the window during detection and evaluation and again before dispatch, including broker retries.

Every new fixed wall order under an interactive review saves its entry cutoff and the safety close. The worker keeps the entry cutoff until it verifies the fill, stop and target before that deadline. It then manages the position until a bracket fill, a risk exit or the safety close.

On regular days the worker begins closing any remaining protected position at 16:07 New York. This leaves three minutes before [Topstep's 16:10 deadline](https://help.topstep.com/en/articles/8284206-when-and-what-products-can-i-trade). Earlier buffered futures limits still apply. A shortened equity session keeps its earlier close without the extra seven minutes. Existing orders saved under the equity-close rule remain capped at the equity close.

Review expiry or stopping new entries leaves position management active. The Bot page shows the saved close time for each open position. Daily limits, protection checks and close verification remain in force. Polling, disconnects, reconciliation and slippage can delay exits or increase losses.

Older orders retain their own exit plans. Orders outside the interactive review keep the regular cutoff. Sampled wall simulations save the entry window active at confirmation. Historical time exits and the original development replay used a two-minute timer. Keep these separate when comparing exit policies.

The entry audit records the frozen strike, side, mapped price, publication time, approach, touch, confirmation, depth evidence, rechecks and versioned settings. The runner saves verified fills and exit reasons. Filter by strategy version when reviewing results. Account totals include older strategies. The separate 25-point comparison study excludes trades with different initial risk.

The December 16 development replay used independent sampled books and simulated fills. Practice uses a separate worker book, broker brackets and dispatch checks. Results can differ. Review new sessions separately from development data, compare net results after fees and check missing observations before changing one rule at a time. The small exploratory sample does not establish profitability.

## Wall reclaim history

Open **Bot → Evaluation history → Wall reclaim history** and select a New York date. The CSV includes the full selected day even when the table is filtered. Times ending in `_utc` are ISO timestamps. Numeric event times are Unix seconds. Group rows by strategy version, direction, time, strike and option type. Compare similar setups on new days before changing a rule.

The worker saves approaches and touches as they happen. Each row links the frozen wall and its publication time to the book, confirmation or skip reason, trade checks and any order attempt. The 126-second wait has a separate observer that cannot submit orders, change the wait or mark a wall as used. The log covers setups detected by the running strategy in its entry window. It cannot reconstruct unobserved approaches during downtime, unavailable inputs or before installation. Missing evidence, input interruptions and unresolved orders deserve review before scoring a session.

Practice results come from verified fills and the runner's fees and commission basis. An acknowledgement alone is unresolved. For every observed two-point return, including weak, wide, repeat and blocked signals, a separate simulation buys at the ask or sells at the bid with one extra adverse tick per fill. It uses the first sampled quote at least 250 ms later, triggers on the executable side at the saved stop, target or session cutoff, then applies the same exit delay. Each fill must arrive within two seconds. The new model is recorded as `mnq-sampled-v2`. The estimate deducts $1.22 per round trip. A gap or interruption leaves the path unscored. Unfinished approaches have no hypothetical entry. Overlapping simulations are individual comparisons and cannot be summed as portfolio returns.

If an approach starts during the wait, the observer follows it for its original 30-second window even if the wait expires. It stays a skipped setup. Only a new approach detected by the strategy can trigger a trade.

The visible history refreshes every three seconds for today and every 15 seconds for earlier dates. The last recorded event shows when the worker observed it. Quiet periods normally have one observation pulse per minute. If the oldest pending write has waited three seconds, the page shows the number of unsaved events and their oldest wait. A continuous input outage counts once, even when the cause alternates between a reset and an unavailable book.

The API returns committed records for one day, account and configuration. A bounded background queue writes to `topbot-reclaims-v1/<owner hash>/setups.sqlite3` under the market cache. The writer reuses owner-specific SQLite connections and commits up to 256 ready events at a time with full synchronization. Each setup stage keeps its first record. The queue drains at graceful shutdown. Lost events, storage errors and gaps between observation pulses surface in history. Abrupt outages can lose queued events. A full-cache snapshot covers this file when run. Verify off-device receipt separately from execution backups.
