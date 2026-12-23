# Webull market context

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

Stay with current access. Estimated incremental subscription spend is $0 per
month. The [retail Premium price](https://www.webull.com/help/faq/11064-Subscription-and-Fees)
is $3.99 per month, but [OpenAPI permissions are separate](https://www.webull.com/developer/market-data).
The public guides do not establish a 1,500 RPM allowance or a 500-symbol
entitlement for this key. No uptime improvement was verified. Do not infer
route limits from marketing totals. If a separately offered $3.99 plan is
confirmed and purchased by the owner, that would add $3.99 per month before
taxes. Confirm applicable endpoint ceilings before changing configuration.

The documented ceiling is five simultaneous connections per key and one
device per L1/L2 subscription. A subscription request can include 100
symbols. [Webull streaming](https://developer.webull.com/apis/docs/market-data-api/data-streaming-api/)
does not list US option streaming. MQTT reconnects with a unique session ID,
TLS and 30-second keepalive. QQQ subscribes first. The separate context
worker adds stock and SPY topics on that same socket after acknowledgment.
It never reconnects the core socket. It retries its own subscriptions after
a reconnect or persistent regular-hours silence, with no second device or
parallel stream. Missing updates cannot be replayed. Quotes may be coalesced.
Duplicate-flagged MQTT deliveries are excluded from context. Identical
unflagged prints may represent different executions.

[Production limits](https://developer.webull.com/apis/docs/rate-limits/)
apply by key and endpoint. Budget in rolling starts per 60 seconds, including
failures and retries. The Health table shows partitions separately.

| Endpoint | Published ceiling | Protected primary target | New target |
| --- | ---: | ---: | ---: |
| Option snapshots | 300 | 270 | 24 |
| Option trades | 300 | 270 | 24 |
| Contract directory | 60 | 48 | 8 |
| Non-display subscribe | 300 | 48 shared, QQQ first | same gate |
| Stock depth | 300 | 120 SPY | 0 |
| Stock snapshots | 300 | 0 | 30 when coverage is thin |

The process has one scanner per role. Each auxiliary partition has its own
spacing and cannot borrow primary starts. All callers on a throttled route
share its cooldown, at least 60 seconds after HTTP 429. The scanner retries
transport errors with bounded exponential backoff. QQQ receives no additional
options calls. Context reuses core and wall quotes and observed prints.
Regular-hours targets per 12 available slots are five NDX, three SPX and two
each SPY and VIX. Inactive routes yield their slots. Each batch samples up
to ten pairs. After discovery, seven stay near the search center and three
rotate. Every fourth selection can cover another expiration. Trade polls
favor recent volume changes and prints, with periodic oldest-read priority.
Full 200-print responses with uncertain overlap count as possible cuts.

For independently **confirmed** higher route limits, the protected host
settings `TOPSIGNAL_WEBULL_CONFIRMED_OPTION_SNAPSHOT_RPM` and
`TOPSIGNAL_WEBULL_CONFIRMED_OPTION_TICK_RPM` apply separately. The scanner
uses half the increase above 300 plus its current 24 starts, capped at 120.
Unset, malformed or out-of-range values keep the current budget. The
Premium indicator means increased route configuration, not proof of payment.
Neither a plan name nor a successful HTTP response raises capacity.
Host configuration changes follow the separate reviewed procedure.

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
non-QQQ option inputs when received. The separate prints table preserves
first-observed recent executions for sampled non-QQQ contracts. Existing
QQQ archives remain independent. No raw response, credential, PostgreSQL
migration or cloud copy is involved.

The preflight found about 917 GiB free on the D drive, 62 GiB on C and an
88 MiB local execution database. At 86,400 frames per day, roughly 3–6 KiB
per frame including indexes and page slack on 22 active days, smaller
weekend rows and 100,000–500,000 new 100-byte prints per active day, budget
approximately 6–14 GiB per month under ordinary sampling. A stress case
with 24 full 200-print windows per minute and no overlap could add another
660 MiB per day at 100 bytes per row. Actual compressed
sizes, SQLite overflow pages and trade activity determine growth. Inspect
file size, WAL and committed counts after several full sessions. A 32 GiB
database cap per owner and 15 GiB free-space floor pause optional writes.
Failures are visible, no history is pruned and the primary capture continues.

Full-market-cache inventory includes this new SQLite file via online backup.
Check the next off-device manifest for the owner-scoped member and its
verified restore. A focused recording snapshot cannot prove full coverage.
No backup task, priority, retention rule or account setting changes here.
