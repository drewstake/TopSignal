# Webull and Public market context

Use **Terminal → Context** or press **8** while viewing MNQ or NQ. Overview
shows the basket, most recent break or reclaim, options positioning,
cross-market direction, VIX option IV and gross premium. Stocks, Sweeps,
Positioning, Flow and Health show the underlying observations. Hover for
units and assumptions. Customize saves independent summary visibility and
chart layers with the workspace. Chart → Layers also controls NDX gamma,
overlap diamonds and MNQ sweep markers. The new chart layers start hidden.

This is a private, observational study. Nothing feeds back into a decision,
filter, order or risk setting. See [model assumptions](context-options.md),
[sweep review and evaluation](context-research.md) and the existing
[QQQ and SPY studies](options-study.md).

## Production audit on December 22, 2026

The running host loaded the owner-bound Webull app credentials and existing
access token from sealed storage. Only the host performed signed market
reads. No credential values, account details, API bodies or new device
enrollment were needed. This establishes observed access, not a billing
statement. Only the owner's Webull console can confirm actual charges.

| Check on peteamdpc | Observed |
| --- | --- |
| QQQ and SPY | One-deep bid/ask, snapshots and individual trades. After-hours ticks reached 19:59:59 and 19:59:58 ET respectively. The QQQ SQLite tape independently returned 2,243 quotes and 532 ticks for 19:00 inclusive through 19:15 exclusive. |
| NVDA, AAPL, MSFT, AMZN, GOOGL, META, AVGO, TSLA | All eight had snapshots and individual trades, including postmarket trades through the final minute before 20:00 ET. |
| NDX, NDXP, SPX, SPXW, VIX, VIXW, QQQ, SPY | Listings, zero-delay option snapshots and individual trades. Request the underlying for contract discovery. The PM/weekly root appears in the contract. Sampled one-minute bars returned for NDXP, SPXW, SPY, QQQ and VIXW. |
| Extended option hours | SPXW quotes advanced from 21:01:56 to 21:02:10 ET. SPX, SPXW and VIX prints had evening timestamps. Sampled NDXP and ETF options remained on afternoon quotes. Some VIX strikes had very old quotes. Check each timestamp. |
| Additional successful reads | 200 records from the most-active screener, paged sector rankings and five NVDA capital-flow records. SPXO contracts also appeared. These are audit findings only. Opening-settled series with unverified conventions, vendor flow buckets and changing universes are excluded from the study. |
| Missing coverage | Stock snapshots returned INVALID_SYMBOL for NDX, SPX and VIX. No direct index level is inferred from a stock ticker. Multiple depth levels returned 417 ILLEGAL_PARAMETER. Overnight equity quotes, stock footprints and MNQ futures snapshots returned 403 MARKET_DATA_NOT_SUBSCRIBED. The NOII probe was inconclusive (400). |

[Webull's permission table](https://developer.webull.com/apis/docs/market-data-api/faq/)
matches Nasdaq Basic and OPRA Real-Time Non-Display coverage. Depth needs
TotalView. Overnight, futures and [order flow](https://developer.webull.com/apis/docs/market-data-api/overview/)
require their respective additional permissions. [NOII](https://developer.webull.com/apis/docs/reference/get-noii-snapshot/)
also calls for TotalView. None is required to operate this sample. MNQ comes
from the existing independent ProjectX recorder. Additional symbols could
fit within one [subscription request](https://developer.webull.com/apis/docs/market-data-api/faq/).
Keep these eight stable for research until a wider constituent history,
point-in-time weights, observed drop rates and backup capacity are reviewed.

## Capacity and connections

The owner upgraded the market-data plan on December 23, 2026. The console
shows five connections, 500 symbols and 1,500 HTTP requests per minute.
On peteamdpc four temporary connections joined the existing one. The
provider accepted requests covering 490 additional distinct stock symbols
alongside the existing ten. Each temporary client received quotes during
the short sample. Delivery of all 500 was not established. During this test
the original stream stalled. The QQQ tape shows approximately 37 seconds
between quotes and 42 seconds between trades around 09:58 ET. The watchdog
restored it and the temporary clients were closed. Avoid live saturation
tests. A subscription acknowledgment alone cannot prove continuity.

[Webull streaming](https://developer.webull.com/apis/docs/market-data-api/data-streaming-api/)
lists up to five connections per key. The [FAQ](https://developer.webull.com/apis/docs/market-data-api/faq/)
specifies one device for equity data and 100 symbols per request. During
the first switch at 10:13 ET the second socket received the basket while
QQQ went quiet. Resubscribing QQQ restored it and the basket stopped.
The release guard returned to the previous version after an independent
recorder connection error. Keep QQQ alone on the only active MQTT session
with TLS, unique IDs and a 30-second keepalive. Do not retry parallel
subscriptions on this live key. Missing events cannot be reconstructed.

SPY and the eight stocks use separate HTTP sessions for batch snapshots
and recent trades. On peteamdpc a single stock snapshot request returned
all nine names with timed bid, ask and last prices. Each observation uses
the freshest valid price and prefers a checked midpoint on a tie. Poll
up to twice per second. Rotate trade requests at up to 270 per minute,
roughly once every two seconds per symbol during an ordinary rotation. The first 161 seconds of HTTP
collection had eight full 200-row stock windows. The host verified 1,000
rows on NVDA and SPY. Use 1,000 during the first 15 and last ten regular
minutes, through the following 15 minutes and for 90 seconds after a
stock returns 100 or more new trades during regular hours. Count back
from the equity close, including 13:00 ET on a short day. A transport
failure preserves the per-symbol busy deadline and watermark.
Keep NVDA, AAPL, MSFT and AVGO at 1,000 during regular hours. Use 500
for the remaining quiet names and 200 outside the expanded windows.
In the first two minutes NVDA gets three turns per eleven starts.
If at least 600 new NVDA prints arrive at over about 1,050 per second,
shorten its interval to three starts for five seconds during that opening
window. After the first two minutes a full response or 600 new trades
gives the latest busy name an extra turn for 30 seconds. Every ordinary
turn remains in order. Check the other symbols for slower visits and
freshness losses during a burst. No additional request budget is used. Only trades
within three seconds and in the active session qualify. A per-symbol
millisecond watermark filters overlap. Late additions at the same timestamp
can be missed. Count each received batch once even if the corresponding
price already arrived by snapshot. The observer has a separate bounded
basket queue. QQQ receives no HTTP writes into its tape. US option inputs
continue over HTTP.

[Production limits](https://developer.webull.com/apis/docs/rate-limits/)
apply by key and endpoint. Budget in rolling starts per 60 seconds, including
failures and retries. The Health table shows partitions separately.

| Endpoint | Published ceiling | Protected primary target | New target |
| --- | ---: | ---: | ---: |
| Option snapshots | 300 | 270 | 24 |
| Option trades | 300 | 270 | 24 |
| Contract directory | 60 | 48 | 8 |
| Non-display subscribe | 300 | 48 QQQ | 0 |
| Stock depth | 300 | 120 SPY | 0 |
| Stock snapshots | 300 | 0 | 120 batched |
| Stock trades | 300 | 0 | 270 rotated |

The process has one scanner per role. Each auxiliary partition has its own
spacing and cannot borrow primary starts. All callers on a throttled route
share its cooldown, at least 60 seconds after HTTP 429. The scanner retries
short transport errors, 408 and server failures once on high-rate routes.
Every retry uses normal admission, a new UTC timestamp, nonce and signature.
Slower partitions wait for the next scheduled read. A 403 pauses the
affected partition for at least five minutes. Explicit longer provider
delays take precedence. Context reuses QQQ core and wall quotes and
observed prints.

Market GET workers periodically check the sealed credential revision.
After HTTP 401, concurrent denials for one credential generation initiate
one reload. One signed market read probes recovery across the existing
workers after 0.5 seconds. Success releases the other callers. Further
denials wait 2, 5, 15, 30, 60 and then 120 seconds. No token creation,
verification prompt, clock change or stream reconnection is triggered by
a market GET. If denials persist, check Windows time, the rejection
category and the owner's [Webull token status](https://developer.webull.com/apis/docs/faq/).
The installed file does not record a live token expiration deadline.
Regular-hours snapshot targets per 12 available slots are five NDX, three
SPX and two each SPY and VIX. Trade targets are three NDX, four SPX, three
SPY and two VIX. Inactive routes yield their slots. Each batch samples up
to ten pairs. After discovery, seven stay near the search center and three
rotate. Every fourth selection can cover another expiration. Trade polls
favor recent volume changes and prints, with periodic oldest-read priority.
SPY and SPX each returned 1,200 prints in a single host request. Use that
depth there and 200 for NDX and VIX. Only the most recent minute enters
the sample. Full windows that fail to cross the previous execution time or
the live cutoff count as possible cuts. The frame records expanded polls
and recent rows beyond position 200 separately from committed trades.

For independently **confirmed** higher route limits, the protected host
settings `TOPSIGNAL_WEBULL_CONFIRMED_OPTION_SNAPSHOT_RPM` and
`TOPSIGNAL_WEBULL_CONFIRMED_OPTION_TICK_RPM` apply separately. The scanner
uses half the increase above 300 plus its current 24 starts, capped at 120.
Unset, malformed or out-of-range values keep the current budget. Webull
returned no quota headers on the sampled requests. The advertised 1,500
has not been verified by saturation or established for any single route.
The targets above total 1,202 starts per minute including reconnect capacity,
or 1,394 at the largest supported auxiliary settings. Health shows
the QQQ stream and HTTP basket separately. HTTP lag covers accepted
snapshots and the newest accepted trade in each batch. The three-second
freshness filter excludes stale basket data before those measurements. Confirm advancing messages and
archive commits on both paths. Host configuration follows the separate
reviewed procedure.

## Public index collection

The production observer shares the existing owner's Public session with
the QQQ and SPY studies. It never opens a new session or requests a Webull
socket. Index work waits through QQQ's primary and broad sweeps and reserves
300 ms before the next QQQ cycle or eligible SPY request. A busy Public
pacer skips the attempt. All routes retain the existing 150 ms account
spacing. Index work allows at most 120 starts per rolling minute and yields
at 360 total account starts in that period. These are local budgets.
The account still honors a provider throttle. After one, optional index
reads wait at least two minutes and respect any longer provider delay.

At selection and again at transport handoff, require current QQQ publications,
healthy snapshot and print polling, no pending Public archive write and no
active ETF recovery hold. During equity hours also require a current QQQ
stream quote, live SPY wall and eligible SPY midpoint. An unsuccessful
SPY refresh suspends optional reads even if the previous wall still qualifies.
Index coverage can therefore fall during disruptions. The existing Webull
flow workers keep their own partitions.

During the regular options session, refresh each active calendar every
five minutes. Request a combined cash quote when due during equity hours.
Prioritize the nearest NDX, SPX and VIX expiries after seven, nine and
twelve seconds respectively. Rotate through other active dates, oldest
attempt first. Actual intervals depend on ETF work and response times.
Public stops at the regular options close, including short sessions.
Webull retains its existing extended-hours windows and all print collection.

**Health** reports index request, error, throttle, yield and queue drop
counts. Yields include checks that found the ETF collectors busy. The
last Public cash and chain timestamps describe valid cash observations
and successful chain receipts. A visited date may have no usable rows.
Compare active source counts, paired contracts and wall timestamps in
**Positioning**. Check QQQ's own archive and SPY wall cadence separately.

## Recording and operations

The production API lifespan runs the observer even with no connected
browser or selected or armed bot. It requires the existing sealed credential
and independent recorder owner. The endpoint is authenticated, private,
owner-scoped and delivery-matched. A read requests no provider data.
An eight-second observer timeout removes all context. Individual quote,
basis, session and event deadlines apply separately. Health tracks actual
messages, heartbeat, missing equities, HTTP errors, retries, queue loss,
possible trade cuts and storage failures. The stream label covers equities.
SPX options can update over HTTP when equities are closed.

Under `TOPSIGNAL_DATABENTO_CACHE_DIR/webull-context-v1/<owner-hash>/`,
`status.json` records progress approximately every five seconds.
`context.sqlite3` uses WAL and full synchronous commits. Frames hold
compressed, normalized observations at roughly one-second intervals, plus
non-QQQ Webull option inputs when received. Public frames add fresh cash
marks with both clocks, accepted contract counts by chain receipt, source
counts and the modeled results. Full Public index responses stay out of the
archive. Exact per-contract Public replay requires separate evidence. In
memory the observer retains at most 32,768 current Public series per index,
a short comparison history and a separate queue of at most 12 responses.
The separate prints table preserves
first-observed recent executions for sampled non-QQQ contracts. Existing
QQQ archives remain independent. No raw response, credential, PostgreSQL
migration or cloud copy is involved.

### Diagnosing interruptions

When the dedicated QQQ tape and both primary Webull HTTP routes go
quiet together for over 2.5 seconds, or a primary snapshot or print
request times out or loses transport, defer auxiliary option work for
ten seconds from the latest detection. Optional Public index reads
also yield. QQQ can recheck a missed pair once locally during recovery,
within its existing cycle allowance. It still requires matching delivery,
current clocks, recorder quality and the original synchronization limits.
The independent MNQ task and dedicated QQQ socket keep their own lifecycles.

Compare `collection_host` in regular equity frames with the QQQ tape,
MNQ segments and provider times. These passive Windows measurements
include cumulative TCP retransmits, resets and segment counts by IP
version, available RAM and system CPU times. The busiest operational
Ethernet interface by unicast count contributes byte, error and discard
counters once, even when multiple filters mirror it. Difference samples
only over the same interface and uptime, allowing for 32-bit rollover.
The counters cover the host and cannot identify an individual provider.
CPU busy fraction is one minus the idle delta divided by the total delta.
Inspect `gap_timing` for request time including admission and retry,
plus the previous commit time. Context records saves taking at least
one second as `slow_save`. Allow roughly 7 MiB per full regular session
at 300 bytes per second in the existing capped Context archive.

The archived `mnq` field records the local status read duration, the
book validation result and, when available, the recorder's cumulative
reconnect and error counts and the ages of its last transport frame
and book sample. These come from the existing owner-checked reads.
An idle market may have heartbeats and no fresh book. The age of a
transport frame alone cannot establish that depth is current. A
reconnect label can also mean the two publication files disagree or
that the latest book predates a new connection. Check changes in the
counters and sealed segments before attributing an interruption.
At 130 bytes per second this adds at most about 11 MiB per day
before compression for typical readings in the same capped archive.

Inspect the existing compressed Context frames in receipt order. A
`collection_events` entry contains a route, internal reason, time and
numeric evidence. HTTP failures include status, elapsed milliseconds,
rolling starts, retry delay and, when available, an allowlisted cause
and server Date offset. The latter includes network time and HTTP clock
rounding. Treat it as an estimate. The first following HTTP success
records recovery. SPY rejections identify the affected side and count
missing gamma, OI and quote timestamps, stale and future marks. A series
can fail several checks. A stock cut carries the zero-based basket index
in NVDA, AAPL, MSFT, AMZN, GOOGL, META, AVGO, TSLA, SPY order.

Approximately every ten seconds `collection_rates` holds endpoint counters,
rolling starts, median and p95 latency, last success and throttle state.
The local Public account meter counts starts only. Check `diagnostic_drops`
for overflow of the 512-event buffer. A process exit can lose events awaiting
the next committed frame. Counters reset on restart. Measure intervals
across restarts directly from the ETF archives. Allow roughly 250 MiB per
month at 1 KiB compressed per ten-second sample plus event and SQLite
overhead within the existing Context budget. Check actual growth after rollout.

December 23 preflight found about 916 GiB free on D, 59 GiB on C and an
88 MiB local execution database. At 86,400 frames per day, roughly 3–6 KiB
per frame including indexes and page slack on 22 active days, smaller
weekend rows and 100,000–500,000 new 100-byte prints per active day, budget
approximately 6–14 GiB per month under ordinary sampling. Allow another
0.85 GiB per 30 days for 350 extra compressed bytes of telemetry per frame.
For Public index summaries, budget an additional 0.5–1 GiB per 22 regular
sessions at 1–2 KiB extra per second. Recheck actual growth after rollout.
At 14 full 1,200-print and ten full 200-print windows per minute with no
overlap, 390 regular minutes could add 699 MiB at 100 bytes per print.
Extended sessions and any higher route limits add to this. Actual compressed
sizes, SQLite overflow pages and trade activity determine growth. Inspect
file size, WAL and committed counts after several full sessions. A 32 GiB
database cap per owner and 15 GiB free-space floor pause optional writes.
Failures are visible, no history is pruned and the primary capture continues.

Full-market-cache inventory includes this new SQLite file via online backup.
Check the next off-device manifest for the owner-scoped member and its
verified restore. A focused recording snapshot cannot prove full coverage.
No backup task, priority, retention rule or account setting changes here.
