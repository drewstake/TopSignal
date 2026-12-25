# TopSignal engineering and product audit

24 December 2026 · commit `0bbc45c` · review only: no repository, host, database or account state was changed

**How to read this.** Every finding is tagged with how sure I am:

- **Confirmed** – read in the code and either reproduced offline or followed end to end.
- **Hypothesis** – plausible from the code, but needs host telemetry or a provider check.

Measurements come from your offline recordings (26 sessions, 30 Oct – 4 Dec 2026) run through the repository's own modules on the development PC. They are not peteamdpc performance figures. I did not open the app in a browser or contact any provider account.

Path shorthand: `svc/` = `backend/app/services/`, `term/` = `frontend/src/pages/terminal/`, `bot/` = `frontend/src/pages/bot/`.

---

## 1. Executive summary

**The foundations are better than most private trading systems.** The independent recorder, explicit gap marking, idempotent order submission, immutable releases and honest "partial" labels are all worth keeping. Nothing I found corrupts execution state in the current practice setup, so there is no Critical finding.

**The weak layer is the last one: what reaches your eyes.** The recorder keeps every print and book change. The Terminal then samples, drops or relabels part of that data, and does it most at 09:30, 10:00 and on news.

The five conclusions that matter most:

1. **Live candles understate highs and lows.** The price stream sends only the last price every 250 ms. Replaying 19 full sessions, 64% of one-minute bars in the median session missed at least one point of true range while live, and 24% missed two or more. (Finding 1)
2. **Several "signals" are mostly artefacts of how they are sampled.** Breadth divergence fires on 62% of breaks even when every stock moves in perfect lockstep with MNQ. The SPY "confirmation" badge would appear on about 85% of touches in a random walk. (Findings 3, 5)
3. **The kill switch is not dependable.** It has no button in the current UI. It cancels protective stops before closing the position, and it can lock itself out for five minutes when the broker is slow. (Finding 7)
4. **If the host fails while you are away from the screen, nothing tells you.** At the same time, roughly half of recorded release activations happened during the New York session, with a median API outage of about 50 seconds each. (Findings 8, 9)
5. **You are already receiving better data than you display.** ProjectX sends a gap-free trade sequence number, and the session's exact volume at every price, on connect. Both are currently thrown away. (Section 5)

**The uncomfortable one.** I found no evidence of a tradable edge in the order-flow measures you compute. Order-flow imbalance explains price *while it moves* (rank correlation 0.69 over 10 seconds), but its forecasting value over the next 5–60 seconds is close to zero and far below cost. TopBot's 10% book-imbalance fade shows no measurable edge in either direction. Your own 6 December study reached the same answer. So the Terminal should aim to show *what is happening, where, and how unusual it is*. It should not point arrows.

---

## 2. Architecture as it actually runs

```
 PROVIDERS                         peteamdpc (one Windows host)                             VIEWING PC
 ─────────                         ────────────────────────────                             ──────────

 ProjectX market hub ──┬──────────► RECORDER (own scheduled task, priority 4)
 (trades, depth,       │              every trade / quote / depth event
  quotes)              │              └─► D: depth-recordings-v1  (~0.9 GB/session, checksummed)
                       │                        │
                       │                        ▼
                       │            HEATMAP DERIVER (child process) ─► heatmap SQLite
                       │
                       │      ┌───── API PROCESS: one Uvicorn, one GIL ─────────────────────┐
                       ├─────►│ display hub ─► book + trade queues (512) ─► SSE streams ────┼──┐
                       ├─────►│ TopBot hub  ─► own book copy ─► bot worker thread ──┐       │  │
 ProjectX REST ◄──────►│◄────►│ candles, contracts, accounts, orders  ◄─────────────┘       │  │
 (bars, orders)        │      │                                                             │  │
 Webull MQTT + HTTP ───┼─────►│ QQQ tape · option prints · chains · 8 stocks · context      │  │
 Public HTTP ──────────┼─────►│ QQQ/NDX/SPY/SPX/VIX chains and index quotes                 │  │
                              │ progress recorder · studies · history sync · GEX            │  │
                              └───────────┬──────────────────────────────┬──────────────────┘  │
                                          ▼                              ▼                     │
                               PostgreSQL (C:, sole              SQLite / WAL stores (D: HDD,  │
                               execution authority)              shared with recorder)         │
                                                                                               │
 Discord ◄──────────────── from the API process (bot fills and scanner headlines only)         │
                                                                                               │
       PowerShell supervisor ─ probes /health, restarts API + static server together           │
                                                                                               ▼
                                                              SSH tunnel ─► browser at 127.0.0.1:4173
                                                              price SSE  ─► 250 ms timer ─► live candle
                                                              depth SSE  ─► 250 ms store ─► 200 ms paint
                                                              trades SSE ─► in-browser tape (60,000 rows)
                                                                              └► delta, CVD, footprint, profile
                                                              REST polls ─► options 6–30 s, context 2 s, SPY 1 s
```

Three properties of this design drive most of the findings:

- **One Python process does everything except recording and heatmap derivation.** Display streams, about a dozen collectors, the bot worker and exit management share one interpreter lock.
- **Session analytics live in the browser.** Delta, CVD, footprint and volume profile start from zero on each page load, although the server has recorded the whole session.
- **The recorder's disk is shared.** It is a hard drive that also takes roughly ten forced commits per second from the option and context archives (calculated from code constants).

**Live path delay from code alone.** Price: up to about 500 ms of deliberate waiting. Book: about 450 ms. Tape: about 300 ms. QQQ options: about 16 s plus build time. On top of that, your recordings show a typical provider-to-host lag of 270–470 ms, although the host clock error in Finding 21 blurs that number by tens to hundreds of milliseconds.

---

## Dates to watch

| When | What |
|---|---|
| Sun 27 Dec and Sun 3 Jan, 18:00 ET | Previous high/low disappear (Finding 16) |
| Mon 28 Dec, until 16:00 ET | Native NQ gamma would still use the 23 December chain (17) |
| Mon 4 Jan | Holdout study starts; land or version any wall change first (4) |
| Around 20 Jan – 23 Feb | Public chain archive fills and index reads stop (12) |
| Late Jan – Feb | Session-flow cache fills (24) |

---

## 3. Findings

Severity is about effect on trading or operation. Effort: **S** = under a day, **M** = a few days, **L** = a week or more. Where no separate benefit or risk is listed, the benefit is removing the stated impact and I see no notable risk. Severity also sets priority; the order of work is in Section 11.

### High severity

#### 1. Live candles lose true highs and lows — Confirmed
- **Where:** `svc/projectx_market_price.py:177-186`; `bot/BotSignalChart.tsx:1727-1789` and `1394-1520`; `bot/botChartData.ts:384-437`
- **What happens:** the server sleeps 250 ms and then emits only the newest price. Any wick inside that window never reaches the chart. The browser then adds its own 250 ms timer.
- **Evidence:** I applied the same 250 ms rule to 7,410 regular-session one-minute bars.

| Range missed while live | 1-minute bars (median session) | 5-minute bars |
|---|---:|---:|
| at least 1 tick | 99% | – |
| at least 1 point | 64% | 76% |
| at least 2 points | 24% | 30% |
| worst single bar per full session | 5 to 17 points | – |

- **The correction path is unreliable.** The REST bar replaces the live one only if a *browser* timestamp is older than a *server* timestamp (`BotSignalChart.tsx:1496-1503`). In simulation, a browser clock 300 ms fast rejected 8 or 9 of every 9 corrections. When a correction is accepted, it replaces the bar instead of keeping the wider range.
- **Also wrong until corrected:** a new bar opens at the previous close, not at its first trade, and volume starts at zero.
- **Impact:** a sweep of a level by one or two points can be invisible at the moment you are judging it.
- **Fix:** stream a small bar update (bucket, first, high, low, last, volume, sequence) every 100–250 ms, computed from every print. Merge REST bars field by field: widest range, provider volume. Ignore browser time.
- **Benefit:** forming candles match the provider. **Effort:** M. **Risk:** late prints near the bar boundary; assign by provider time.
- **Verify:** replay a recorded session through the stream and compare each bar at close with the provider bar. Target: 0 ticks of difference.

#### 2. The tape throws away its whole backlog in the busiest seconds — Confirmed
- **Where:** `svc/projectx_market_trades.py:25-46` and `86-129`; queue size 512 in `svc/projectx_order_book.py:333` and `svc/short_signal_research.py:117-156`
- **What happens:** at most 256 prints leave per 100 ms. When 512 are waiting, the queue discards *all* of them, not just the excess.
- **Evidence:** replaying recorded arrival times, 24 of 26 sessions lost prints, with a median of 4,096 per session. Running three sessions through the repository's own queue class lost 3,072, 3,072 and 5,632. The losses cluster around 08:30, 09:30, 10:00 and 15:50.
- **Impact:** small as a share of prints (0.14%), but it lands on the seconds that matter. Delta, CVD, footprint and profile are then marked "Partial" for the rest of the session. The flag is honest; the data is still gone.
- **Fix:** drain the full queue each cycle, raise the bound to 8,192, and drop only the oldest on overflow.
- **Benefit:** in the same replay, zero prints lost. **Effort:** S. **Risk:** slightly larger bursts to the browser.
- **Verify:** the replay above as a regression test, plus the sequence check in Section 5.

#### 3. "Breadth divergence" and "N/8 held" mostly measure delay — Confirmed
- **Where:** `svc/context_participation.py:125-175`; MNQ source published every 5 s or more at `backend/tools/record_market_depth.py:227` and accepted up to 7 s old at `svc/qqq_collector.py:132`
- **What happens:** the stocks are sampled every second but MNQ arrives up to seven seconds late. By the time the MNQ break is noticed, each stock's "prior range" already contains its own breakout. It then looks as if the stock held.
- **Evidence:** in a simulation where every name moves in exact lockstep with MNQ, so true divergence is zero, 62% of breaks and 42% of reclaims were flagged divergent. With time-aligned data the rate is 1%. I re-ran this and got the same result.
- **Impact:** it invites you to fade a fully confirmed break.
- **Fix:** hide the flag now. Then read MNQ from the depth session already in the same process, and freeze stock ranges at the previous MNQ mark.
- **Effort:** S to hide, M to fix. **Risk:** needs a contract check on the second MNQ source.
- **Verify:** add the lockstep case as a test with a 2% ceiling.

#### 4. QQQ gamma walls can move because data went missing — Confirmed
- **Where:** `svc/qqq_levels.py:271-341`; compare the 90% coverage rule that SPY already has at `svc/spy_study.py:93-120`
- **What happens:** contracts with quotes older than 15 s are skipped, but walls are published as long as *one* call and *one* put per expiry are fresh. Missing data near the money hides only the flip.
- **Evidence:** making just the top call stale moved the reported call wall from 630 to 632, about 83 MNQ points. Two fresh contracts out of 162 were still enough to publish.
- **Second problem:** same-day rank 1 naturally drifts to the strike nearest price. In a synthetic chain with fixed open interest it was within $1 of spot 35–39% of the time at 10:00 and 92% at 15:30, with call and put walls on the same strike 41–81% of the time. There is no hysteresis, so it flickers.
- **Mitigation already present:** the one recorded window I have shows 99.7% median coverage. The risk is in stressed moments.
- **Fix:** require 90% coverage within 1% of spot per side, or show "Coverage n%" and keep the last good wall greyed. A challenger strike should lead by 10–15% for 60 s before taking rank 1.
- **Effort:** S. **Risk:** walls occasionally go grey; that is the point.
- **Verify:** drop random contracts from recorded chains and count false wall moves.

#### 5. The confirmation badges confirm almost anything — Confirmed
- **Where:** `svc/wall_reaction.py` (`RETURN = .05`); `svc/context_options.py:308-346`; `svc/webull_context.py:313`
- **Evidence:** a five-cent return after a touch counts as a SPY reaction. In a random walk with no levels at all, 85% of touches earn the badge within 30 s, and 39% earn it in *both* directions. The "◆ overlap" marker, described as agreement with an "independent" model, matches a neighbouring strike by chance about 20–24% of the time.
- **Impact:** false confidence at exactly the moment of entry.
- **Fix:** remove the badge. If you keep the idea, scale the threshold to recent volatility and print the random-walk base rate beside it.
- **Effort:** S. **Verify:** shifted strikes should badge far less often than real ones.

#### 6. NDX gamma totals change when nothing changed — Confirmed when displayed
- **Where:** `svc/context_options.py:41,189-194,458`; `svc/public_indices.py:119`
- **What happens:** NDX walls, flip and net gamma are computed on a rotating sample of expirations. On an unchanged synthetic book, net gamma swung from −$647M to +$1,754M as the sample rotated.
- **Impact:** a sign change in net gamma reads as a regime change when only the sample moved.
- **Fix:** compute only on a fixed expiration set and withhold the figure until that set is complete.
- **Effort:** S–M. **Risk:** the figure appears later in the morning.
- **Verify:** rotate a frozen chain through the collector; the total must not move.

#### 7. The emergency flatten path has three separate defects — Confirmed
- **No button.** The only UI that calls it is `bot/BotWorkspace.tsx`, which no route loads. The runbook still tells you to click it (`docs/windows-24x7-operations.md`, section 8). The visible control, "Stop new entries", leaves the position open.
- **Stops go first.** `svc/bot_service.py:13350-13526` cancels every order, re-reads, then closes. If the re-read, position read or close fails, it returns with the position open and *no stop*. I confirmed this in the code; an offline fake-broker run reproduced all three cases. The bot's own flatten path does it the safe way round.
- **It can lock itself out.** The switch waits for a row lock that the exit manager holds during a series of broker calls. The lock timeout is 5 s, while each broker call may take 20 s. If it times out after recording intent, a five-minute lease makes retries reply "already in progress" when nothing is running.
- **Impact:** the tool is weakest when the broker is slow, which is when you would reach for it.
- **Fix:** cancel entry orders only → close → verify flat → cancel the rest → verify again. Record intent without the account lock. Release the lease on any failure before the first broker call. Then put the button on the routed page.
- **Effort:** M. **Risk:** order of fixes matters: repair it *before* exposing it.
- **Verify:** turn the three failure cases into tests, plus a PostgreSQL test holding the lock for 10 s.

#### 8. No failure of the host reaches you — Confirmed
- **Where:** `docs/windows-24x7-operations.md:461-465, 518-520`; `scripts/run-production.ps1:561`
- **What happens:** problems are written to local logs. Discord receives only bot fills and scanner headlines.
- **Impact:** a dead recorder costs a session you cannot buy back. A dead exit manager removes the session close and daily loss guard, although the broker-side stop stays.
- **Fix:** the viewing PC already probes the host about every 10 s in `scripts/maintain-host-connection.ps1:123-141`. Add a Windows toast and a Discord message after two failed probes, plus one "all green" message at 09:15 ET. The absence of that message is itself the alarm.
- **Effort:** S. **Risk:** alert fatigue, so alert on state changes only.
- **Verify:** stop a test instance and time the alert.

#### 9. Releases go out during the New York session — Confirmed
- **Evidence:** release receipts show 55 activations in the periods covered. Of those, 29 were between 09:30 and 16:00 ET, and 14 of the 55 failed. In my separate check of the 36 receipts that recorded availability, 18 fell in regular hours with a median API outage of 52 s and a worst of 88 s. On 23 December, activations took the API down for about 11 minutes in total during the session.
- **Where:** nothing in the ship scripts checks the clock. The flat check covers only accounts with a bot configuration (`scripts/release-host.py:326-377`), so a manual XFA trade is not considered.
- **Impact:** a blind Terminal mid-trade, interrupted bot exit management, and a tape that restarts as "Partial".
- **Fix:** default to `--prepare-only` from 08:25 to 16:05 ET with an explicit override. Include every monitored account in the flat check.
- **Effort:** S. **Trade-off:** slower iteration; stage by day, activate after 16:05.
- **Verify:** a test that a ship at 10:00 ET stages but does not activate.

#### 10. "Practice only" may include funded accounts — gate Confirmed, exposure Hypothesis
- **Where:** `svc/bot_service.py:150, 12744-12769`; `svc/bot_risk.py:117-141`; start control in `bot/TopBotStrategyPanel.tsx`
- **What happens:** the only test is ProjectX's `simulated` flag. The name backstop matches LIVE, LFA, BROKERAGE and FUNDED LIVE, but not XFA or Express. ProjectX defines the flag only as simulated versus live. Express Funded accounts trade in a simulated environment, so they may well report `true`.
- **Scenario:** you select an XFA, click "Start practice bot" (one click, no confirmation) and it routes. If that account leads a copy group, the followers may copy it.
- **Fix:** require the flag *and* an explicit allowlist of practice account IDs. Fail closed. Apply it to entries only, never to exits.
- **Effort:** S. **Verify:** compare the stored flag with account type for your accounts. That one lookup settles the hypothesis.

#### 11. Depth history since early November may exist on one disk — design Confirmed, current state Hypothesis
- **Evidence:** the last documented full off-device copy and restore was 4 November (5.56 GB). `docs/topbot-market-archive.md:338-343` still says to leave recurring pulls disabled. The receiver holds both a backup and a restore tree under a 250 GB cap, so it can cover only about 120 GB of a 250 GB source budget (`stream_market_backup.py:32, 1057`).
- **Impact:** one failed hard drive loses every session since. ProjectX does not sell depth history.
- **Fix:** nightly pull of new sealed segments only; they are immutable and already hashed. Replace the second full tree with hash checks and a sampled replay.
- **Effort:** M. **Risk:** backup reads compete with the recorder, so keep the current pacing.
- **Verify:** newest receipt under 36 hours old, and a quarterly clean restore.

#### 12. A full archive switches off the live feed — mechanism Confirmed, dates estimated
- **Where:** `svc/webull_tape.py:33, 262-286, 427`; `svc/public_indices.py:18-40`; `svc/qqq_collector.py:404-420`
- **What happens:** when the QQQ tape reaches its 8 GiB cap, the write error escapes into the stream loop, which reconnects and fails every minute. When the Public chain archive reaches 64 GiB, index reads stop while the status dot stays green.
- **When:** at the documented growth rate, the Public cap lands between about **20 January and 23 February 2027**, inside your holdout study window.
- **Fix:** an archive failure must never raise into a feed loop. Rotate files monthly and show days remaining.
- **Effort:** S to decouple, M to rotate. **Verify:** tests with a tiny page limit that assert the feed stays subscribed.

### Medium severity: what the screen shows

#### 13. After every connect, the order book shows a fragment labelled "Live" — Confirmed
- **Where:** `svc/projectx_order_book.py:85-127`; same rule in `backend/tools/depth_book.py`
- **What happens:** ProjectX sends a reset, then a full snapshot whose rows carry the empty timestamp `0001-01-01`. The code rejects anything older than the reset, so all of it, about 200 levels, is dropped.
- **Evidence:** replaying the 1 December 18:52 connect, the live code held 7 bids × 10 asks after 0.6 s; the provider had sent 99 × 100. After 15 s it held 63 × 43. In active hours it heals within 1–5 s. Large, quiet levels return last.
- **Fix:** after a reset, accept empty-timestamp rows using the reset's time. Until then show "Rebuilding". **Effort:** S. **Verify:** replay the recorded connects; expect about 100 × 100 at once.

#### 14. The "Large" tape misses almost every large order — Confirmed
- **Where:** `term/Flow.tsx:28-36`
- **What happens:** the filter applies to single fills, and 97% of regular-session prints are one contract.
- **Evidence:** in eight minutes at the 24 November open, 69 prints were 10 lots or more. Grouping prints with the same timestamp and side gave 1,271. The largest print was 44; the largest group was 114.
- **Fix:** group by timestamp and side; show total, price range and fill count, labelled "grouped". **Effort:** S. **Limit:** two different orders can share a timestamp.

#### 15. Volume profile, footprint and CVD describe your browser session, not the market's — Confirmed
- **Where:** `term/market.ts:71-203`; `term/Flow.tsx`; chart lines in `term/options.ts:235-238`
- **Evidence:** I measured how much history the 60,000-print buffer holds: about 5 minutes at 09:45 and 7 minutes at 10:30. So the 15- and 30-minute windows cannot fill in the morning. For a page opened at 09:15, the 11:00 value-area low was wrong by 40–370 points across five test days, and on one day the POC was off by 553 points.
- **Impact:** the chart lines say plain "POC / VAH / VAL"; the caveat sits only in the detail text.
- **Fix:** seed from the server (Section 5). Until then, label the lines "since HH:MM". Anchor CVD at 18:00 or 09:30 instead of the window's left edge. **Effort:** M.

#### 16. Yesterday's high and low vanish after a holiday — Confirmed, **due this Sunday**
- **Where:** `bot/heatmapHistory.ts:139-150`; `term/market.ts:299`
- **What happens:** the lookback skips weekends but not holidays, so it reads a closed day and finds nothing.
- **When:** the sessions opening **Sunday 27 December** and **Sunday 3 January** at 18:00 ET. I reproduced both: zero prior bars, against 276 for a normal Monday.
- **Fix:** step back until a session with bars is found. **Effort:** S.

#### 17. Expired gamma walls stay on the chart overnight without a label — Confirmed
- **Where:** `svc/qqq_collector.py:321-350`; `term/options.ts` `wall()`
- **What happens:** after 16:00 the server keeps sending the last walls with status "closed". The Bot chart prefixes them; the Terminal label still reads "QQQ Call wall".
- **Related:** the native NQ panel shows the age of the *mark*, not the date of the *chain*. The 24 December chain was rejected, so the 23 December chain would serve until 16:00 on Monday 28 December.
- **Fix:** put CLOSED and the chain date in the label, and drop same-day expirations after the close. **Effort:** S.

#### 18. A refused chart refresh looks like a fresh one — Confirmed
- **Where:** `backend/app/main.py:2700-2712`; `bot/BotSignalChart.tsx:1093`
- **What happens:** on any provider error, including a rate limit, the endpoint returns cached candles as a normal success.
- **Related:** the header's VWAP, volume and session range can freeze for up to about five minutes, because a partial bar counts as fresh until its bucket ends (`svc/bot_service.py:3670-3730`).
- **Fix:** return a "cache-fallback" marker and show it; let partial bars expire after a few seconds. **Effort:** S.

#### 19. The economic calendar exists but nobody sees it — Confirmed
- **Where:** `svc/market_events.py:98`, called only from `market_event_routes.py:35`; its page is not routed
- **What happens:** the feature was built, never refreshes itself, and appears nowhere. The FOMC entries carry a date but no time.
- **Impact:** for a prop account, being surprised by 08:30 or 14:00 is among the most expensive avoidable errors.
- **Fix:** refresh daily, add times, show a countdown in the Terminal header. **Effort:** S–M.

#### 20. Smaller display problems — Confirmed unless noted
| Problem | Where | Fix |
|---|---|---|
| The ladder's Δ column shows one 200 ms change, too brief to read. About a third of "removed" size is just levels scrolling out of the 100-level window | `term/market.ts:210-229` | Accumulate, and separate traded, cancelled and out-of-window |
| "Gross premium · 1m" adds chains polled at very different rates; changes reflect which contracts were polled | `ContextPanel.tsx:120-125` | Show QQQ alone |
| The volatility tile shows the implied volatility *of VIX options*. The real VIX is already fetched and hidden | `ContextPanel.tsx:114-119` | Show VIX and its 1- and 5-minute change |
| The sweep detector goes blind for five minutes after one bad MNQ mark, a QQQ reconnect or 09:30 | `context_participation.py:55-57, 180-184` | Keep MNQ history across those events |
| Zoomed out, a brief order looks like a standing wall | `tools/depth_heatmap.py` `_aggregate` | Fade by share of samples present |
| A crossed book during a volatility pause still reads "Live"; 112 of 5,395 frames on 4 December around 08:30 | no check in `term/` | Show "Crossed / possible halt" |
| "Bid peak / Ask peak" is the largest order at one instant | `term/options.ts:229-234` | Require persistence |
| An inactive contract may be drawn with the active contract's candles (**Hypothesis** on reachability) | `main.py:2577-2605`; `BotSignalChart.tsx:4043-4065` | Match contract, not symbol |
| Losses in sampled stock trades are not counted, so "Spike" reads low when busy | `context_stock_ticks.py:38, 125` | Judge cuts on raw rows |

### Medium severity: operation and reliability

#### 21. The host clock drifts and snaps back — Confirmed
- **Evidence:** provider-to-receipt lag climbs 35–40 ms per hour and resets every 7–8 hours. It reached 1.3 s on 1 December. On 2 December the wall clock stepped back 1.3 s while the monotonic clock did not.
- **Impact:** freshness gates of 0–2 s lose most of their margin, a backward step clears the derived book, and every latency figure is blurred.
- **Fix:** tighten Windows time polling, publish the measured offset, and detect reversals with the monotonic clock. **Effort:** S. **Verify:** sawtooth below 50 ms.

#### 22. A connected but silent feed is never re-subscribed — Confirmed gap, frequency unknown
- **Where:** `svc/projectx_order_book.py:970-980`. Any frame, including a ping, counts as life.
- **Fix:** no MNQ depth for 20–30 s in open hours means reconnect, with backoff. **Effort:** S.

#### 23. A failed REST lookup can stop a healthy recording — Confirmed
- **Where:** `backend/tools/record_market_depth.py:298-301`. The five-minute contract check runs inside the receive loop with no local error handling.
- **Fix:** run it beside the loop; keep the current contract on failure. **Effort:** S.

#### 24. Two capped caches fail for good when full — Confirmed, reproduced
- **Depth history index:** `backend/tools/depth_history_index.py:16-18` has a 64 MiB cap and no eviction. It fills at about 18,000–37,000 segments; you had about 32,000 by 4 December. It then says "Retry shortly" forever. Probably failing already (**Hypothesis**).
- **Session flow cache:** `read_session_flow.py:158` has the same flaw and should fill around **late January to February**.
- **Fix:** evict old rows; treat a cache failure as "uncached". **Effort:** S.

#### 25. A frontend fault restarts the bot — Confirmed
- **Where:** `scripts/run-production.ps1:510-540, 604`. If the static file server exits, both children restart. Separately, `/health` is a synchronous route, so a busy thread pool can fail the probe and trigger the same restart.
- **Fix:** restart only the child that failed; make `/health` async. **Effort:** S.

#### 26. Reducing risk depends on things that should not be able to block it — Confirmed
- Turning off the live-routing flags also turns off exit management (`topbot_time_exit.py:230`).
- If the local audit journal cannot be written, closes and stop-tightening are withheld (`topbot_audit.py:127-133`). This is documented, but the loss of position checks is not.
- A slow broker call can cost the worker its lease and disarm the bot (`bot_worker.py:428-435`).
- An order attempt that never reached the broker can be cleared only by the kill switch, which has no button.
- **Fix:** separate "allow entries" from "allow reductions"; keep entries fail-closed and let closes proceed with a fallback log. **Effort:** M. **Risk:** touch exits only with the existing test suites as a gate.

#### 27. The bot shares a small thread pool with collectors — sharing Confirmed, starvation Hypothesis
- **Where:** `bot_worker.py:410, 440`. Five collector threads occupy the default pool permanently, and lease renewal uses the same pool.
- **Fix:** give the bot its own 2–3 threads. **Effort:** S.

#### 28. The Imbalance Study shows averages with no uncertainty — Confirmed
- **Where:** `imbalance_report.py:230-252`
- **Fix:** add a session-level interval and hide differences under 20 sessions. **Effort:** S.

---

## 4. Terminal, component by component

| Component | Maths | Live | Trust | Useful to you? | What professional-grade needs |
|---|---|---|---|---|---|
| **Candles** | Closed bars right | Weak (1) | Medium | Essential | Exact forming bars, bar countdown, last price checked against bid/ask |
| **Order book** | Sizes right¹ | Good | Medium (13, 20) | High | Pulled, stacked and traded columns; "Rebuilding" and "Halt" states |
| **Heatmap** | Verified by your own raw rebuild | Good | High close up, less zoomed out | High | Fade brief orders; offer *maximum* size per column as Sierra does by default |
| **Footprint** | Sums right | Good | Partial after any gap | Low today | Diagonal imbalance, stacked zones, per-bar POC and delta, history on load |
| **Time & Sales** | Right | Good | Medium (2, 14) | Low today | Grouped orders, sweeps, adaptive size filter |
| **Delta / CVD** | Right for what it saw | Good | Low in the morning (15) | Medium | Session anchor, comparison with normal for this time of day |
| **Volume profile** | Minor value-area shortcut | Good | Low (15) | High once seeded | Full session, regular/overnight split, prior-day POC and value area |
| **VWAP** | One consistent 18:00 definition | Can freeze (18) | Medium | High | Add 09:30 anchor and bands |
| **Key levels** | Right | – | Breaks after holidays (16) | High but **off by default** | Prior regular-session high/low/close, settlement, open, initial balance, week open |
| **QQQ gamma** | Units and Greeks sound | ~16 s | Medium (4, 17) | Context only | Coverage gate, stable ranking, closed label |
| **NDX gamma** | Unstable sample (6) | Slow | Low | Low | Fixed set, or remove |
| **SPY on MES** | Coverage-gated | 1 s | Good | Medium | Drop the badges (5) |
| **Context / breadth** | Timing flaw (3) | 5–7 s behind | Low | Returns good, divergence not | Hide divergence, show real VIX |
| **MNQ + MES pair** | Right | Good | Good | Medium | One shared stream; second tab can stall (Section 6) |
| **Layout** | – | – | – | – | Show levels by default, gamma second. Add position, P&L, loss room, calendar and alerts, all absent today |

¹ The open question in your docs is settled by the recordings: on resting levels `volume` is the size and `currentVolume` is always 0. The single exception is 13 November, when 2.3 million rows carried `currentVolume = -1` and were wrongly rejected, leaving phantom levels. Stop gating on that field.

**Level names hide their definitions.** "Previous" means the whole 23-hour session. "Change" is measured from the 18:00 open, not from settlement. "OR" is 15 minutes. Put the definition in the label.

---

## 5. Valuable data you already receive and discard

These are the most useful discoveries of the review. Two separate passes over the recordings found the first two independently. ProjectX documents neither, so treat them as observed behaviour with a self-check, not as a contract.

**A. A gap-free trade sequence.** Every trade message has a `seq` field.
- In every window I checked it rose by exactly 1: 157,521 prints at the 3 December open with none skipped, and the same in every other window checked.
- Across the known 232-second outage on 1 December it jumped by 2,480. That is the exact number of prints missed.
- Your code dedupes on `tradeId`, a field that never arrives (`svc/projectx_market_trades.py:57-66`).
- **Use:** exact loss counts, exact dedupe after a reconnect, and a clean seam between history and live. **Caveat:** each provider gateway node has its own counter, so reset the check on connect.

**B. The full session volume profile, on connect.** Type 5 depth rows carry the *cumulative session volume at that price*.
- The snapshot on connect includes one for every tick of the session's range, 5,437 of 5,438 on 4 November.
- On 1 December, 302 of 354 prices matched the recorded tape exactly. The rest fit the 232 seconds your recorder had just missed.
- The code discards these rows (`svc/projectx_order_book.py:106-109`).
- **Use:** an instant, complete MNQ profile, and very likely MES too, which you do not record (untested). **Caveat:** one snapshot (13 November) was 4% short, so compare against the recorder and take the larger value per price.

**C. Pulled versus traded.** Those same rows are ordered against book changes, so traded volume can be subtracted from size reductions.
- In one eight-minute sample at the open, removed size was about 34% scrolling out of view, at most 12% traded, and 54% mostly cancelled.
- **Use:** a pull/stack column that means what it says.

**D. The recorder already holds full-session signed volume by minute and price.** It sits in the heatmap database's `trades2` tier. One read-only endpoint could seed signed profile, CVD and footprint on page load.

**E. Also unused:** real VIX, MNQ's premium to NDX cash, the full QQQ streamed tape as a cross-check on MNQ delta, one-second ProjectX bars for repairs, NQ trades over the same hub, and your own position samples, taken about once a second.

---

## 6. Performance opportunities

I found no evidence the host is overloaded on average. The risk is bursts: 1,250 events per second at the open is ordinary, and one recorded second reached about 9,300.

| # | Opportunity | Evidence (development PC) | Fix | Effort |
|---|---|---|---|---|
| P1 | Depth goes out as one message per price change, and each crosses the auth middleware | Send path costs 10–11% of a core per viewer at the open, 18% at the 99th percentile; 0.15% in 50 ms batches. The screen repaints only every 200 ms | Batch every 50 ms, keep all sequence numbers; later use pure ASGI middleware | S, then M |
| P2 | Any busy Python thread delays the live streams | With one busy thread, socket-to-callback p50 went from 0.14 to 31 ms; with a 0.5 ms switch interval, 0.32 ms. Synthetic | `sys.setswitchinterval(0.0005)`; later move QQQ builds to a child process | S, then M |
| P3 | TopBot rescans and re-sorts its whole book per event | 9–13% of a core | Maintain best prices and sums incrementally. **Requires exact replay parity**: it feeds decisions | M |
| P4 | Each live-bar refresh also makes one or two uncached contract searches | `main.py:2721-2775` | Cache five minutes, drop at roll; add one shared rate budget with the bot first | S, M |
| P5 | Browsers allow six connections per site; a pair view holds four | Two tabs can stall REST calls (**Hypothesis**) | One combined stream per page | M |
| P6 | About ten forced disk commits per second on the recorder's drive | Counted from constants | `synchronous=NORMAL` for market data only | S |
| P7 | Large snapshots use the slow encoder | 1,017 µs against 123 µs | Plain `json.dumps` | S |
| P8 | The whole 4,198-line chart component re-renders per tick | Needs React profiler | Split the live price from the chart shell | M |

**Benchmarks to adopt.** There is no end-to-end latency measurement today; the loop monitor only reports stalls of a second or more.

| Metric (09:30–10:00 ET) | Target | How |
|---|---|---|
| Host receipt → stream write, p95 | under 75 ms beyond intended throttles | Stamp provider, receipt and write time on each event |
| Event-loop delay | p99 under 20 ms, max under 250 ms | Sample every 50 ms |
| Trades lost, by sequence | 0 | Section 5A |
| Forming bar vs provider bar at close | 0 ticks | Replay test |
| Depth cost per viewer | under 15% of a core at the busiest 1% | Recorded replay on the host |
| Clock error | under 50 ms | Publish measured offset |
| Provider calls | under 60% of each limit with streams down | Count by route and caller |

---

## 7. What your data says about edge

I ran this because it decides which tools are worth building. Method: 24 regular sessions, one-second grid, features chosen before looking, results averaged by session. Mean spread was 0.52 points. A round trip costs about 0.61 points in fees plus that spread, so roughly 1.1 points.

| Measure | Explains the current move | Forecasts the next move |
|---|---|---|
| Order-flow imbalance, 10 s | 0.69 rank correlation | about −0.01 |
| Delta, 10 s | 0.49 | about 0 |
| Best bid/ask queue imbalance | – | 0.024 at 1 s, worth about 0.08 points; gone by 60 s |
| 80-level book imbalance | – | under 0.01 up to 60 s, worth about 0 points |
| 10% imbalance held 30 s (TopBot's default), 2,326 episodes | – | −0.87 ticks at 30 s, +1.75 ticks at 120 s; both ranges include zero |

This agrees with the published work. [Cont, Kukanov and Stoikov](https://ar5iv.labs.arxiv.org/html/1011.6402) find order-flow imbalance explains about 65% of same-window price change against 32% for trade imbalance. Those are contemporaneous results, not forecasts. [Queue imbalance](https://arxiv.org/abs/1512.03492) helps predict the next tick, less so for small-tick instruments, and MNQ is one.

**Limits:** five weeks, one regime, unconditional. It does not test order flow *at a chosen location*, which is what you trade and what nobody has measured here yet.

**Gamma levels.** Research supports dealer gamma as a short-lived *volatility* influence. I found no peer-reviewed test showing intraday gamma walls act as support or resistance on QQQ or NDX. One [vendor study of 3,723 SPY/QQQ walls](https://flashalpha.com/articles/gamma-expiry-research-spy-qqq-expiry-impact-walls-delta-backtest) found that distance from price explained most of the outcome. Your repo's own wall studies have no placebo strikes, so they cannot separate the two either.

**TopBot.** Neither live rule has a demonstrated edge, and your docs say so. At 25/25 points and $1.22 fees, break-even is 51.2%. Detecting a five-point win-rate edge takes about 770 trades, or roughly 190 sessions at four a day. The execution safety work is justified. The volume of studies built around an unproven entry is not. I would freeze both rules, write down a trade count and stop rule, and pause new variants.

---

## 8. New tools, ranked

**Observed** = a fact from the feed. **Estimate** = a statistic with error. **Interpretation** = a story; label it as one.

| # | Tool | Kind | Data | Trading value | Difficulty | Can it be validated? |
|---|---|---|---|---|---|---|
| 1 | **Decision strip:** position, average, open P&L, room to daily loss limit, bar countdown, next scheduled event | Observed | Have it: position samples, calendar module | Very high | M | Reconcile with broker |
| 2 | **Full-session profile:** regular and overnight, prior-day POC and value area, untested POCs | Observed | Arriving now (5B, 5D) | Very high | M | Sum equals exchange volume |
| 3 | **Level set with alerts:** prior regular high/low/close, settlement, overnight range, open, initial balance, week open; sound on touch | Observed | Have it | Very high | S–M | Exact |
| 4 | **Your own trade review:** each fill replayed on the recorded book, tagged by location, time and regime, with best and worst excursion | Observed, then Estimate | Have it: fills, positions, full depth | Very high | M–L | Your trades are the sample |
| 5 | **"How unusual is this?"** Volume, delta, spread, depth and range as a percentile for this minute of the day over 20 sessions | Observed | Recorder | High | M | Percentiles must be uniform out of sample |
| 6 | **Pulled / stacked / traded** columns and heatmap toggle | Observed net change; cancel share is an Estimate | Section 5C | High | M | Parts sum to net change |
| 7 | **Grouped orders and sweeps** on tape and chart | Estimate of one order | Have it | High | S | Groups sum to prints |
| 8 | **Effort versus result:** how far price moved against how far this much flow usually moves it, scaled by depth | Estimate | Recorder | High | M | Residual tested at named levels only |
| 9 | **Trading-conditions gauge:** spread, ten-level depth, expected slippage for your size | Observed | Have it | High around news | S | Compare with your fills |
| 10 | **Failed-auction tracker:** level broken, volume traded beyond it, time outside, return inside | Observed event; "trapped" is Interpretation | Have it | Medium–high | M | Compare with random nearby levels |
| 11 | **Refill at price:** traded size beyond what was displayed, with replenishment | Estimate | Section 5C | Medium | M | Weak without order IDs |
| 12 | **NQ alongside MNQ:** tape and imbalance from NQ | Observed; lead is unproven | Same hub; confirm entitlement | Medium | M | Measure the lead in recordings first |
| 13 | **Real VIX and MNQ premium to NDX cash** | Observed | Already fetched | Medium | S | Direct |
| 14 | **Gamma regime tile:** expected damping or amplification, no lines | Estimate | Have it | Medium | S | Against realised volatility |
| 15 | **15:30 context:** return since prior close | Estimate | Have it | Low–medium | S | [Published across 60+ futures](https://econpapers.repec.org/RePEc:eee:jfinec:v:142:y:2021:i:1:p:377-403) |

**Number 4 is the one I would bet on.** Generic order-flow signals look exhausted at your horizon. The unmeasured variable is you. You own a complete recording of the book around every trade since late October, which very few discretionary traders have. It can tell you which locations, hours and conditions carry your results.

**What not to build**
- **True iceberg or stop detection.** [Bookmap's version requires order-by-order data](https://bookmap.com/en/features). ProjectX gives totals by price, with no order IDs.
- **Spoofing or "institutional" labels.** The feed cannot support them.
- **Options sweep classification.** Webull's side codes are undefined and carry no exchange or condition codes.
- **VPIN.** [Independent testing](https://ideas.repec.org/a/eee/finmar/v17y2014icp1-46.html) found it a poor short-run volatility predictor.

### Validating a signal without fooling yourself
1. **Lock data.** Treat every session after 4 December as unseen. Keep the 4 January – 12 February holdout sealed.
2. **Register first.** Write down formula, direction, horizon, cost and pass rule, and log every variant tried. No such ledger exists today.
3. **Use receipt time**, and drop windows that cross a gap, reconnect or contract roll.
4. **Compare with placebos:** the same rule at shifted levels, matched for distance and time of day.
5. **Judge by session**, not by event, and require the lower bound to clear spread plus fees.
6. **Simulate fills** at 250 ms and 1 s delay, with targets needing a trade through the price.
7. **One look at the locked data.** If it fails, it needs a new registration.
8. **Expect low power.** At your observed daily variation, confirming ±$20 per session takes about 275 sessions. Markouts can *reject* an idea in weeks; profit alone cannot *confirm* one in under a year.

The best harness for this already exists but is not in version control: `trade-review-v1/mnq-all-20261206/*.py` sits in an ignored folder. Move the code, not the data, to `backend/tools/research/`.

---

## 9. Challenging the design

**Overengineered**
- The study, replay and probabilistic research code, about 15,000 lines around an entry rule with no edge. Retire `depth_validation`, `depth_model`, `depth_shadow` and the probabilistic v1–v3 tools after checking for shared helpers.
- The Context panel. Sweeps, absorption, overlap marks and summed premium look like insight and mostly are not.
- About 3,000 lines of unreachable frontend, including `BotWorkspace.tsx`, with about 1,900 lines of tests that still pass against it. The account-isolation tests cover that dead screen.
- `bot_service.py` at 15,826 lines, including 20 disabled legacy strategies and three different functions called `_ema_series`, where the last definition silently wins.

**Underengineered**
- Alerts, calendar, position and risk display.
- The last metre from server to screen: sampling, sequencing, batching, latency measurement.
- Session history on page load.
- Anything that answers "is this normal?"

**Single points of failure:** one host, one hard drive for all bulk history, one Python process for display and exit management, and one person who must notice. The last is the cheapest to fix.

**What I would worry about most if I traded on it daily:** not a crash, but the screen being quietly wrong or old while looking normal. Partial chains drawn as walls, stale candles returned as fresh, a fragment of a book labelled "Live", and a deployment landing mid-trade are all that same failure.

**Leave alone**
- The recorder's format, checksums, gap events and isolation from bot and browser.
- Order submission: record before sending, unique keys, and never resend an uncertain order.
- Stop that only tightens; restarts leave the bot disarmed; flat-only contract rolls.
- The rule that a finished bar never yields to a partial one.
- Gamma units, the QQQ-to-MNQ mapping and the flip's gating.
- The heatmap's treatment of unseen prices as unknown, not zero.
- Immutable releases with rollback, loopback access and the SSH tunnel. I found no material weakness in authentication.
- PostgreSQL. Nothing here needs new infrastructure, a rewrite or a paid feed.

**One rule to confirm with Topstep in writing.** Their [API page](https://help.topstep.com/en/articles/11187768-topstepx-api-access) requires trading to originate from your personal device and says a private server may record but not trade. Your order authority is a dedicated host you operate remotely. That may well be fine, but it is worth having in an email. The same page bars Live Funded accounts from the API.

---

## 10. Needs production telemetry or a provider answer

| Question | How to settle it |
|---|---|
| Do your XFAs report `simulated = true`? | One lookup of the stored flag by account type |
| Is the order-book-history page already failing? | Open it on the host |
| Age of the newest off-device backup and restore | Read the receipts |
| Real loop delay, thread-pool waits and lock-hold times | Telemetry in Section 6 |
| Actual overflow counts in production | Count gaps by session |
| Windows time configuration | Read it on the host |
| Disk latency under load | Log commit p95 per store |
| Do two tabs stall requests? | Browser network timing |
| Are `seq` and type 5 volume stable behaviour? | Ask ProjectX, and keep the self-check |
| Can the recorder's contract be drawn with another contract's bars? | Select an inactive contract in a test build |

---

## 11. Roadmap

**Before Sunday 18:00 ET, 27 December**
- Previous high/low after holidays (16)
- CLOSED and chain date on option walls (17), before Monday's open

**1. Critical correctness and reliability** – about one to two weeks

| Item | Finding | Effort |
|---|---|---|
| Desktop and Discord alerts, 09:15 all-green message | 8 | S |
| Release gate 08:25–16:05 ET, all accounts in the flat check | 9 | S |
| Emergency flatten: order, locks, then button | 7 | M |
| Practice account allowlist | 10 | S |
| One complete off-device backup and restore, then nightly increments | 11 | M |
| Archive failure can no longer stop a feed | 12 | S |
| Tape queue: drain fully, bound 8,192, sequence check | 2 | S |
| Accept the connect snapshot | 13 | S |

**2. High-impact quick wins** – about one week
- Coverage gate and stable ranking for QQQ walls (4). **Version the change or land it before 4 January**, because it alters what the holdout study records.
- Hide breadth divergence, SPY badges, overlap marks, summed premium and NDX net gamma (3, 5, 6, 20).
- Show levels by default, with definitions in the labels.
- Grouped tape (14), real VIX, bar countdown.
- Calendar countdown (19).
- Mark cached candles as cached (18).

**3. Performance and infrastructure** – about two weeks
- Exact live bars (1)
- 50 ms depth batches, thread switch interval, latency telemetry (P1, P2)
- Contract cache and shared rate budget (P4)
- Clock discipline, silent-feed watchdog, recorder lookup (21–23)
- Cache eviction (24), due before late January
- Separate restarts; dedicated bot threads (25, 27)

**4. Terminal and trading tools** – about four to eight weeks
- Full-session profile, delta and footprint on load (15, tools 2)
- Decision strip and level alerts (tools 1, 3)
- Pulled, stacked and traded columns (tool 6)
- "How unusual" percentiles and conditions gauge (tools 5, 9)
- Your own trade review (tool 4)
- Footprint imbalances

**5. Longer term**
- One combined stream per page
- Exit management in its own small process, separate from display and collectors, keeping the current lease and PostgreSQL authority
- QQQ chain building in a child process
- Effort-versus-result and failed-auction research under the Section 8 protocol
- Split `bot_service.py`, execution code last
- A one-time purchase of a few NQ/MNQ sessions of order-by-order data from [Databento](https://databento.com/pricing) to check the side labels and the refill estimate. New accounts get $125 of credit; confirm the cost first.

---

## 12. The ten changes I would make first

1. **Make failure reach you.** Toast and Discord alerts from the viewing PC, plus a 09:15 all-green message. *(8)*
2. **Repair the kill switch, then expose it, and add a practice allowlist.** Close before cancelling stops. *(7, 10)*
3. **Stop activating releases during the session by default.** *(9)*
4. **Get the depth archive off that one drive, and stop full archives killing feeds.** *(11, 12, 24)*
5. **Make the live tape lossless and provable** with a full drain and the provider's own sequence. *(2, 5A)*
6. **Draw true forming candles** from every print. *(1)*
7. **Start every page with the whole session:** book snapshot, profile, delta and footprint. *(13, 15, 5B, 5D)*
8. **Remove or gate misleading option and breadth signals.** Fewer lines, each with coverage and a date. *(3–6, 17)*
9. **Add the decision strip and level alerts:** position, loss room, next event, named levels. *(19, tools 1 and 3)*
10. **Turn the recorder on yourself:** a review of your own trades by location, time and conditions. *(tool 4)*

Items 1–4 protect you. Items 5–8 make the screen true. Items 9 and 10 are the ones most likely to change your results.

---

## Sources

**Providers:** [ProjectX real-time payloads](https://gateway.docs.projectx.com/docs/realtime/) · [ProjectX rate limits](https://gateway.docs.projectx.com/docs/getting-started/rate-limits/) (50 history calls per 30 s, 200 others per 60 s) · [TopstepX API access](https://help.topstep.com/en/articles/11187768-topstepx-api-access) · [Webull market data FAQ](https://developer.webull.com/apis/docs/market-data-api/faq.md) (quotes and snapshots combined about every 300 ms, so QQQ quote-based flow is already sampled) · [Webull option ticks](https://developer.webull.com/apis/docs/reference/option-tick.md) · [Public option Greeks](https://public.com/api/docs/additional-info/greeks) · [Databento Nasdaq Basic](https://databento.com/docs/datasets/xnas-basic) (not the full consolidated tape, so QQQ and stock volume here is partial)

**Platforms:** [Sierra market depth graph](https://www.sierrachart.com/index.php?page=doc/StudiesReference.php&ID=375) · [Sierra Numbers Bars](https://www.sierrachart.com/index.php?page=doc/NumbersBars.php) · [Jigsaw Depth & Sales](https://daytradr.jigsawtrading.com/dsparam.html) (signed pull/stack; processes every event and throttles only the paint) · [ATAS Big Trades](https://help.atas.net/en/support/solutions/articles/72000602332-big-trades) · [Quantower DOM Surface](https://help.quantower.com/quantower/analytics-panels/dom-surface) · [Bookmap features](https://bookmap.com/en/features)

**Research:** [Order-flow imbalance](https://ar5iv.labs.arxiv.org/html/1011.6402) · [Multi-level order flow](https://arxiv.org/pdf/1907.06230) · [Queue imbalance](https://arxiv.org/abs/1512.03492) · [Dealer gamma and fragility](https://abarbon.com/papers/gamma-fragility) · [Cboe on 0DTE market impact](https://www.cboe.com/insights/posts/volatility-insights-evaluating-the-market-impact-of-spx-0-dte-options) · [Intraday momentum](https://econpapers.repec.org/RePEc:eee:jfinec:v:142:y:2021:i:1:p:377-403) · [Deflated Sharpe ratio](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf)

**Browser:** [Six-connection limit for event streams](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events)
