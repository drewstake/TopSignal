# TopSignal — Independent engineering and product audit

| Review detail | Scope |
|---|---|
| Review date | December 24, 2026 (ET) |
| Reviewed revision | `0bbc45c81c45a4759060498fa7baeee8d4130bd0` |
| Systems | Terminal, market data, trading intelligence, execution safety, recording, research, storage and operations |
| Review method | Read-only source inspection, independent parallel reviews, isolated synthetic experiments and external research |

> **Scope of the evidence.** This is a snapshot of the reviewed revision. The experiments demonstrate specific code behavior. They do not establish how frequently it occurred on the host, whether it affected a trade, or whether later revisions still have the same behavior.

## Contents

| Assessment | Engineering review | Product and decisions |
|---|---|---|
| [1. Executive summary](#1-executive-summary) | [5. Execution and risk](#5-critical-execution-and-risk-management-findings) | [14. New trading tools](#14-new-trading-tools-i-would-build) |
| [2. Scope and evidence](#2-scope-evidence-and-limitations) | [6. Terminal market data](#6-terminal-and-real-time-market-data-findings) | [15. Professional platforms](#15-lessons-from-professional-trading-platforms) |
| [3. Architecture](#3-current-architecture) | [7. Terminal usability](#7-terminal-product-and-usability-assessment) | [16. Signal validation](#16-how-to-validate-new-trading-signals-objectively) |
| [4. Experiments](#4-verified-experimental-findings) | [8. Options and cross-market intelligence](#8-options-positioning-and-cross-market-intelligence) | [17. Design decisions](#17-what-i-would-redesign-simplify-and-leave-alone) |
| [Evidence and priorities](#priority-definitions) | [9. Providers](#9-provider-architecture-and-unused-capabilities) | [18. Roadmap](#18-prioritized-roadmap) |
| [10. Performance](#10-performance-and-high-volatility-behavior) | [11. Reliability and operations](#11-backend-reliability-and-operational-architecture) | [19. Engineering judgment](#19-final-engineering-judgment) |
| [13. Historical research](#13-historical-and-statistical-research-assessment) | [12. Authentication and monitoring](#12-authentication-account-isolation-and-monitoring) | [20. Top ten recommendations](#20-my-top-10-recommendations) |

## 1. Executive summary

### My assessment

TopSignal has developed into a capable personal trading platform. Its strongest qualities are its independent market recording, execution safeguards, historical research infrastructure and ability to combine futures market structure with options and equity-market context.

Its biggest weakness is **maintaining a consistent, trustworthy representation of the market across all those components**.

An individual chart, order book, footprint, options overlay and trading strategy can each be functioning according to their implementation while presenting materially different interpretations of the same market.

I would address that before building additional trading indicators.

Several of the most important problems are reproducible from the existing code. They are more consequential than cosmetic issues or opportunities to shave a few milliseconds off an API request.

### The five things that concern me most

1. **An emergency flatten can remove protective orders and subsequently fail before closing the corresponding positions.**
2. **The active chart can accept candles from a different futures delivery than the one selected in the Terminal.**
3. **The footprint can double-count thousands of contracts after a subscription resumes.**
4. **The order book can change internally without notifying downstream consumers, and ordinary TopBot depth qualification can remain valid with old best quotes.**
5. **Options calculations can produce actionable-looking wall rankings despite incomplete coverage of potentially more important strikes.**

I found credible execution paths for all five. I did not establish that any of them have caused a production trading incident.

### Overall assessment by subsystem

These ratings are engineering judgments based on the inspected implementation. No measured availability or performance scores were available.

| Subsystem | Assessment | Principal concern |
|---|---|---|
| Execution authority | Strong | Preserve the existing local authority and ownership boundaries |
| TopBot execution safety | Strong foundations, critical edge cases | Emergency flatten sequencing and reconciliation ownership |
| Independent raw recording | Strong design | Synchronous work and optional processing inside the receive path |
| Historical storage | Strong | Coverage accounting and recovery evidence |
| ProjectX integration | Capable | Book reconstruction, contract selection and shared request budgets |
| Terminal chart | Good rendering foundation | Provisional candle correctness and history consistency |
| Order book | Useful, needs stronger integrity guarantees | Partial depth, stale best quotes and inconsistent updates |
| Heatmap | Promising | Differences between live sampling and historical reconstruction |
| Footprint and order flow | Useful, significant correctness defect | Replay deduplication and coverage uncertainty |
| Options positioning | Sophisticated | Model interpretation, missing strikes and mapping uncertainty |
| Cross-market intelligence | Promising research infrastructure | Sampling differences, timestamps and incomplete participation |
| Performance observability | Incomplete | No sufficiently detailed measurement of event-to-screen latency |
| Deployment and recovery | Generally disciplined | Shutdown sequencing and failure isolation |
| Maintainability | Increasing risk | Large shared modules and duplicated implementations |

### What I would invest in

My allocation of the next substantial engineering effort would be approximately the following.

| Investment | Share |
|---|---:|
| Market-data correctness and consistency | 30% |
| Execution and operational reliability | 25% |
| Performance measurement and efficiency | 15% |
| Discretionary trading tools | 20% |
| Architecture and maintainability | 10% |

These shares express relative priority. They do not estimate implementation time.

I would **keep the existing technology stack, dedicated Windows host, local PostgreSQL authority, independent recorder and filesystem research architecture**. I found no compelling justification for a rewrite, Kubernetes, Kafka, a distributed database or another paid market-data subscription at this stage.

## 2. Scope, evidence and limitations

I read the [repository instructions](../../../AGENTS.md) and followed dependencies across frontend components, API handlers, data providers, background services, recording tools, research implementations, tests and deployment scripts.

Three independent parallel reviews covered the Terminal, market feeds and operational infrastructure. I investigated the options, cross-market, execution and data-integrity paths directly and cross-checked the findings.

I also examined the relevant official provider documentation and professional trading-platform implementations described in their public documentation.

### Evidence classifications

| Classification | Meaning |
|---|---|
| **Reproduced** | I exercised the relevant calculation or state-management code against synthetic inputs in memory |
| **Confirmed** | The behavior follows directly from the inspected implementation |
| **Conditional risk** | A specific failure scenario exists, but its occurrence depends on runtime circumstances |
| **Profiling required** | The implementation presents a plausible performance cost whose actual significance needs measurement |
| **Research hypothesis** | A potentially valuable trading feature whose usefulness remains unproven |

### What I did not do

- I did not open TopSignal.
- I did not access peteamdpc or any other production system.
- I did not authenticate with trading or market-data providers.
- I did not execute trades or change trading settings.
- I did not run the full application or project test suite.
- I did not inspect private trading records or account information.
- I did not deploy or change the implementation.

The isolated experiments used selected calculation functions, synthetic values and in-memory execution. They can establish specific defects. Their frequency in production, actual machine utilization, actual latency and historical profitability remain unmeasured.

At the end of the original read-only review, Git showed no tracked or staged changes. An untracked `docs/audits/2026-12-24/engineering-and-product-audit.md` appeared during that review. I could not establish its origin. I left it untouched and did not use it as evidence. This separate Markdown copy records the independent review.

### Source-reference guide

Line numbers refer to the reviewed revision. Local links resolve relative to this file.

| Reference | Directory |
|---|---|
| `A/` | [backend/app](../../../backend/app) |
| `S/` | [backend/app/services](../../../backend/app/services) |
| `U/` | [backend/tools](../../../backend/tools) |
| `T/` | [frontend/src/pages/terminal](../../../frontend/src/pages/terminal) |
| `B/` | [frontend/src/pages/bot](../../../frontend/src/pages/bot) |
| `R/` | [scripts](../../../scripts) |
| `Tests/` | [backend/tests](../../../backend/tests) |

## 3. Current architecture

### 3.1 Data flow

The architecture is more involved than a typical browser-based personal trading dashboard.

```mermaid
flowchart TB
    subgraph External["External providers"]
        PX["ProjectX REST"]
        PM["ProjectX Market Hub"]
        PU["ProjectX User Hub"]
        WB["Webull HTTP and MQTT"]
        PUB["Public API"]
        DBT["Databento archives"]
        NQ["Daily NQ options export"]
        ALP["Alpaca and news sources"]
        ECO["BLS, Federal Reserve and optional economic calendar"]
    end

    subgraph Host["Dedicated Windows host"]
        subgraph Independent["Independent scheduled processes"]
            REC["MNQ raw depth and trade recorder"]
            BACK["Backup and recovery helpers"]
            SCAN["Scanner and alert worker"]
        end

        subgraph API["FastAPI application and supervised workers"]
            AUTH["Trusted-device authentication and owner scope"]
            MARKET["ProjectX stream registries"]
            HIST["Candle history and cache"]
            BOOK["Market-by-price reconstruction"]
            TAPE["Trade publishing and price sampling"]
            OPT["QQQ, SPY and index options collectors"]
            CTX["Cross-market participation and context"]
            GEX["Native NQ gamma model"]
            PROG["Trade progress and account reconciliation"]
            BOT["TopBot worker, risk checks and execution"]
            RESEARCH["Research, replay and observation services"]
            STREAM["REST and SSE endpoints"]
        end

        subgraph Storage["Protected local storage"]
            PG[("PostgreSQL execution authority")]
            SQLITE[("SQLite research and observation stores")]
            RAW[("Raw depth, trades and derived segments")]
            CACHE[("Databento filesystem cache and Parquet")]
            ARCH[("Trade progress and options archives")]
        end
    end

    subgraph Viewer["Viewing PC"]
        DESK["React Terminal workspace"]
        CHART["Candlestick chart and overlays"]
        DOM["DOM and resting liquidity"]
        FLOW["Tape, footprint, delta and profile"]
        HEAT["Liquidity heatmap"]
        OPTIONS["Options and context panels"]
        PAIR["MNQ and MES paired charts"]
    end

    PM --> REC
    REC --> RAW
    RAW --> RESEARCH
    RAW --> OPT
    RAW --> CTX
    RAW --> GEX

    PM --> MARKET
    MARKET --> BOOK
    MARKET --> TAPE
    PX --> HIST
    HIST <--> SQLITE

    PU --> PROG
    PX --> PROG
    PROG --> ARCH

    WB --> OPT
    PUB --> OPT
    WB --> CTX
    PUB --> CTX
    OPT --> ARCH
    CTX --> ARCH
    NQ --> GEX
    GEX --> SQLITE

    DBT --> CACHE
    CACHE --> RESEARCH
    ECO --> RESEARCH
    ALP --> SCAN
    SCAN --> PG

    AUTH --> STREAM
    AUTH --> BOT
    PM --> BOT
    OPT -->|Committed QQQ walls| BOT
    BOT <--> PG
    BOT --> PX
    RESEARCH --> SQLITE

    BOOK --> STREAM
    TAPE --> STREAM
    HIST --> STREAM
    OPT --> STREAM
    CTX --> STREAM
    GEX --> STREAM
    RESEARCH --> STREAM
    PROG --> STREAM
    PG --> STREAM

    STREAM --> DESK
    DESK --> CHART
    DESK --> DOM
    DESK --> FLOW
    DESK --> HEAT
    DESK --> OPTIONS
    DESK --> PAIR

    PG --> BACK
    CACHE --> BACK
    RAW --> BACK
    ARCH --> BACK
```

The arrow from options to TopBot represents the specific QQQ wall-reclaim dependency. It does not imply that every options or context study can influence trading.

### 3.2 Important architectural characteristics

#### Execution and data collection are separated

The local PostgreSQL instance is the execution authority. Historical data and observations are handled separately through filesystem-backed stores and SQLite.

The independent MNQ recorder can continue capturing market activity when the browser is closed or the bot is disarmed. This is one of the best decisions in the system.

Relevant implementation includes [`A/execution_storage.py`](../../../backend/app/execution_storage.py#L9-L55) lines 9–55, [`A/research_storage.py`](../../../backend/app/research_storage.py#L19-L55) lines 19–55, [`U/record_market_depth.py`](../../../backend/tools/record_market_depth.py#L258-L353) lines 258–353 and [`S/terminal_depth.py`](../../../backend/app/services/terminal_depth.py#L159-L203) lines 159–203.

#### The API owns considerable background activity

The application lifespan in [`A/main.py`](../../../backend/app/main.py#L331-L435) lines 331–435 starts or supervises the following services.

- Trade-history synchronization
- Trade-progress recording
- Historical trade excursions
- TopBot research
- Background replay work
- Terminal depth collection
- Native NQ gamma calculations
- QQQ options collection
- Webull stock and option capture
- Cross-market context
- Heatmap derivation
- Streaming account infrastructure
- The execution worker

This is efficient for a single dedicated machine. It also creates a common failure domain for a considerable amount of functionality.

#### The Terminal has multiple independent market representations

| Display or consumer | Primary source |
|---|---|
| Historical candles | ProjectX history and local cache |
| Forming candle | Sampled ProjectX price stream and periodic REST reconciliation |
| DOM | ProjectX depth reconstruction |
| Resting liquidity | Additional observed-level history |
| Live footprint | ProjectX trade stream retained in the browser |
| Live volume profile | Browser-accumulated trade distribution |
| Historical order flow | Recording archives |
| Live heatmap | Browser depth observations |
| Historical heatmap | Derived independent recorder segments |
| TopBot ordinary imbalance | Worker-owned depth state |
| QQQ positioning | Public and Webull option observations |
| Native NQ GEX | Imported chain with modeled, updated price marks |
| Cross-market context | Webull, Public and independent MNQ observations |

The architecture permits these representations to disagree. Some differences are unavoidable because of sampling and market-data permissions. Other differences are defects. The platform needs to expose the distinction.

## 4. Verified experimental findings

These are actual results from isolated code execution during this audit.

| Experiment | Synthetic input | Observed result | Assessment |
|---|---|---|---|
| Footprint resubscription | 20,000 unique one-contract prints | 20,000 contracts retained | Correct at this boundary |
| Footprint resubscription | 20,001 unique one-contract prints | **40,002 contracts** | Confirmed duplication |
| Best-bid replacement | Best bid 100 replaced by previously observed 99 | Internal best became 99, sequence remained unchanged | Confirmed synchronization defect |
| Same-timestamp book update | Quantity 10 → 8 → 10 | Final quantity remained 8 | Repeated fingerprint suppresses a possible genuine update |
| Contract filter | H27 chart receiving an M27 candle with the same product symbol | Candle accepted | Confirmed delivery isolation defect |
| Opening price | Previous close 100, first received new-bar price 105 | Open 100, low 100, volume 0 | Confirmed synthetic provisional OHLC |
| Depth qualification | Best quotes unchanged for 31 seconds, deeper bid updated each second | Ready, imbalance 50%, persistence 31 seconds, ordinary action qualified | Confirmed qualification behavior |
| One-sided DOM | Fresh bids with no asks | Status reported `Live` | Confirmed display behavior |
| Five-minute cache | Partial candle fetched at 09:30:01, checked at 09:34:41 | Cache policy returned no refresh required | Confirmed cache behavior |
| QQQ wall coverage | Largest call strike stale, neighboring fresh call and put | Flip withheld, replacement walls accepted | Confirmed eligibility inconsistency |
| Options flow inference | Volume rises by 100, final trade reported at ask | All 100 contracts classified as buys, $20,000 inferred premium | Confirmed proxy behavior |
| Historical depth persistence | First qualifying sample following a 250 ms inactive interval | Immediately reported 250 ms of persistence | Confirmed timing error |

The experimental inputs are illustrative. They do not establish how frequently these circumstances occur on the live feeds.

The footprint experiment crosses a sharp failure boundary at 20,001 prints. This makes the problem particularly relevant during active sessions.

The depth qualification experiment demonstrated that the ordinary signal rule can pass under conditions that the stricter QQQ reclaim depth rule rejects. Separate account, execution and risk checks still apply. The experiment did not place an order.

## 5. Critical execution and risk-management findings

### Priority definitions

- **P0 — Critical**. Address before expanding automated trading or depending on the affected safety path.
- **P1 — High**. Address in the next correctness and reliability work.
- **P2 — Medium**. Important improvements with meaningful operational or trading benefits.
- **P3 — Enhancement**. Valuable after higher-priority dependencies are reliable.

Complexity estimates assume one engineer familiar with the repository.

| Complexity | Indicative implementation effort |
|---|---|
| Small | Approximately 0.5–2 engineering days |
| Medium | Approximately 3–7 engineering days |
| Large | Approximately 1–3 weeks |
| XL | Multiple coordinated changes and validation cycles |

These are planning estimates. Execution changes require additional safety validation.

### F01. Emergency flatten can remove protection before exposure is closed

**Critical · P0 · Confirmed code path · Large**

**Implementation**

- [`S/bot_service.py`](../../../backend/app/services/bot_service.py#L13350-L13516) lines 13350–13516, `_execute_verified_account_flatten`
- [`S/bot_service.py`](../../../backend/app/services/bot_service.py#L2459-L2530) lines 2459–2530, `emergency_flatten_account`
- [`A/main.py`](../../../backend/app/main.py#L3645-L3777) lines 3645–3777
- [`Tests/test_bot_execution_safety.py`](../../../backend/tests/test_bot_execution_safety.py#L3897-L3941) lines 3897–3941

The account-level emergency flatten currently performs the following sequence.

1. Stop relevant local bot activity.
2. Retrieve all account working orders.
3. Attempt to cancel every order.
4. Verify the working-order collection is empty.
5. Retrieve account positions.
6. Attempt to close positions.
7. Verify the account is flat.

The failure occurs between steps three and six.

Consider an account with an open MNQ position, a protective stop and another unrelated pending order.

The protective stop cancellation succeeds. The unrelated cancellation remains unconfirmed. The next working-order query returns that remaining order.

The function returns a critical unresolved result **without attempting the position close**.

A failed position read after successful cancellations creates another version of the same hazard.

The existing test explicitly exercises the behavior of withholding a close when cancellation remains unconfirmed. The system correctly reports failure, but the broker-side state may already have become less safe.

**Practical impact.** The emergency action can leave exposure open after protection has been removed. Local trading can simultaneously be stopped. This is the highest-priority finding in the audit.

**Recommended solution.** Design a dedicated emergency-flatten state machine that distinguishes orders that could increase risk, verified protective orders, unrecognized or ambiguous orders, current exposure by delivery, confirmed fills during the operation and residual exposure and protection.

Use the existing ordinary reduce-only flatten path as a design reference. It preserves protection through the position-close verification.

Confirm the provider's behavior for child orders, linked orders, cancellation races and position closure before changing mutation ordering. ProjectX documents an account-and-contract close operation, but its public endpoint specification does not provide a complete atomic guarantee for this entire emergency workflow. [ProjectX Close Positions](https://gateway.docs.projectx.com/docs/api-reference/positions/close-positions/)

**Expected benefit.** Substantially safer behavior under partial broker failure.

**Trade-off.** Blindly reversing the cancellation order can create a different race in which a remaining protective order fills after the position has closed. The implementation must reconcile state after every meaningful transition.

**Verification.** Use a deterministic fake broker to simulate successful stop cancellation followed by an unrelated failed cancellation, position-query timeouts, partial fills, already-flat responses, close/cancel races, lost responses and ownership loss.

No scenario should report success without verified flatness. Every unresolved scenario should explicitly describe the remaining exposure and verified protection.

### F02. A verified-flat runner can regain broker-mutation eligibility

**Critical · P0 · Conditional risk · Medium–Large**

**Implementation**

- [`S/topbot_time_exit.py`](../../../backend/app/services/topbot_time_exit.py#L18-L25) lines 18–25 and 341–397
- [`S/topbot_runner.py`](../../../backend/app/services/topbot_runner.py#L306-L345) lines 306–345
- [`S/bot_service.py`](../../../backend/app/services/bot_service.py#L13253-L13347) lines 13253–13347
- [`A/bot_worker.py`](../../../backend/app/bot_worker.py#L550-L575) lines 550–575

`process_time_exit()` can successfully verify that the contract is flat and all relevant working orders are clear.

It then calls `finalize()` to reconcile historical fills and calculate runner statistics. If the fill information is unavailable or ambiguous, the exit plan goes back to `pending`. The worker subsequently processes that pending obligation through the ordinary management path again.

The exit obligation currently serves two purposes.

- Reducing actual broker exposure.
- Completing historical accounting.

The second purpose can reactivate the first.

A subsequent external or manually entered same-contract position, or a new working order, could therefore become entangled with an older obligation. There are existing protections against incompatible quantities, directions and new application-initiated entries. Those protections do not establish that every later position belongs to the original entry.

**Recommended solution.** Persist separate lifecycle states.

```text
Exposure pending
    ↓
Protective management active
    ↓
Broker flat verified
    ↓
Fill reconciliation pending
    ↓
Accounting complete
```

After broker flatness is verified, accounting reconciliation should have read-only broker access.

Keep the existing conservative block on new automated entries until reconciliation is resolved. Require explicit provenance before allowing any later broker mutation.

**Expected benefit.** A completed trade cannot accidentally retain authority over future exposure.

**Trade-off.** Some accounting records may remain unresolved longer. That is preferable to allowing uncertain accounting to initiate an unrelated close.

**Verification.** Simulate a verified flatten followed by missing broker fills, restart the test worker, introduce a different same-contract position or new order, and assert that the old reconciliation obligation performs zero broker mutations.

### F03. Time exits can use an outdated evaluation clock

**High · P1 · Confirmed design issue · Medium**

**Implementation**

- [`A/bot_worker.py`](../../../backend/app/bot_worker.py#L473-L476) lines 473–476 and 521–575
- [`S/topbot_time_exit.py`](../../../backend/app/services/topbot_time_exit.py#L107-L125) lines 107–125, 163–177, 241–335 and 362–365
- [`S/topbot_profit_guard.py`](../../../backend/app/services/topbot_profit_guard.py#L166-L177) lines 166–177
- [`Tests/test_topbot_time_exit.py`](../../../backend/tests/test_topbot_time_exit.py#L246-L253) lines 246–253

The worker samples its cycle time once. It subsequently performs archive synchronization, account stream maintenance, unresolved-order reconciliation and potentially multiple exit checks.

The same original timestamp is passed to successive exit evaluations. A slow check earlier in the cycle can leave a later evaluation comparing an expired deadline with an old timestamp.

The exit drift calculation adds time spent within `process_time_exit()`, but it can omit the earlier queue delay. The function also obtains configuration, account and attempt locks before performing several remote operations.

**Impact**

- A due exit can be deferred to another cycle.
- Recorded exit drift can understate actual delay.
- Slow broker responses can extend database lock ownership.
- Emergency operations may contend with existing worker transactions.

**Recommended solution.** Use fresh injectable UTC timestamps at each deadline-sensitive decision. Measure elapsed durations using a monotonic clock.

Record separate measurements for worker queue delay, database lock acquisition, provider classification, position and order reads, mutation latency, final verification and total deadline drift.

Move avoidable preparatory reads outside long-lived transactions while retaining final transactional ownership and mutation fences.

**Benefit.** More reliable time exits and a trustworthy record of actual execution delay.

**Risk.** Reducing lock duration must preserve all checks against concurrent management and expired leases.

**Verification.** Inject two simultaneous exit obligations, delay the first provider response and ensure the second evaluates against the actual current time. Repeat while initiating a simulated emergency stop.

### F04. Ordinary depth qualification permits materially weaker evidence than reclaim qualification

**High · P1, execution-sensitive · Reproduced · Medium**

**Implementation**

- [`S/topbot_depth.py`](../../../backend/app/services/topbot_depth.py#L121-L229) lines 121–229
- [`S/topbot_strategy.py`](../../../backend/app/services/topbot_strategy.py#L132-L175) lines 132–175 and 197–219
- [`S/topbot_reclaim.py`](../../../backend/app/services/topbot_reclaim.py#L132-L145) lines 132–145
- [`S/bot_service.py`](../../../backend/app/services/bot_service.py#L11519-L11558) lines 11519–11558 and 13139–13172

The ordinary depth strategy accepts an observed, two-sided, uncrossed book whose most recent update is fresh. The update can be from a deeper level.

The stricter reclaim strategy separately requires fresh best quotes and ten observed levels on each side.

My isolated experiment produced the following results.

| Metric | Result |
|---|---:|
| Observed bid levels | 2 |
| Observed ask levels | 1 |
| Age of oldest best quote | 31 seconds |
| Age of latest deeper update | 0 seconds |
| Calculated imbalance | +50% |
| Calculated persistence | 31 seconds |
| Ordinary qualification | Passed |
| Reclaim top-ten qualification | Rejected |

A quiet, unchanged best quote can legitimately remain valid. Its age alone does not prove corruption. The current ordinary qualification does not sufficiently distinguish a genuinely unchanged book from incomplete or stale reconstruction.

**Recommended solution.** Introduce a common market-quality assessment with separate requirements for display, research and entry eligibility. It should carry the following evidence.

- Book generation
- Last accepted event time
- Last observation of each best side
- Level coverage on each side
- Spread and crossed-book state
- Reconnect and reset status
- Known loss or sequence discontinuity
- Time since a trustworthy reconstruction boundary

Version the entry requirements and validate them in shadow mode before changing strategy behavior. Protective exits must remain available when entry-quality requirements fail.

**Expected benefit.** Reduced risk of acting on incomplete depth, particularly during reconnection and fast transitions.

**Trade-off.** Stricter eligibility will reduce signal frequency and can change the historical strategy distribution.

**Verification.** Replay complete and incomplete books, delayed best quotes, quiet unchanged quotes, crossed books, queue overflow and reconnections. Compare proposed qualification against the existing strategy without submitting orders.

### What TopBot already does well

The execution infrastructure contains important controls that I would preserve.

- Simulated-Practice classification checks for the automated execution paths reviewed.
- Persistent unresolved-submission handling.
- Explicit account ownership.
- Broker mutation fences and worker leases.
- Protective stop verification.
- New-entry blocking while management obligations are unresolved.
- Verification after ambiguous mutation responses.
- Continued management of existing exit obligations after a run stops.

The implementation in [`S/projectx_client.py`](../../../backend/app/services/projectx_client.py#L795-L817) lines 795–817 and 877–901 is particularly valuable. It handles an explicit authentication rejection differently from an uncertain broker mutation outcome. That distinction should survive any transport optimization.

## 6. Terminal and real-time market-data findings

### F05. The chart can combine different futures deliveries

**High · P1 · Reproduced · Medium**

**Implementation**

- [`T/TerminalPage.tsx`](../../../frontend/src/pages/terminal/TerminalPage.tsx#L225-L230) lines 225–230, 265–269 and 291–300
- [`B/useProjectXChartConnection.ts`](../../../frontend/src/pages/bot/useProjectXChartConnection.ts#L19-L46) lines 19–46
- [`A/main.py`](../../../backend/app/main.py#L2577-L2607) lines 2577–2607, 2646–2677 and 2722–2793
- [`B/BotSignalChart.tsx`](../../../frontend/src/pages/bot/BotSignalChart.tsx#L1058-L1094) lines 1058–1094 and 4043–4064
- [`T/market.ts`](../../../frontend/src/pages/terminal/market.ts#L297-L311) lines 297–311

The backend can resolve an active symbol contract before fetching recent candle history.

The chart's `filterCandlesForChartContext()` accepts a candle if either its exact contract matches or its product symbol matches. Those conditions are materially different for futures.

I passed an M27 MNQ candle into an H27 chart context with the same product symbol. The filter accepted it.

Meanwhile, the price and depth streams subscribe to the selected exact delivery. The separate five-minute session calculation also requires the exact delivery.

This creates a plausible arrangement where the chart history belongs to one delivery, the DOM belongs to another, and the session statistics contain incomplete data.

**Impact.** Wrong historical levels, apparent gaps, inaccurate technical indicators and misleading alignment between price and liquidity.

**Recommended solution.** Introduce explicit contract-selection modes.

- **Exact delivery** for Terminal, execution, replay and manual selection.
- **Follow active delivery** for an explicitly selected continuous-view workflow.

A rollover should switch the chart, tape, depth, overlays, cache and session statistics together. Reject cross-delivery data in exact mode. Key all derived state by the resolved delivery and feed mode.

**Benefit.** Reliable price and liquidity alignment around quarterly rollover.

**Trade-off.** An expired contract will correctly become unavailable when the provider cannot serve it. The user must be given an explicit switch-to-active action.

**Verification.** Create rollover fixtures with overlapping contracts, similar symbols, different prices and stale caches. Assert that no mixed-delivery series can render.

### F06. The forming candlestick can miss actual intrabar movement

**High · P1 · Reproduced · Medium–Large**

**Implementation**

- [`A/main.py`](../../../backend/app/main.py#L2842-L2856) lines 2842–2856
- [`S/projectx_market_price.py`](../../../backend/app/services/projectx_market_price.py#L142-L185) lines 142–185
- [`B/BotSignalChart.tsx`](../../../frontend/src/pages/bot/BotSignalChart.tsx#L171-L186) lines 171–186, 1727–1788 and 3162–3182
- [`B/botChartData.ts`](../../../frontend/src/pages/bot/botChartData.ts#L400-L435) lines 400–435

The price stream prioritizes the newest available price. It waits for the configured interval and drains earlier pending prices. The chart then builds its current candle from the surviving samples.

Suppose price moves through `100.00 → 105.00 → 100.00` within a single coalescing interval. If only the final price survives, the candle never observes 105.

Additionally, a new provisional candle can use the previous close as its open. My synthetic test with a previous close of 100 and a first new-bar price of 105 produced an open of 100, low of 100 and volume of zero.

REST reconciliation can eventually repair these values. During the live trade, that repair may arrive too late to inform the decision.

**Impact.** Wick extremes, failed breaks, rapid sweeps, actual opening prices and intrabar volume can be temporarily absent.

**Recommended solution.** Aggregate accepted trades into provisional OHLCV before display coalescing.

Every outbound update should carry a complete provisional candle state, including the actual first and last observed trade, highest and lowest observed price, accumulated volume, event watermark and coverage status.

The browser can still render at a controlled cadence. Separate the last-price update from the candle state. Reconcile against provider history using an explicit overlap boundary so historical volume and live volume cannot be counted twice.

**Benefit.** Accurate observed wicks and volume during rapid movement without requiring a React render for every trade.

**Trade-off.** Additional backend aggregation and reconciliation logic. Correct handling of late trades and reconnect gaps is essential.

**Verification.** Replay recorded event sequences with known OHLCV. Compare the live aggregate, historical reconstruction and final provider bars, including events arriving at minute boundaries.

### F07. Cached candle data can appear recently verified

**High · P1 · Confirmed · Medium**

**Implementation**

- [`A/main.py`](../../../backend/app/main.py#L2469-L2509) lines 2469–2509 and 2707–2711
- [`B/BotSignalChart.tsx`](../../../frontend/src/pages/bot/BotSignalChart.tsx#L676-L720) lines 676–720, 1425–1511 and 1649–1706
- [`B/priceFeedStatus.ts`](../../../frontend/src/pages/bot/priceFeedStatus.ts#L87-L110) lines 87–110
- [`Tests/test_bot_service.py`](../../../backend/tests/test_bot_service.py#L4653) line 4653

When provider retrieval fails, the API can return cached candles successfully.

The frontend may update the successful-poll timestamp even when it receives an older candle, or when the current candle is retained because the returned data is older.

The application has substantial freshness logic already. The missing distinction is between successful communication with TopSignal and successful retrieval of new provider evidence.

**Impact.** A trader can interpret a recent successful poll as evidence that market data is current. Gap repair can also draw conclusions from an incomplete fallback response.

**Recommended solution.** Add explicit response provenance.

| Field | Meaning |
|---|---|
| `source` | Provider, cache or fallback cache |
| `provider_event_at` | Latest relevant market timestamp |
| `provider_received_at` | Latest actual provider receipt |
| `served_at` | API response time |
| `refresh_attempted` | Whether an upstream read was attempted |
| `refresh_succeeded` | Whether it succeeded |
| `coverage` | Complete, partial, stale or unknown |
| `resolved_contract` | Exact returned delivery |

A successful fallback should preserve the last trustworthy upstream timestamp.

**Expected benefit.** Traders can distinguish an operational browser connection from an operational market-data feed.

**Trade-off.** Requires coordinated API and frontend changes.

**Verification.** Simulate provider failure, empty responses, incomplete cached windows and recovery. A fallback response must never advance upstream freshness or certify an unresolved gap.

### F08. Manual chart refresh can remove valid cached history

**High · P1 · Confirmed conditional defect · Small–Medium**

**Implementation**

- [`A/main.py`](../../../backend/app/main.py#L2677-L2691) lines 2677–2691
- [`S/bot_service.py`](../../../backend/app/services/bot_service.py#L3632-L3667) lines 3632–3667, `prune_market_candle_cache_range`
- [`B/BotSignalChart.tsx`](../../../frontend/src/pages/bot/BotSignalChart.tsx#L1261-L1269) lines 1261–1269, 1328–1341 and 3575–3614
- [`B/botChartData.ts`](../../../frontend/src/pages/bot/botChartData.ts#L301-L305) lines 301–305 and 323–335

A forced refresh of closed candles invokes range pruning.

The pruning function deletes cached timestamps that were not included in the newly returned rows. An empty keep list permits deletion of the entire requested range.

That is only correct when the provider response is known to be complete over that exact range. A truncated, limited, sparse or partially successful response can have different semantics.

**Impact.** Previously available ProjectX candle history can disappear from the replaceable local cache, leading to missing chart sections and additional provider requests. This finding does not concern raw depth recordings, Databento archives or execution ledger records.

**Recommendation.** Permit pruning only following independently verified complete coverage for the same delivery and interval. Otherwise, merge the returned data and mark unresolved areas.

**Benefit.** Refresh becomes safe under partial historical-data failure.

**Trade-off.** Obsolete cache rows may survive until an authoritative replacement is available.

**Verification.** Test empty responses, limited pages, internal gaps, historical corrections and responses from another delivery. All existing valid rows outside verified replacement coverage must survive.

### F09. Order-book reconstruction can silently diverge from subscribers

**High · P1, execution-sensitive · Reproduced · Medium–Large**

**Implementation**

- [`S/projectx_order_book.py`](../../../backend/app/services/projectx_order_book.py#L120-L192) lines 120–192, 250–260 and 1009–1023
- [`U/depth_book.py`](../../../backend/tools/depth_book.py#L100-L114) lines 100–114 and 146–172
- [`Tests/test_projectx_order_book.py`](../../../backend/tests/test_projectx_order_book.py#L146-L165) lines 146–165

I reproduced two separate behaviors in `MarketByPriceBook.apply()`.

#### Best-quote replacement

| Event | Book state | Sequence |
|---|---|---:|
| Best bid 100, quantity 5 | 100 | 1 |
| Explicit bid 99, quantity 3 | 100 and 99 | 2 |
| Best bid becomes 99, quantity 3 | 99 | **2** |

The best-quote update removes the obsolete price of 100.

The replacement at 99 is identical to the existing explicit level. The function returns without emitting an update.

The internal book has changed. A subscriber that received the first two events has no notification that 100 disappeared.

#### Repeated fingerprints

For three same-timestamp updates with quantities 10, 8 and 10, the final update is suppressed by the recent-fingerprint deduplicator.

That behavior is correct if the third event is a replayed duplicate. It is wrong if it represents a genuine return to the original displayed quantity.

ProjectX's public market-depth schema does not establish enough order identity or sequencing information to resolve every such case. [ProjectX real-time documentation](https://gateway.docs.projectx.com/docs/realtime/)

**Impact**

- Incorrect displayed best bid or ask
- Distorted depth totals
- Different live and reconstructed market states
- Incorrect liquidity changes
- Potentially different strategy observations

**Recommended solution.** Track changes to the complete book mutation, including removals caused by best-quote transitions. Advance the local sequence whenever the resulting externally visible book changes.

Use genuine provider identifiers when available. Avoid assuming that a repeated historical tuple necessarily represents a duplicate when intervening state has changed.

Maintain one versioned reconstruction kernel or a shared collection of canonical fixtures for live and archived implementations.

**Benefit.** Consistent book state between every subscriber and replay consumer.

**Trade-off.** Correct handling of ambiguous messages may require retaining uncertainty and occasionally rebuilding the observed book.

**Verification.** After every synthetic or recorded input event, compare canonical book state, browser-applied state and replay state. Include resets, reordered events, equal timestamps, multiple best-quote transitions and queue overflow.

### F10. The DOM's Live status is too permissive

**High · P1 · Reproduced · Small–Medium**

**Implementation**

- [`B/orderBook.ts`](../../../frontend/src/pages/bot/orderBook.ts#L129-L144) lines 129–144
- [`T/market.ts`](../../../frontend/src/pages/terminal/market.ts#L210-L228) lines 210–228
- [`T/MarketPanels.tsx`](../../../frontend/src/pages/terminal/MarketPanels.tsx#L28-L33) lines 28–33 and 62–115
- [`T/Chart.tsx`](../../../frontend/src/pages/terminal/Chart.tsx#L175-L180) lines 175–180
- [`B/liquidityHeatmap.ts`](../../../frontend/src/pages/bot/liquidityHeatmap.ts#L97-L113) lines 97–113

The order-book store checks the age of the most recent book timestamp. The Terminal labels any non-null snapshot `Live`.

The DOM can consequently display a one-sided book as live. A crossed or otherwise invalid book also lacks the same guard applied to some chart and heatmap consumers.

I reproduced the one-sided case.

The DOM additionally calculates its displayed imbalance over the chosen visible depth, while the additions and reductions represent changes across the received book. TopBot can use a different depth scope again.

**Recommended solution.** Use a consistent quality state across every consumer.

| Status | Interpretation |
|---|---|
| Live | Two-sided, valid, appropriately fresh observed book |
| Partial | Valid observations with insufficient depth coverage |
| Rebuilding | Reconstruction following a reset or reconnect |
| Stale | Freshness requirements failed |
| Crossed | Best quotes inconsistent |
| Closed | Scheduled closure |
| Unavailable | Feed or subscription failure |

Display the scope adjacent to every imbalance value, such as `10 × 10`, `20 × 20` or `all observed`.

**Benefit.** Reduced chance of interpreting a partial book as genuine extreme buying or selling pressure.

**Trade-off.** More visible warnings during ordinary transitions. These should be compact and meaningful.

**Verification.** Feed identical invalid books into the DOM, chart, heatmap and worker-quality assessor. Their common quality classification should agree even where their individual eligibility policies differ.

### F11. Resting liquidity needs clearer separation between observed and cached quantities

**Medium · P2 · Confirmed limitation · Small–Medium**

**Implementation**

- [`S/resting_liquidity.py`](../../../backend/app/services/resting_liquidity.py#L42-L110) lines 42–110 and 138–176
- [`B/qqqOverlay.ts`](../../../frontend/src/pages/bot/qqqOverlay.ts#L204-L206) lines 204–206, 278 and 391–401
- [`T/layout.ts`](../../../frontend/src/pages/terminal/layout.ts#L23-L32) lines 23–32

The resting-liquidity implementation retains information about previously observed levels, including levels that leave the active depth window.

This is useful context. It allows the trader to remember where liquidity was previously visible.

It also introduces a significant interpretive risk. A quantity that was last observed outside the current book may have been cancelled, executed, replaced or moved. The default cached opacity is 55%, which is visually substantial.

**Recommendation.** Use three clearly differentiated representations.

- Solid for presently observed liquidity.
- Faded or hatched for last-observed liquidity.
- Historical heatmap for past liquidity that is no longer part of the current observed book.

Display age and last observation time. Reduce the default visual prominence of cached quantity. Avoid calling a depth decrease a cancellation unless supported by sufficient evidence.

**Benefit.** Better recognition of current liquidity versus prior liquidity location.

**Trade-off.** Slightly less visual density.

**Verification.** Replay levels entering, leaving and re-entering the visible provider depth range. Confirm that previously observed size never contributes to current executable-depth statistics.

#### A related provider limitation

ProjectX documents separate `volume` and `currentVolume` fields. The current reconstruction uses `volume` for displayed size.

I would retain the current documented and historically investigated convention until a controlled reconciliation establishes the correct semantics for each message type.

I would not blindly switch to `currentVolume`, and I would never label either quantity as the number of distinct orders. [ProjectX depth events](https://gateway.docs.projectx.com/docs/realtime/)

### F12. Footprint volume can double after resubscription

**High · P1 · Reproduced · Small–Medium**

**Implementation**

- [`T/market.ts`](../../../frontend/src/pages/terminal/market.ts#L125-L137) lines 125–137 and 188–190, `TradeTape.footprint`
- [`B/footprint.ts`](../../../frontend/src/pages/bot/footprint.ts#L4-L6) lines 4–6 and 79–121
- [`B/FootprintPanel.tsx`](../../../frontend/src/pages/bot/FootprintPanel.tsx#L108-L137) lines 108–137
- [`B/useStreamVisibility.ts`](../../../frontend/src/pages/bot/useStreamVisibility.ts#L9-L29) lines 9–29
- [`T/Flow.tsx`](../../../frontend/src/pages/terminal/Flow.tsx#L104-L112) lines 104–112

This is among the clearest defects in the Terminal.

The Terminal tape retains approximately 60,000 recent prints. When a footprint listener subscribes, it replays the retained prints.

The footprint maintains only 20,000 recently seen identifiers. Its accumulated candle totals can survive the subscription's interruption and resumption.

Once the retained replay exceeds the identifier window, processing older previously evicted identifiers begins evicting newer ones. The result can be duplication of the entire replay.

| Unique one-contract executions | Before resubscription | After resubscription |
|---:|---:|---:|
| 20,000 | 20,000 | 20,000 |
| 20,001 | 20,001 | **40,002** |

**Impact.** A footprint can present double the actual observed volume at price. Delta, concentration, imbalances and apparent absorption may all be corrupted. This matters particularly when returning to a hidden browser tab during a busy session.

**Recommended solution.** Three approaches are viable.

1. An explicit sequence and replay cursor per consumer.
2. An atomic reset and full rebuild from the retained tape.
3. Deduplication aligned with the entire retention lifetime of contributing candle data.

I prefer the cursor approach with a rebuild fallback when the cursor is outside retained coverage.

**Expected benefit.** Deterministic footprint accounting across resubscription and browser visibility changes.

**Trade-off.** Additional state to handle lost cursor coverage and stream-generation transitions.

**Verification.** Build regression tests at 19,999, 20,000, 20,001, 60,000 and 62,000 prints. Repeatedly hide, resume and reconnect the same footprint. Totals must remain identical unless genuinely new executions arrive.

### F13. Heatmap gaps and historical sampling can misrepresent liquidity continuity

**High · P1 · Confirmed and reproduced in part · Medium–Large**

**Implementation**

- [`B/heatmapTrades.ts`](../../../frontend/src/pages/bot/heatmapTrades.ts#L42-L57) lines 42–57 and 72–86
- [`B/LiquidityHeatmapPanel.tsx`](../../../frontend/src/pages/bot/LiquidityHeatmapPanel.tsx#L229-L239) lines 229–239 and 548–551
- [`B/liquidityHeatmap.ts`](../../../frontend/src/pages/bot/liquidityHeatmap.ts#L3-L8) lines 3–8, 53–61 and 97–147
- [`B/heatmapHistory.ts`](../../../frontend/src/pages/bot/heatmapHistory.ts#L321-L341) lines 321–341
- [`U/depth_heatmap.py`](../../../backend/tools/depth_heatmap.py#L393-L421) lines 393–421, 448–463 and 1255–1265
- [`B/liquidityHeatmapCanvas.ts`](../../../frontend/src/pages/bot/liquidityHeatmapCanvas.ts#L93-L110) lines 93–110 and 322–328

The backend trade stream preserves missing-event interval bounds.

The live heatmap bubble implementation primarily reacts to a positive dropped count and places a loss marker at the current time. It does not preserve the supplied missing interval in the same way as the footprint.

A gap with zero dropped trades but known missing coverage can therefore disappear from the bubble representation.

There is another issue when historical coverage replaces part of a live gap. The current merge can remove a gap based on the covered start while leaving a later portion unresolved.

The heatmap also has different live and historical sampling semantics.

| Property | Live | Historical |
|---|---|---|
| Depth observation | Browser sampling | Recorder-derived sampling |
| Primary clock | Browser/server-adjusted observations | Recorder receipt timestamps |
| Typical depth interval | 500 ms | Derived tier boundaries |
| Trade bubbles | Aggregated live prints | Archived trade reconstruction |
| Missing coverage | Live events and local limits | Recorded gaps and derived coverage |
| Display compression | Pixel aggregation | Pre-aggregation plus pixel aggregation |

A bright horizontal band can consequently reflect a short-lived peak or conditional average rather than persistent liquidity.

**Recommended solution.** Define the meaning of every heatmap pixel explicitly.

For each price and time cell, retain a small set of quantities.

- Last observed size
- Maximum observed size
- Time-weighted mean size
- Observed duration
- Valid observation duration
- Fraction of valid time in which liquidity was present
- Missing-data coverage

Apply identical sampling rules when reconstructing equivalent live and historical intervals. Represent gaps as intervals. Historical backfill should subtract only the actual repaired interval.

**Benefit.** The heatmap becomes useful for recognizing persistent liquidity and distinguishing brief flashes from sustained interest.

**Trade-off.** Larger derived records and slightly greater calculation costs.

**Verification.** Replay the same raw segment through both implementations. Compare per-cell values and gap masks across live-to-history transitions.

Sierra Chart explicitly offers distinctions between maximum and last observed quantity in its historical market depth graph. That distinction is worth adopting because it changes the meaning of the visualization. [Sierra Chart Market Depth Historical Graph](https://www.sierrachart.com/index.php?ID=375&Name=Market_Depth_Historical_Graph&page=doc%2FStudiesReference.php)

### F14. Tape, delta and volume-profile coverage is inconsistent across panels

**High · P1 · Confirmed limitation · Medium**

**Implementation**

- [`S/projectx_market_trades.py`](../../../backend/app/services/projectx_market_trades.py#L22-L129) lines 22–129
- [`T/market.ts`](../../../frontend/src/pages/terminal/market.ts#L71-L98) lines 71–98 and 161–201
- [`T/Flow.tsx`](../../../frontend/src/pages/terminal/Flow.tsx#L13-L100) lines 13–100
- [`T/options.ts`](../../../frontend/src/pages/terminal/options.ts#L234-L238) lines 234–238
- [`B/sessionOrderFlow.ts`](../../../frontend/src/pages/bot/sessionOrderFlow.ts#L40-L46) lines 40–46

The current implementation does several things correctly.

- It preserves unknown trade direction.
- It avoids deduplicating trades solely because price, size and timestamp match.
- It identifies interrupted and incomplete live windows.
- It maintains separate cumulative profile bins.
- It bounds the retained trade list.

The main concerns are interpretive.

#### Delta uncertainty

The reported delta is $D = V_{\text{buy}} - V_{\text{sell}}$.

If unknown-side volume is $U$, the possible signed delta of the observed trades lies within $[D-U, D+U]$.

For example, 1,000 reported buy contracts, 900 sell contracts and 200 unknown contracts produce reported delta of +100. Its possible range is −100 to +300. The direction itself is uncertain.

Missing executions introduce additional uncertainty that cannot be bounded from the observed trades alone.

The archived session-flow implementation already includes useful handling of this uncertainty. I would extend it to the Terminal.

#### Volume profile

The profile uses a valid explicit convention.

1. Find the highest-volume observed price.
2. Start at that price.
3. Expand toward the adjacent price with higher volume.
4. Continue until at least 70% of observed volume is included.

Ties favor the lower observed price. That is a defensible value-area algorithm. Other platforms can disagree because they use different expansion and tie rules.

The more significant issue is that browser-created profile bins begin accumulating when the desk attaches. They are not necessarily a complete session distribution. The profile panel explains observed coverage better than the corresponding chart-level labels.

**Recommended solution.** Offer explicit profile anchors.

- Current observed window
- Full recorded Globex session
- Regular trading session
- User-selected range
- Anchored event range

Carry coverage and source into POC, VAH and VAL labels wherever they appear. Expose unknown-side uncertainty alongside delta and make partial-window status visually persistent.

**Benefit.** The trader knows what distribution and order-flow population are being interpreted.

**Trade-off.** Full-session reconstruction needs an efficient archive-backed aggregation path.

**Verification.** Compare dashboard totals, chart projections and independently aggregated recorded trades under restarts, gaps, missing classifications and session changes.

### F15. VWAP, opening range and session levels can disagree

**High · P1 · Reproduced in part · Medium**

**Implementation**

- [`B/botChartData.ts`](../../../frontend/src/pages/bot/botChartData.ts#L11-L14) lines 11–14 and 156–264
- [`B/BotSignalChart.tsx`](../../../frontend/src/pages/bot/BotSignalChart.tsx#L563-L576) lines 563–576
- [`T/market.ts`](../../../frontend/src/pages/terminal/market.ts#L42-L66) lines 42–66 and 284–319
- [`T/options.ts`](../../../frontend/src/pages/terminal/options.ts#L213-L226) lines 213–226
- [`S/bot_service.py`](../../../backend/app/services/bot_service.py#L3670-L3730) lines 3670–3730

The chart computes a volume-weighted typical price from loaded bars.

$$
VWAP_{\text{bars}} =
\frac{\sum_i V_i(H_i+L_i+C_i)/3}{\sum_i V_i}
$$

A trade-based VWAP uses a different calculation.

$$
VWAP_{\text{trades}} =
\frac{\sum_j P_j Q_j}{\sum_j Q_j}
$$

The chart's current approximation is reasonable for its inputs. However, the result can depend on the loaded timeframe and history coverage.

A one-minute chart with only 300 loaded bars covers approximately five hours. That may be far short of the complete 18:00 ET session. Loading older data can change the displayed VWAP.

The Terminal independently computes a fixed five-minute session context.

A second issue affects the developing five-minute candle. I reproduced a cache decision where a partial bar fetched at 09:30:01 did not require refresh at 09:34:41. The Terminal's 20-second context poll does not guarantee that the provider has supplied a newer partial bar.

Additional concerns include the following.

- The opening-range forming status is determined by time.
- The previous-session coverage test checks the beginning and internal gaps, but omits verification of the expected closing bucket.
- Previous-session resolution can be incomplete around exceptional holidays.

**Recommended solution.** Build a canonical session-statistics service with an explicit session calendar, confirmed start and end coverage, current partial-bar freshness, session and regular-hours anchors, source-specific VWAP labeling and calculation independent of the chart viewport.

Retain configurable chart-timeframe indicators, but distinguish the canonical session reference from the viewport-dependent approximation.

**Expected benefit.** The same session high, low, opening range and canonical VWAP remain stable across timeframe changes and panning.

**Trade-off.** Maintaining precise session statistics requires more explicit state ownership and careful reconciliation.

**Verification.** Compare 1m, 5m and 15m views, sparse and complete histories, midnight changes, opening-range completion and half-days. Panning should never alter a completed canonical session level.

### F16. Market clocks and historical calendars are inconsistent

**High · P1 · Confirmed · Medium**

**Implementation**

- [`T/market.ts`](../../../frontend/src/pages/terminal/market.ts#L147-L176) lines 147–176
- [`B/orderBook.ts`](../../../frontend/src/pages/bot/orderBook.ts#L129-L144) lines 129–144
- [`B/heatmapClock.ts`](../../../frontend/src/pages/bot/heatmapClock.ts#L27-L58) lines 27–58
- [`B/botCandleGaps.ts`](../../../frontend/src/pages/bot/botCandleGaps.ts#L279-L362) lines 279–362
- [`S/trading_day.py`](../../../backend/app/services/trading_day.py#L21-L30) lines 21–30, 84–108 and 126–158

The browser tape compares incoming provider timestamps against the viewing computer's clock.

The DOM also applies freshness rules relative to the browser clock. The heatmap has a more developed server-clock adjustment mechanism.

A viewing computer running several seconds behind the host can therefore cause valid prints to be rejected as future-dated, book snapshots to appear invalid, different panels to disagree about freshness and session transitions to occur inconsistently.

I verified that the frontend and backend correctly agree about the removal of the old 16:15–16:30 ET equity-futures halt from June 28, 2021 onward.

They differ on certain historical holiday exceptions. The backend has explicit overrides for particular Independence Day eves, Good Fridays and January 9, 2025. The frontend uses a more general recurring formula.

**Recommended solution.** Introduce one server-derived market clock for browser consumption.

Estimate browser offset using request timing and maintain elapsed time using a monotonic browser clock. Preserve the original provider event time separately.

Publish a shared, versioned session calendar covering the actual supported futures products and verified dated exceptions.

**Benefit.** Consistent freshness, gaps and market-session behavior across workstations.

**Trade-off.** Clock estimation needs an uncertainty indicator when network timing becomes asymmetric.

**Verification.** Simulate browser offsets of ±250 ms, ±2 seconds and ±10 seconds. Run parity fixtures around daylight saving, holidays and historical exceptions.

## 7. Terminal product and usability assessment

### 7.1 Component-by-component verdict

This assessment is based on the implemented layouts, controls, rendering and data behavior. I did not perform a live visual walkthrough.

| Component | Trading usefulness | Current limitation | Recommended direction |
|---|---|---|---|
| Candlestick chart | Essential | Forming wick and volume accuracy | Aggregate trades before presentation |
| DOM | High | Quality and scope ambiguity | Show trusted BBO, explicit depth scope and event-aware change |
| Resting liquidity | High | Previously observed quantities can look current | Age and state differentiation |
| Heatmap | High potential | Sampling, persistence and gap semantics | Occupancy and consistent replay |
| Footprint | High | Replay duplication | Deterministic execution accounting |
| Time & Sales | Moderate–high | Excessive raw information under bursts | Add grouped execution modes |
| Cumulative delta | High when contextualized | Unknown and missing volume | Confidence-aware delta |
| Volume profile | High | Observed-window dependency | Session and anchored profiles |
| VWAP | Essential | Multiple approximations and incomplete history | Stable canonical anchors |
| Opening range | High | Coverage can lag the clock | Explicit completion verification |
| Moving averages | Moderate | Warm-up dependency and duplicated interpretation | Keep optional and clearly scoped |
| QQQ walls | High research potential | Ranking and mapping uncertainty | Coverage and stability evidence |
| SPY confirmation | Moderate | Short-lived cross-market inference | Time-aligned reaction evidence |
| NDX positioning | Moderate–high | Basis and sample differences | Mapping quality and fixed-universe comparison |
| Equity participation | High potential | Sampled basket and individual feed delays | Coverage-weighted breadth and divergence |
| MNQ/MES pairing | High | Limited synchronization | Shared cursor, time alignment and relative movement |
| Workspace layouts | Good foundation | Too many competing information sources | Decision-specific layouts |

### F17. Selected options levels can remain visually authoritative after becoming stale

**High · P1 · Confirmed conditional defect · Small**

**Implementation**

- [`T/OptionsPanel.tsx`](../../../frontend/src/pages/terminal/OptionsPanel.tsx#L71-L88) lines 71–88 and 228–257
- [`T/options.ts`](../../../frontend/src/pages/terminal/options.ts#L138-L176) lines 138–176
- [`T/Chart.tsx`](../../../frontend/src/pages/terminal/Chart.tsx#L195-L209) lines 195–209
- [`B/qqqOverlay.ts`](../../../frontend/src/pages/bot/qqqOverlay.ts#L315) lines 315, 382 and 412–413

A user-selected strike can be retained as a copied line object. When a refreshed chain no longer contains that line, the chart can fall back to the saved object for strike selections.

The result is a selected level that retains an older mapped price and detail record, potentially surviving a chain outage or change in basis.

**Recommendation.** Bind selected options levels to stable underlying, expiry, strike, side, delivery and publication identity. Resolve the selection against each updated snapshot.

If the data becomes unavailable, explicitly fade the level with a last-observed timestamp or remove it. Support a separate deliberate historical pin for users who want to preserve an old level.

**Benefit.** A selected line cannot masquerade as current positioning after its source changes.

**Risk.** Selections may temporarily disappear during valid feed transitions.

**Verification.** Select a strike and then simulate basis movement, expiry changes, provider outage, stale data, contract rollover and disappearance of the strike.

### F18. The paired workspace lacks sufficient cross-market synchronization

**Medium · P2 · Confirmed product limitation · Medium**

**Implementation**

- [`T/TerminalPage.tsx`](../../../frontend/src/pages/terminal/TerminalPage.tsx#L136-L168) lines 136–168 and 277–289
- [`T/market.ts`](../../../frontend/src/pages/terminal/market.ts#L253-L272) lines 253–272
- [`T/Chart.tsx`](../../../frontend/src/pages/terminal/Chart.tsx#L139-L153) lines 139–153
- [`T/terminal.css`](../../../frontend/src/pages/terminal/terminal.css#L144-L170) lines 144–170

The paired MNQ/MES workspace correctly links timeframe selection and supports returning both charts to live. It deliberately suppresses the full tape in paired mode, which is a reasonable resource-management decision.

However, it lacks several capabilities necessary for dependable divergence analysis.

- Synchronized crosshair
- Shared historical time range
- Explicit market-data time difference between instruments
- Comparable return or volatility normalization
- A visible indication when one instrument is stale
- Automatic preservation of observed profile state across workspace reconstruction

The current narrow-layout behavior can also hide bid, ask and spread information that becomes especially important during volatile activity.

**Recommendation.** Provide two independent modes of synchronization.

1. **Time-linked**, with common cursor and viewport.
2. **Price-independent**, allowing separate price-axis scaling while maintaining time alignment.

Add a narrow comparison strip showing MNQ and MES returns over identical windows, latest observation age and the difference between the two observation clocks. Preserve BBO quality and spread visibility even at reduced width.

**Benefit.** A trader can distinguish actual Nasdaq/S&P divergence from mismatched sampling or chart position.

**Trade-off.** Some users prefer fully independent navigation. Synchronization should be individually switchable.

**Verification.** Replay two known synchronized series with one delayed by two seconds, then restore synchronization. The Terminal should show the delay and avoid declaring directional divergence during the invalid interval.

### 7.2 How I would redesign the main Terminal view

The current implementation already has a useful layout abstraction and presets. I would retain that system and create one primary **Execution Focus** preset.

```text
┌───────────────────────────────────────────────────────────────────┐
│ MNQ H27   Last   Bid / Ask   Spread   Feed age   Next event       │
├─────────────────────────────────────────────┬─────────────────────┤
│                                             │                     │
│                                             │  DEPTH + EXECUTIONS │
│              PRIMARY CHART                  │                     │
│                                             │  Bid   Price   Ask  │
│    VWAP · OR · previous session levels      │  Traded at price    │
│    Selected liquidity and options levels    │  Net depth change   │
│                                             │  Refill / depletion │
│                                             │                     │
├─────────────────────────────────────────────┼─────────────────────┤
│  Heatmap / Footprint / Flow                 │  MARKET CONTEXT     │
│                                             │                     │
│  One primary analytical view at a time      │  Participation      │
│                                             │  Volatility         │
│                                             │  Nearest levels     │
│                                             │  MES confirmation   │
├─────────────────────────────────────────────┴─────────────────────┤
│  Data coverage · gaps · recorder state · last verified timestamps │
└───────────────────────────────────────────────────────────────────┘
```

My product objective would be for the primary screen to answer five questions quickly.

1. Where is price relative to meaningful session structure?
2. Is liquidity improving or deteriorating?
3. Are aggressive executions moving price?
4. Are related markets participating?
5. How trustworthy and current is the evidence?

Detailed option chains, full model diagnostics and research statistics should remain available in focused views.

#### Information I would reduce

- Multiple simultaneous representations of the same options level.
- Repetitive bullish/bearish summaries derived from correlated inputs.
- Persistent display of low-confidence secondary walls.
- Dense numerical readouts whose interpretation requires opening a tooltip.
- Cached liquidity displayed with almost the same visual weight as live liquidity.

#### Information I would elevate

- Exact delivery identity.
- Spread and best-side freshness.
- Observed versus complete coverage.
- Event risk and time to the next scheduled release.
- Relative liquidity compared with the same time of day.
- Whether aggressive trades are producing price movement.

## 8. Options positioning and cross-market intelligence

This is the most sophisticated analytical area of TopSignal. It is also where interpretation can most easily outrun the evidence.

### 8.1 QQQ gamma exposure

The current approach in [`S/qqq_levels.py`](../../../backend/app/services/qqq_levels.py#L272-L341) lines 272–341 computes exposure approximately as follows.

$$
GEX_i = \Gamma_i \times OI_i \times 100 \times S^2 \times 0.01
$$

The aggregate calculation follows the call-minus-put convention.

$$
GEX_{\text{net}} = \sum GEX_{\text{calls}} - \sum GEX_{\text{puts}}
$$

This is a reasonable convention for estimating signed positioning under an assumed dealer inventory model.

It does not establish actual market-maker positioning. Open interest reflects outstanding contracts and cannot establish which participants hold the long or short exposure. [Options Industry Council explanation of open interest](https://www.optionseducation.org/referencelibrary/faq/general-information)

Cboe's own analysis of SPX zero-day options also illustrates why large observed volume need not imply proportionally large market-maker hedging demand. That research is useful context, although it does not validate a QQQ-to-MNQ trading strategy. [Cboe 0DTE market-impact analysis](https://www.cboe.com/insights/posts/volatility-insights-evaluating-the-market-impact-of-spx-0-dte-options)

#### What is particularly good

The existing implementation contains meaningful safeguards.

- Freshness checks on inputs.
- Separation by expiration.
- Independent OI peak ranking.
- Confidence and model-error checks.
- Conservative withholding of unreliable flip estimates.
- Time-aligned ETF and futures observations.
- Point-in-time archives.
- Distinction between model-derived and observed quantities.

### F19. A missing dominant strike can create a replacement wall eligible for reclaim

**High · P1, execution-sensitive · Reproduced · Medium**

**Implementation**

- [`S/qqq_chain.py`](../../../backend/app/services/qqq_chain.py#L227-L265) lines 227–265
- [`S/qqq_levels.py`](../../../backend/app/services/qqq_levels.py#L272-L341) lines 272–341
- [`S/topbot_reclaim.py`](../../../backend/app/services/topbot_reclaim.py#L93-L129) lines 93–129
- [`S/qqq_collector.py`](../../../backend/app/services/qqq_collector.py#L155-L171) lines 155–171 and 715–743

The chain merge is reasonably conservative when Public is unavailable and Webull has to provide the entire observed expiration.

The final wall calculation, however, requires fresh data on both sides of an expiration without requiring every significant strike to be current.

A missing or stale near-spot strike can suppress the gamma flip while leaving ranked walls available.

I tested a synthetic chain containing three options.

- A stale call at strike 500 with 20,000 open contracts.
- A fresh call at strike 501 with 100 open contracts.
- A fresh put at strike 499 with 100 open contracts.

The calculation excluded the large stale call, withheld the flip and ranked the smaller call. The reclaim wall-selection function accepted the resulting wall pair.

The existing owner, delivery, session, freshness and committed-publication checks remain important. They do not establish that the reported rank would survive the inclusion of missing rows.

**Recommended solution.** Calculate a separate confidence measure for each ranked level. Evaluate the following factors.

- Coverage near spot by side.
- Missing previous top-ranked strikes.
- Historical exposure of currently missing strikes.
- Rank separation between the first and second candidates.
- Provider disagreement.
- Rank stability across publications.
- Whether a missing candidate could plausibly outrank the selected wall.

Permit descriptive display with a coverage warning where appropriate. Withhold strategy eligibility when the rank cannot be established to the required standard.

**Benefit.** Fewer false wall migrations and more reliable strategy eligibility.

**Trade-off.** Some setups will be suppressed during incomplete sweeps.

**Verification.** Replay intentionally degraded chains, withholding the largest strike, random strikes, one side of a near-spot pair and individual providers. Compare selected walls with those from complete inputs.

### F20. QQQ and NDX futures mappings need explicit uncertainty

**High · P1 · Confirmed model limitation · Medium**

**Implementation**

- [`S/qqq_levels.py`](../../../backend/app/services/qqq_levels.py#L81-L111) lines 81–111
- [`S/topbot_reclaim.py`](../../../backend/app/services/topbot_reclaim.py#L148-L172) lines 148–172 and 240–301
- [`S/context_options.py`](../../../backend/app/services/context_options.py#L97-L178) lines 97–178
- [`S/spy_study.py`](../../../backend/app/services/spy_study.py#L93-L122) lines 93–122 and 213–242

The QQQ mapping uses the median relationship between the futures price and QQQ.

It retains up to eleven pairs, permits observations up to 115 seconds old within the smoothing history, uses a one-point deadband and rejects sufficiently unstable mappings.

The mapped strike is rounded to the futures tick.

$$
P_{\text{mapped}} =
K_{\text{QQQ}} \times
\operatorname{median}\left(\frac{F_{\text{MNQ}}}{S_{\text{QQQ}}}\right)
$$

The current instability rejection permits a residual of up to 20 futures points before rejection.

The reclaim detector uses a much smaller approach and recovery distance, including two-to-five-point bands.

These values have different purposes, but their relative scale deserves scrutiny. A mapping can be accepted while its residual is larger than the market movement being interpreted.

The reclaim detector also freezes its setup price during an approach while subsequent publications may update the mapped level for the same strike.

For NDX, the implementation uses an additive futures basis with stronger paired-observation requirements. This is appropriate for a directly comparable index relationship, although the inferred cash level, option parity inputs and observation timing still matter.

**Recommended solution.** Attach an uncertainty estimate to every mapped strike. Show the current mapped price, age and number of contributing pairs, current unsmoothed residual, recent residual dispersion, data source and effective uncertainty in MNQ points.

Render uncertain locations as narrow bands when warranted. For strategy evaluation, measure whether the uncertainty is sufficiently small relative to the setup's actual thresholds.

**Benefit.** Greater confidence that an apparent two-point wall reaction reflects market behavior.

**Trade-off.** Smoother mappings reduce visual movement while increasing responsiveness lag. The correct balance must be selected empirically.

**Verification.** Use historical synchronized ETF, index and futures observations. Evaluate mapping error separately at the cash open, during ordinary trading, around major releases and near expiration.

### F21. Options flow and regime labels imply more knowledge than the data provides

**High · P1 for interpretation · Reproduced · Small–Medium**

**Implementation**

- [`S/qqq_intelligence.py`](../../../backend/app/services/qqq_intelligence.py#L102-L157) lines 102–157 and 229–261
- [`S/context_options.py`](../../../backend/app/services/context_options.py#L364-L456) lines 364–456
- [`T/OptionsPanel.tsx`](../../../frontend/src/pages/terminal/OptionsPanel.tsx#L101-L148) lines 101–148

The QQQ snapshot-based flow calculation can associate a change in cumulative option volume with the latest available trade and quote relationship.

In the synthetic experiment, volume increased from 100 to 200 and the last trade was at a $2 ask. The calculated result classified all 100 incremental contracts as buys, with inferred premium of $20,000.

The provider observations do not establish that the previous 99 contracts traded at the ask. The dedicated option tick capture and prior-quote classification paths offer better evidence, subject to their own coverage and timing limitations.

The regime calculation also uses mechanical thresholds. It derives interpretations such as pinning, mean reversion and acceleration from the signed gamma convention, proximity, concentration and 0DTE share. These are hypotheses.

**Recommendation.** Separate the information into three clearly identified categories.

| Category | Examples |
|---|---|
| Observed | Cumulative volume, available individual trades, quotes, OI, published Greeks |
| Estimated | Quote-classified premium, modeled GEX, projected wall location, volume-delta proxy |
| Hypothesized | Dealer hedging pressure, pinning tendency, directional acceleration |

Use separate metrics for observed tick-based premium and snapshot-inferred turnover.

Rename model confidence to something explicit such as **input coverage and model fit**. A well-fitting gamma model has not necessarily demonstrated a predictive advantage.

**Benefit.** Reduces the risk of treating model assumptions as direct evidence of institutional behavior.

**Trade-off.** The interface may appear less decisive. Its interpretations become more defensible.

**Verification.** Compare snapshot-inferred activity with periods having high-quality individual option trade coverage. Measure directional agreement, premium error, missing volume and instability by spread and activity.

### F22. Native NQ, QQQ and index GEX comparisons require harmonized scopes

**Medium–High · P2 · Confirmed limitation · Medium**

**Implementation**

- [`S/nasdaq_gex_model.py`](../../../backend/app/services/nasdaq_gex_model.py#L15-L21) lines 15–21 and 59–184
- [`S/nasdaq_gex_import.py`](../../../backend/app/services/nasdaq_gex_import.py#L18) lines 18 and 86–102
- [`S/nasdaq_gex_store.py`](../../../backend/app/services/nasdaq_gex_store.py#L199-L241) lines 199–241
- [`S/context_options.py`](../../../backend/app/services/context_options.py#L181-L293) lines 181–293 and 308–321
- [`T/OptionsPanel.tsx`](../../../frontend/src/pages/terminal/OptionsPanel.tsx#L24-L26) lines 24–26
- [`T/context.ts`](../../../frontend/src/pages/terminal/context.ts#L98-L199) lines 98–199

The native NQ model uses a Black-76-style futures option calculation with a zero-rate assumption and sticky implied volatility treatment for repricing.

The source can be a daily chain export with a more current futures price mark. The current price can be live while the underlying option-position inventory and implied volatility assumptions remain older.

Meanwhile, automatic QQQ scope can represent the nearest relevant expiration, and native NQ can cover a broader expiration set.

The NDX and SPX context implementations also have different coverage, settlement, pricing and pair-eligibility conditions.

Comparing these signs without matching scopes can create the appearance of disagreement or confirmation when the inputs represent different markets and exposure horizons.

**Recommendation.** Add a comparison matrix.

| Property | QQQ | NDX | Native NQ | SPY/SPX |
|---|---|---|---|---|
| Expiry set | Explicit | Explicit | Explicit | Explicit |
| OI effective time | Shown | Shown | Shown | Shown |
| Quote age | Shown | Shown | Shown | Shown |
| Underlying mark age | Shown | Shown | Shown | Shown |
| Strike coverage | Percentage | Percentage | Percentage | Percentage |
| Model assumptions | Published Greeks | Published or modeled | Repriced model | Published or modeled |
| Mapping uncertainty | Points | Points | Basis | Points |

Use a deadband around small net exposures before declaring sign disagreement. Compare matched expiration horizons first.

**Benefit.** More meaningful interpretation of apparently confirming options markets.

**Trade-off.** Strict matching reduces the number of situations where a simple comparison is available.

**Verification.** Replay identical underlying observations under different expiry sets and coverage levels. Determine whether cross-market confirmation survives scope harmonization.

### F23. Cross-market participation is useful but currently too easy to overinterpret

**Medium–High · P2 · Confirmed limitation · Medium**

**Implementation**

- [`S/context_participation.py`](../../../backend/app/services/context_participation.py#L10-L14) lines 10–14, 50–115 and 134–245
- [`S/context_scanner.py`](../../../backend/app/services/context_scanner.py#L22-L36) lines 22–36, 98–120 and 142–173
- [`S/context_feed.py`](../../../backend/app/services/context_feed.py#L10-L33) lines 10–33
- [`S/webull_context.py`](../../../backend/app/services/webull_context.py#L319-L369) lines 319–369
- [`T/ContextPanel.tsx`](../../../frontend/src/pages/terminal/ContextPanel.tsx#L69-L70) lines 69–70 and 165–180

The existing participation basket contains eight large Nasdaq constituents. It combines sampled observations, momentum, movement relative to VWAP, breaks and subsequent reclaims. This is genuinely useful research infrastructure.

However, the basket cannot exactly reconstruct Nasdaq-100 participation. The symbols are sampled at different effective times, and equal-weighted participation is a different quantity from index contribution.

The absorption-style interpretation derived from QQQ relative volume and signed pressure also measures a different market from the MNQ order book.

The option scanner has an additional selection issue. Rotating attention toward active instruments can make observed premium and volume sensitive to what was selected for sampling.

**Recommended solution.** Separate four measures.

1. Equal-weighted participation across a fixed basket.
2. Point-in-time index contribution where trustworthy weights are available.
3. QQQ trade and price response.
4. MNQ trade and price response.

Display the number of valid constituents, oldest observation and estimated time alignment. Report rotating option samples separately from fixed-universe totals.

**Benefit.** Disagreement between the basket and futures becomes informative without claiming complete index coverage.

**Trade-off.** Stricter alignment produces more unavailable intervals.

**Verification.** Evaluate fixed and rotating universes independently. Compare MNQ movement with matched-time basket returns and quantify the effect of removing delayed constituents.

## 9. Provider architecture and unused capabilities

### 9.1 ProjectX

#### Current implementation

ProjectX is responsible for most real-time futures activity.

- Contract discovery
- Candle history
- Streaming price and trades
- Depth and quote data
- Account updates
- Orders and positions
- Broker reconciliation

The implementation already includes per-user stream reuse, bounded queues, owner scoping, session protection, reconnect handling and independent recording.

ProjectX documents a significant operational constraint. A newer API-key session connecting to the Market Hub can replace a previous session for the same user, while the User Hub remains connected. [ProjectX real-time sessions](https://gateway.docs.projectx.com/docs/realtime/)

The protected shared session arrangements in [`S/projectx_market_session.py`](../../../backend/app/services/projectx_market_session.py#L51-L75) lines 51–75 and 110–127 are therefore worth preserving.

#### Published request limits

ProjectX documented the following limits at review time. Current usage was not measured. [ProjectX rate limits](https://gateway.docs.projectx.com/docs/getting-started/rate-limits/)

| Endpoint class | Published limit |
|---|---:|
| Historical bars | 50 requests per 30 seconds |
| Other endpoints | 200 requests per 60 seconds |

### F24. Provider request budgets are distributed across independent consumers

**High · P1 · Conditional risk · Medium–Large**

**Implementation**

- [`B/BotSignalChart.tsx`](../../../frontend/src/pages/bot/BotSignalChart.tsx#L171-L211) lines 171–211
- [`T/market.ts`](../../../frontend/src/pages/terminal/market.ts#L284-L319) lines 284–319
- [`S/trade_history_sync.py`](../../../backend/app/services/trade_history_sync.py#L102-L125) lines 102–125
- [`S/trade_progress_recorder.py`](../../../backend/app/services/trade_progress_recorder.py#L214-L229) lines 214–229
- [`S/projectx_client.py`](../../../backend/app/services/projectx_client.py#L795-L817) lines 795–817
- [`A/bot_worker.py`](../../../backend/app/bot_worker.py#L521-L575) lines 521–575

The frontend has a useful prioritized history-request scheduler and background-concurrency restrictions.

The trade-history worker has its own pacing. The trade-progress recorder periodically reconciles account positions. Other components independently request account data, market history and execution state.

I did not identify a single comprehensive provider budget coordinating all these consumers across the relevant processes.

For example, the history synchronizer deliberately spaces requests by 650 ms. That alone has a theoretical rate near 92 requests per minute during sustained work. Those requests can overlap with account refresh, trading, reconciliation and other activities.

**Recommended solution.** Implement provider-aware admission accounting with separate protected priorities.

| Priority | Operations |
|---|---|
| 1 | Authorized protective management and emergency reconciliation |
| 2 | Broker state verification and unresolved submissions |
| 3 | Required live execution reads |
| 4 | Active Terminal market data |
| 5 | Historical chart repair |
| 6 | Optional background synchronization and research |

Keep execution mutations governed by their existing deadlines and safety rules. Optional activity should relinquish capacity first.

Start by measuring all request starts, including retries, across the provider identity.

**Benefit.** Reduced probability that background data activity interferes with high-priority broker operations.

**Trade-off.** A centrally coordinated budget can itself become a bottleneck. Use simple local accounting with conservative process-specific reservations before adding stronger coordination.

**Verification.** Use a fake REST transport with simulated rate limits. Replay an opening burst with two charts, history loading, simultaneous account refresh and exit reconciliation. Confirm optional requests yield before protected operations.

#### Underused ProjectX opportunities

The largest opportunity is already present in the data you receive.

1. Reconstruct trustworthy provisional candles from trade events.
2. Persist comparable display and worker book-quality metrics.
3. Calculate price response to aggressive volume.
4. Measure spread recovery and depth resilience.
5. Compare provider-reported trade side with contemporaneous quotes where timing permits.

These offer greater immediate value than adding another futures feed.

### 9.2 Webull

The current implementation uses Webull for QQQ streaming, option and underlying observations, equity context, adaptive stock-tick collection and rotating option coverage.

Relevant implementations include [`S/webull_tape.py`](../../../backend/app/services/webull_tape.py#L295-L381) lines 295–381, [`S/webull_options.py`](../../../backend/app/services/webull_options.py#L153-L251) lines 153–251, [`S/context_stock_ticks.py`](../../../backend/app/services/context_stock_ticks.py#L57-L126) lines 57–126 and [`S/qqq_health.py`](../../../backend/app/services/qqq_health.py#L138-L189) lines 138–189 and 205–216.

Webull's published production limits include 300 requests per minute for various individual stock and option data endpoints. Its counters are described as endpoint-specific. [Webull rate limits](https://developer.webull.com/apis/docs/rate-limits/)

Webull also documents MQTT subscription behavior, including the requirement to resubscribe after a connection fails. [Webull data streaming](https://developer.webull.com/apis/docs/market-data-api/data-streaming-api/)

The existing `270/300` primary endpoint target is directionally sensible. The provider's additional access and device restrictions remain relevant. [Webull market-data FAQ](https://developer.webull.com/apis/docs/market-data-api/faq/)

#### Existing entitlement evidence

The [repository's Webull capability receipt](../../webull-context.md#L16) reports successful historical observations of the following data.

- QQQ and SPY top-of-book information and trades.
- Eight constituent stock snapshots and trades.
- Multiple ETF and index option roots.
- Individual option transactions.
- Certain option historical bar requests.
- Sector rankings and most-active lists.

The receipt also describes an upgraded connection and symbol allowance, alongside interruptions to the existing QQQ stream during concurrent-connection experiments.

I did not independently verify current billing, entitlement status, connection counts or production delivery.

#### My recommendations

| Potential capability | Value | Recommendation |
|---|---|---|
| Option historical minute bars | High | Use for reconciliation against captured volume and identifying missing intervals |
| More complete observed option trade classification | High | Improve coverage near relevant strikes before widening the universe |
| Fixed additional equity breadth | Medium–high | Expand cautiously after historical coverage and request-budget testing |
| Sector rankings | Medium | Archive point-in-time observations before using them in studies |
| Most-active symbol lists | Medium | Useful for scanner context, subject to selection bias |
| Provider-defined capital-flow buckets | Low–medium | Validate the methodology before relying on them |
| Additional concurrent MQTT connections | Uncertain | Avoid expanding given the documented interruption history |
| NOII, deeper equity depth and stock footprints | Unverified availability | Do not assume entitlement |
| Webull futures data | Unverified availability | No demonstrated need to add it |

I would keep the current conservative MQTT arrangement unless an isolated, independently authorized verification establishes that additional subscriptions preserve existing coverage.

The most promising Webull improvement is **using independent option bar totals to quantify the completeness of individual trade capture**. That gives you a way to measure how much confidence the premium-flow tools deserve.

### 9.3 Public

The Public integration is useful for option-chain access, quotes and complementary positioning data.

[`S/public_qqq.py`](../../../backend/app/services/public_qqq.py#L20) lines 20 and 101–174 implements shared pacing and yields capacity to important work.

Public's changelog announced a global increase to ten requests per second per account. [Public API changelog](https://public.com/api/docs/changelog)

The existing roughly 150 ms pacing is conservative relative to that published figure.

#### Improvements worth investigating

- Preserve source-specific chain coverage.
- Compare provider disagreements in OI, gamma, IV and quote timestamps.
- Track delays between the first and last expiration in a sweep.
- Record whether a wall ranking depends on one provider being available.
- Use provider-specific observations as an independent quality check.

Public's documented WebSocket functionality for account order and trade updates does not establish that it can replace the current option-market observation architecture. [Public API changelog](https://public.com/api/docs/changelog)

I would continue using the existing chain integration. [Public option-chain endpoint](https://public.com/api/docs/resources/market-data/get-option-chain)

### 9.4 Databento

The filesystem-based historical architecture is correct for this environment.

Relevant implementation includes [`S/databento_cache.py`](../../../backend/app/services/databento_cache.py#L1045-L1060) lines 1045–1060, 3278–3286 and 3312–3315, [`S/probabilistic_data.py`](../../../backend/app/services/probabilistic_data.py#L31-L74) lines 31–74 and [`U/build_databento_cache.py`](../../../backend/tools/build_databento_cache.py).

The cache respects important point-in-time and delivery-specific boundaries.

I found no compelling reason to move historical candle arrays into PostgreSQL or restore the retired historical cloud-storage pattern.

### F25. Some historical coverage statistics omit entirely absent buckets

**Medium · P2 · Confirmed · Small–Medium**

[`S/probabilistic_data.py`](../../../backend/app/services/probabilistic_data.py#L31-L74) lines 31–74, `aggregate_observed_minutes()`, calculates missing-minute counts for five-minute groups containing at least one input row.

A completely absent five-minute interval does not create a group and therefore adds nothing to that missing-minute counter.

Databento explicitly states that an OHLCV record is omitted when no trade occurs during an interval. [Databento OHLCV specification](https://databento.com/docs/schemas/ohlcv)

Consequently, an absent bucket alone cannot prove a data outage.

**Recommendation.** Compute an independent expected-session grid and classify intervals as scheduled closure, observed complete, observed partial, no recorded trades, known recording loss or unknown coverage.

Preserve the number of observed source minutes alongside each aggregated research candle.

**Benefit.** More reliable historical comparisons and sensitivity analyses.

**Trade-off.** Historical no-trade intervals may remain unresolved when no supplementary evidence exists.

**Verification.** Test complete missing buckets, partially populated buckets, scheduled closures, mixed-delivery groups and known source truncation.

#### Additional Databento opportunity

If existing licensed archives already include suitable MBP-10 data, they could serve as a useful independent reconstruction reference. Databento's MBP-10 schema includes venue sequence information and detailed book information. [Databento MBP-10](https://databento.com/docs/schemas/mbp-10)

I have not established that this dataset is present in the subscription or cache. I would check the existing inventory before considering any additional purchase.

## 10. Performance and high-volatility behavior

### 10.1 What the code establishes

The following figures are configured behavior, queue capacities or mathematical bounds. **None is a measured latency.**

| Path | Current implementation |
|---|---:|
| Price SSE coalescing | 250 ms default |
| Trade SSE batching | 100 ms |
| Trade batch capacity | 256 events |
| Default subscriber queue | 512 events |
| DOM presentation | 200 ms |
| Resting-liquidity projection | Approximately 100 ms |
| Live heatmap depth sampling | 500 ms |
| Heatmap trade grouping | Approximately 250 ms |
| Terminal profile calculation | 1 second |
| Session statistics refresh | 20 seconds |
| Healthy candle reconciliation | 15 seconds |
| Degraded candle reconciliation | 3 seconds |
| QQQ Terminal polling | 6 seconds |
| Native NQ Terminal polling | 30 seconds |
| Cross-market Terminal polling | 2 seconds |
| SPY Terminal polling | 1 second |
| Event-loop stall warning threshold | 1 second |

#### Theoretical trade-stream throughput

The trade SSE implementation processes up to 256 queued events after a 100 ms batching wait.

Ignoring serialization, scheduling, network and client overhead, this implies an idealized upper envelope of approximately $256 / 0.1 = 2{,}560$ events per second. The actual sustainable rate is lower.

The 512-event queue provides limited burst absorption when the incoming rate exceeds that consumer's drain rate.

This limit applies to the viewer path. The independent recorder has a separate receive path whose capacity was not measured.

[`S/projectx_market_trades.py`](../../../backend/app/services/projectx_market_trades.py#L22-L46) lines 22–46 and 86–129 already implements responsible bounded-loss reporting. The next step is to establish how frequently it operates near those limits.

### F26. Independent recording includes avoidable blocking work in the receive loop

**High · P1 · Confirmed architecture, profiling required · Large**

**Implementation**

- [`U/record_market_depth.py`](../../../backend/tools/record_market_depth.py#L258-L353) lines 258–353
- [`U/depth_recording.py`](../../../backend/tools/depth_recording.py#L120-L148) lines 120–148 and 169–197
- [`U/depth_totals.py`](../../../backend/tools/depth_totals.py#L185-L206) lines 185–206
- [`U/depth_features.py`](../../../backend/tools/depth_features.py#L45-L69) lines 45–69

The recorder has valuable features.

- Independent operation
- Explicit connection and gap events
- Monotonic timing
- Segment sealing
- Compression
- Checksums
- Storage capacity protection
- Reconnect handling

However, the receive loop also performs synchronous or directly awaited work.

This includes event encoding, compression, segment management and a periodic contract-roll lookup. The latter uses a separate thread for its HTTP request, but the receiving coroutine still awaits the result before continuing.

Optional contract-total derivation is also invoked in the append path when enabled.

The feature accumulator intentionally raises an error if its combined rolling activity exceeds 200,000 trade and change entries over the relevant 15-second window. If enabled, that optional processing failure can propagate into the raw recorder's invalid-event and reconnect path.

I have no evidence that production activity has reached that threshold.

**Recommended solution.** Preserve the independent recorder while separating its internal priorities.

```text
Network receive
      ↓
Timestamp and validate envelope
      ↓
Bounded ordered raw-event buffer
      ↓
Dedicated sequential segment writer
      ↓
Sealed and verified recording
      ↓
Optional totals and research derivation
```

Perform roll discovery independently using a single outstanding lookup and a delivery-generation boundary. Ensure any low-latency publication required by existing collectors continues without waiting for the entire segment to seal.

**Expected benefit.** More predictable capture during disk stalls, contract discovery delays and heavy market bursts.

**Trade-off.** Buffering creates a bounded amount of uncommitted data. The implementation needs explicit queue-age monitoring, durable gap accounting and crash recovery.

**Verification.** Replay synthetic and archived bursts while injecting disk delays, slow rollover responses, segment sealing and feature-budget exhaustion. The raw recorder must remain independent of optional derivation. Every missing event interval must be accounted for.

### F27. Trade-progress recording can discard critical lifecycle events with market updates

**High · P1 · Conditional risk · Medium–Large**

**Implementation**

- [`S/trade_progress_recorder.py`](../../../backend/app/services/trade_progress_recorder.py#L154-L185) lines 154–185, 206–229, 252–294, 351–365 and 409–429
- [`S/trade_progress.py`](../../../backend/app/services/trade_progress.py#L78-L84) lines 78–84, 311–327 and 362–389
- [`S/trade_progress_store.py`](../../../backend/app/services/trade_progress_store.py#L89-L122) lines 89–122

The trade-progress recorder handles orders, fills, position information and market quotes. It has bounded buffering, database retry logic, conflict handling, position reconciliation and restart recovery. Those are good decisions.

The concern is that high-frequency quote events and low-frequency, irreplaceable lifecycle events share a bounded queue.

When overflow occurs, the recovery behavior can discard pending entries and perform reconciliation against current open positions.

A position snapshot cannot always reconstruct a trade that opened and closed entirely during the lost interval. It also cannot recreate the precise bid/ask market context surrounding fills.

The shutdown path can additionally stop the writer before every queued callback has been consumed.

**Recommended solution.** Separate lifecycle events from replaceable market observations.

- Orders, fills and position transitions receive an ordered protected queue.
- Quote updates receive a bounded coalescing queue where appropriate.
- Both retain receipt time and ordering information.
- Shutdown first stops producers, then drains accepted critical events within a bounded period.
- Any unresolved interval receives an explicit account-scoped coverage marker.

**Benefit.** More dependable trade reconstruction, excursion analysis, fill review and future video reconstruction.

**Trade-off.** Merging multiple queues requires careful event-time and receipt-time semantics.

**Verification.** Inject a quote flood containing a short-lived trade, order revisions, duplicate fills, voided fills, database contention and shutdown. Verify each durable lifecycle event and explicitly classify any lost quote coverage.

### F28. Frontend work scales unnecessarily with book and tape size

**Medium–High · P2 · Confirmed work, profiling required · Medium**

**Implementation**

- [`T/market.ts`](../../../frontend/src/pages/terminal/market.ts#L194-L228) lines 194–228 and 253–272
- [`B/orderBook.ts`](../../../frontend/src/pages/bot/orderBook.ts#L129-L145) lines 129–145
- [`T/options.ts`](../../../frontend/src/pages/terminal/options.ts#L228-L243) lines 228–243
- [`B/heatmapTrades.ts`](../../../frontend/src/pages/bot/heatmapTrades.ts#L51-L86) lines 51–86
- [`B/BotSignalChart.tsx`](../../../frontend/src/pages/bot/BotSignalChart.tsx#L563-L576) lines 563–576 and 3793–3834

The Terminal has useful controls on rendering frequency, memoization, visibility and incremental chart updates. Several remaining computational patterns deserve measurement.

#### Depth processing

Every 200 ms, the Terminal can perform the following work.

1. Copy and sort received bids and asks.
2. Construct temporary maps.
3. Calculate net changes.
4. Publish a new desk snapshot.
5. Trigger dependent level calculations.
6. Sort depth again to identify the largest observed size.

The last operation can be performed with a linear scan. The larger opportunity is to avoid reconstructing unchanged book state for every consumer.

#### Heatmap bubbles

The implementation can maintain approximately 20,000 grouped bubbles and a larger identifier collection.

Pruning currently scans retained collections. View generation clones and sorts retained bubble data. That is bounded, but expensive enough to profile during active use.

#### Profile and flow

The live profile rematerializes and sorts its distribution. Rolling order-flow calculations scan retained prints. These are manageable at modest volume but can become expensive during bursts.

**Recommended solution**

- Introduce immutable, revision-keyed depth snapshots.
- Avoid publishing unchanged book revisions.
- Cache top-N and largest-level summaries.
- Use time-indexed eviction for retained bubbles.
- Maintain rolling buy/sell buckets incrementally.
- Reuse sorted profile structures where practical.
- Render each panel at an appropriate rate.
- Profile React commits before introducing a Web Worker.

**Expected benefit.** Lower allocation pressure and fewer dropped frames, particularly with the heatmap and multiple analytical panels open.

**Trade-off.** Incremental structures increase state-management complexity. Validate them against simple reference implementations.

**Verification.** Measure JavaScript CPU time, main-thread blocking, garbage collection, heap growth, component renders, animation-frame timing and data-to-paint delay during identical replay sessions.

### F29. Optional options calculations and full-chain polling can consume resources unnecessarily

**Medium · P2 · Confirmed design · Small–Medium**

**Implementation**

- [`T/TerminalPage.tsx`](../../../frontend/src/pages/terminal/TerminalPage.tsx#L136-L145) lines 136–145 and 188–192
- [`T/options.ts`](../../../frontend/src/pages/terminal/options.ts#L138-L176) lines 138–176
- [`A/nasdaq_gex_routes.py`](../../../backend/app/nasdaq_gex_routes.py#L19-L51) lines 19–51
- [`S/terminal_options.py`](../../../backend/app/services/terminal_options.py#L8-L56) lines 8–56

The Terminal options hook can continue requesting detailed chain data while the associated analytical panel is not visible.

The backend correctly bounds concurrent chain readers and performs work off the event loop. The endpoint also uses existing collector publications. The observed frontend polling does not necessarily create an upstream option-chain request for every browser poll.

There is still potential duplication in calculation, serialization, transfer and browser parsing.

**Recommendation.** Separate compact level publications required for chart overlays, detailed chain requests required only by visible analytical views, and historical research requests.

Use a publication ID to avoid retransmitting or recalculating unchanged chain data. Suspend detailed polling when it has no active consumer.

**Benefit.** Less backend CPU, smaller payloads and fewer unnecessary React updates.

**Trade-off.** The options panel may need an immediate catch-up request when reopened.

**Verification.** Measure response-byte totals, calculation duration, reader contention and browser parsing with the panel visible, hidden and in paired mode.

### 10.2 How the system may behave during difficult market conditions

These are engineering stress scenarios derived from the implementation. No actual incidents are asserted.

| Scenario | Most likely pressure | Practical concern |
|---|---|---|
| 09:29–09:30 ET | Chart initialization, option session startup, high trade rates | Incomplete first bars and changing wall coverage |
| 09:30–09:35 ET | High depth turnover, print bursts, rapidly changing spreads | Footprint duplication, missed wicks, stale five-minute levels |
| Scheduled 08:30 release | Rapid repricing with some cash-market inputs unavailable | Misleading cross-market confirmation |
| FOMC announcement | Fast bid/ask changes and changing option quotes | Mapping residuals and sampler delay |
| Sudden liquidity withdrawal | Multiple book updates within one display interval | Net changes obscure the withdrawal and recovery sequence |
| Provider reconnect | Incomplete book, old references, subscription recovery | False readiness before sufficient new evidence exists |
| Browser sleep and resume | Retained history replay and stale clocks | Duplicate footprint totals and artificial gaps |
| Contract rollover | Different delivery-discovery times | Chart, DOM and studies referencing different contracts |
| Disk contention | Compression, SQLite commits, backups | Recorder backlog and delayed context publication |

### 10.3 Proposed benchmark program

The first benchmark should use recorded market activity and preserve the original event order and timing. It should be performed in an isolated environment, without trading credentials or production writes.

#### Replay dataset

Select representative sessions by independently measured event-rate percentiles.

- Ten ordinary trading sessions.
- At least five active opening periods.
- Several scheduled high-volatility releases.
- One or more genuine feed interruptions.
- A rollover transition.
- A partial or shortened session.

Then replay at wall-clock speed, 2× and 5× speed, with additional synthetic bursts. The accelerated runs test capacity. Only the original-speed runs represent realistic timing.

#### Proposed acceptance targets

These are initial engineering objectives to validate against measured baselines.

| Measurement | Proposed target |
|---|---|
| Silent delivery mismatches | Zero |
| Unaccounted raw recording loss | Zero |
| Footprint duplicate volume | Zero |
| Canonical book divergence after accepted events | Zero |
| Invalid book labeled fully live | Zero |
| Backend receive-to-processing latency | p99 below 25 ms during sustained normal replay |
| Backend event-loop lag | p99 below 25 ms, with separate reporting above 100 ms |
| DOM receive-to-visible latency | p95 below 150 ms after suitable cadence optimization |
| Trade receive-to-visible latency | p95 below 150 ms |
| Provisional candle OHLC discrepancy | Zero for complete accepted trade input |
| Chart frame time | p95 below 16.7 ms on the intended viewing hardware |
| Browser main-thread tasks exceeding 50 ms | Minimize and investigate every recurring source |
| Recorder backlog | Stable during sustained real-speed replay and demonstrably recoverable after bursts |
| Database locks delaying safety operations | Separately measured, bounded and alarmed |
| Memory | No sustained upward trend after bounded collections reach capacity |

I would modify these targets based on actual hardware and network observations. They should never justify losing market events or weakening execution controls.

#### Instrumentation required

Every important observation should be traceable through these stages.

```text
Provider timestamp
        ↓
Host network receipt
        ↓
Decode and normalization
        ↓
Book or trade aggregation
        ↓
Persistence / publication
        ↓
SSE serialization and send
        ↓
Browser receipt
        ↓
State application
        ↓
Visible screen update
```

Collect p50, p95, p99 and worst interval measurements per stage.

Use monotonic timing for intervals within each process. Use clock-offset estimates and uncertainty when comparing different machines.

The existing [`S/event_loop_monitor.py`](../../../backend/app/services/event_loop_monitor.py#L18-L46) lines 18–46 primarily reports stalls of one second or longer. That catches major incidents but is too coarse to identify the delays a discretionary scalper will notice.

I would supplement it with lightweight latency histograms, queue-age metrics and a small rolling diagnostic buffer.

## 11. Backend reliability and operational architecture

### F30. Shutdown sequencing can delay the execution-worker stop request

**High · P1 · Confirmed conditional risk · Medium**

**Implementation**

- [`R/serve-production-backend.py`](../../../scripts/serve-production-backend.py#L28-L37) lines 28–37 and 67–73
- [`A/main.py`](../../../backend/app/main.py#L395-L411) lines 395–411
- [`A/bot_worker.py`](../../../backend/app/bot_worker.py#L264-L282) lines 264–282 and 998–1006
- [`S/trade_history_sync.py`](../../../backend/app/services/trade_history_sync.py#L237-L241) lines 237–241
- [`S/trade_progress_recorder.py`](../../../backend/app/services/trade_progress_recorder.py#L444-L448) lines 444–448
- [`S/topbot_study_worker.py`](../../../backend/app/services/topbot_study_worker.py#L121-L126) lines 121–126
- [`S/historical_trade_excursions.py`](../../../backend/app/services/historical_trade_excursions.py#L296-L300) lines 296–300
- [`R/run-production.ps1`](../../../scripts/run-production.ps1#L311-L324) lines 311–324, 509–537 and 582–585

During application shutdown, several auxiliary services are stopped before the execution worker receives its stop request.

Some of those auxiliary services have joins with 35-second timeouts. The sum of the nominal sequential join budgets exceeds the launcher's 45-second forced termination interval.

Those are maximum waits. I have no evidence that normal shutdown actually takes that long.

A related concern is that some frontend failure paths can result in the broader production application being restarted.

**Recommended solution.** Introduce an explicit shutdown barrier.

1. Immediately prevent new exposure-increasing work.
2. Preserve already-authorized protection and reconciliation obligations.
3. Signal all auxiliary producers to stop.
4. Drain critical persistence.
5. Wait for independent shutdown tasks under a common deadline.
6. Verify final worker and recorder status.
7. Terminate only within the established host safety policy.

Recover the frontend independently where operationally possible. Preserve the release system's existing flatness checks and preparation gates.

**Benefit.** Predictable shutdown and a smaller chance that auxiliary work interferes with execution safety.

**Trade-off.** Shutdown coordination requires careful distinction between denying new entries and finishing existing protective management.

**Verification.** Inject slow history synchronization, blocked SQLite writes, frontend failure and active reconciliation. Assert that new exposure is prohibited promptly and existing obligations remain accounted for.

### F31. Closing the last viewer can create an artificial research-tape gap

**High for research integrity · P1 · Confirmed · Small**

**Implementation**

- [`A/main.py`](../../../backend/app/main.py#L287) lines 287 and 362–364
- [`S/terminal_depth.py`](../../../backend/app/services/terminal_depth.py#L127-L132) lines 127–132 and 177–200
- [`S/projectx_order_book.py`](../../../backend/app/services/projectx_order_book.py#L513-L527) lines 513–527
- [`S/short_signal_research.py`](../../../backend/app/services/short_signal_research.py#L62-L70) lines 62–70, 94–114, 205–226 and 324–365

The depth registry intentionally keeps a warm connection after the last viewer leaves. It also emits a `viewer_capture_paused` event when the final subscriber is removed.

The short-signal research observer processes capture gaps and can break its own continuous print window in response.

For applicable MNQ research scopes, the study requires ten completed minutes of coverage. An artificial gap can therefore invalidate roughly ten to eleven minutes of subsequent research evidence even if the retained provider connection remained healthy.

The warm-up supervisor itself creates and immediately closes temporary subscriptions.

I found no evidence that this particular path interrupts the independent raw recorder or directly changes execution state.

**Recommendation.** Give the observation channels distinct failure meanings.

- Browser capture paused
- Research observation interrupted
- Provider transport disconnected
- Subscription rejected
- Actual trade-event loss
- Market closed

Only genuine research-stream discontinuities should invalidate the corresponding research window.

**Benefit.** Reliable background research independent of browser visibility.

**Trade-off.** More explicit event-type handling.

**Verification.** Run a synthetic continuously receiving research stream, attach and remove the last viewer, and verify unchanged coverage. Then inject a real disconnect and confirm the research window invalidates.

### F32. Research timing can precede actual feature availability

**High for research validity · P1 · Confirmed timing distinction · Medium**

**Implementation**

- [`S/qqq_collector.py`](../../../backend/app/services/qqq_collector.py#L59-L67) lines 59–67 and 715–743
- [`S/qqq_history.py`](../../../backend/app/services/qqq_history.py#L44-L68) lines 44–68
- [`S/topbot_reclaim.py`](../../../backend/app/services/topbot_reclaim.py#L93-L129) lines 93–129
- [`S/webull_context.py`](../../../backend/app/services/webull_context.py#L349-L369) lines 349–369, 399–408 and 459–461
- [`S/context_research.py`](../../../backend/app/services/context_research.py#L105-L141) lines 105–141 and 186–225

The QQQ system deliberately publishes its calculated data to the display before the archive transaction completes. The reclaim strategy has a more conservative dependency on committed data. Historical research queries can use the earlier publication timestamp.

The context implementation also creates a frame timestamp before saving the frame and assigning it to the latest visible publication. Its research simulation uses a new market observation at least one second after the frame timestamp.

That delay is a meaningful safeguard, but it does not guarantee that a browser could have received or acted on the signal by the simulated time, particularly during storage or polling delays.

**Recommendation.** Preserve separate timestamps for the following events.

- Underlying event
- Provider receipt
- Feature calculation completed
- Display publication
- Archive commit completed
- Strategy eligibility
- Browser receipt, where measured

Research should use the timestamp appropriate to the proposed consumer. A strategy replay should respect the strategy's actual eligibility time. A discretionary-alert study should include the measured dashboard delivery and a declared reaction-delay assumption.

**Benefit.** Reduces subtle look-ahead and execution-timing optimism in historical studies.

**Trade-off.** Additional event metadata and potentially lower simulated returns.

**Verification.** Artificially delay archive writes and browser delivery. Confirm that the historical simulation cannot act before the corresponding feature became available.

### F33. Historical depth persistence receives unearned elapsed time

**Medium · P2 · Reproduced · Small**

**Implementation** — [`U/depth_features.py`](../../../backend/tools/depth_features.py#L71-L112) lines 71–112, `Features.sample()`

The archived depth feature implementation retains the timestamp of the last inactive observation.

When an imbalance or thin-depth condition first becomes active, the initial duration can include the interval preceding the first active sample.

My experiment produced the following results.

| Sample time | Bid quantity | Reported thin duration |
|---:|---:|---:|
| 30.00 s | 10 | 0 |
| 30.25 s | 3 | 0.25 s |
| 30.50 s | 3 | 0.50 s |

The first observed qualifying sample should ordinarily start with zero confirmed duration.

This affects the archived feature calculations inspected here. It is separate from the current live worker qualification experiment.

**Recommendation.** Clear the active-start timestamp when a condition is inactive. Initialize it on the first actual qualifying sample. Increment the feature version and preserve historical provenance.

**Benefit.** Accurate persistence thresholds in historical studies.

**Trade-off.** Backtests based on the old feature version may change slightly.

**Verification.** Test single-sample episodes, exact duration thresholds, missing intervals, state reversal and reset boundaries.

### F34. Scanner readiness and historical catalyst attribution need refinement

**Medium–High · P2 · Confirmed · Small–Medium**

**Implementation**

- [`A/scanner/config.py`](../../../backend/app/scanner/config.py#L23-L28) lines 23–28
- [`A/scanner/prices.py`](../../../backend/app/scanner/prices.py#L33-L78) lines 33–78
- [`A/scanner/worker.py`](../../../backend/app/scanner/worker.py#L224-L299) lines 224–299 and 317–354
- [`A/scanner/store.py`](../../../backend/app/scanner/store.py#L277-L283) lines 277–283, 318–319 and 363–382
- [`A/scanner/routes.py`](../../../backend/app/scanner/routes.py#L30-L106) lines 30–106
- [`frontend/src/pages/scanner/ScannerAlerts.tsx`](../../../frontend/src/pages/scanner/ScannerAlerts.tsx#L12-L32) lines 12–32
- [`frontend/src/pages/scanner/ScannerPage.tsx`](../../../frontend/src/pages/scanner/ScannerPage.tsx#L33-L80) lines 33–80

The scanner requires a completed move window and a 20-minute baseline using qualifying regular-session bars.

With a one-minute move window and no eligible regular-session history before the open, the earliest normal qualification is approximately 09:51 ET.

That is a significant limitation if the expected product behavior includes detecting unusual stock moves in the first few minutes after 09:30.

The default Alpaca IEX feed also represents a different market-data population from consolidated US trading. [Alpaca market-data FAQ](https://docs.alpaca.markets/us/docs/market-data-faq)

The historical catalyst association can use publication time when deciding whether a headline was known at the start of a move. A headline published earlier but received after the move started was unavailable to TopSignal at the decision time.

**Recommendation.** Show current price-feed source, source freshness, eligible and ineligible symbol counts, baseline readiness, explicit opening warm-up status and both published and first-observed times for news.

For historical attribution, use the later relevant availability timestamp.

If early-session detection is desired, build a separately validated opening model using prior-session same-minute baselines. Maintain the existing separation between raw alerts and optional AI summaries.

**Benefit.** Fewer misleading explanations and clear expectations about opening-session coverage.

**Trade-off.** An opening scanner is a separate statistical model and may generate more false alerts.

**Verification.** Replay delayed headlines, premarket publications, sparse IEX prints and the first 30 minutes after the open. Confirm that a later-received headline cannot be treated as prior knowledge.

### F35. Backup health does not fully establish recoverability of each important dataset

**High operationally · P2 · Confirmed limitation · Medium**

**Implementation**

- [`S/system_health.py`](../../../backend/app/services/system_health.py#L131-L181) lines 131–181
- [`S/market_archive.py`](../../../backend/app/services/market_archive.py#L596-L608) lines 596–608
- [`U/run_execution_backup.py`](../../../backend/tools/run_execution_backup.py#L46-L66) lines 46–66
- [`U/stream_market_backup.py`](../../../backend/tools/stream_market_backup.py#L806-L825) lines 806–825 and 1157–1163
- [`U/verify_execution_recovery.py`](../../../backend/tools/verify_execution_recovery.py#L75-L81) lines 75–81
- [November storage maintenance receipt](../2026-11-13/storage-maintenance.md)

The existing implementation distinguishes the local execution backup from the off-device archive. It also includes verification and recovery tooling, which is unusually good for a privately operated platform.

The remaining concern is whether a current status summary establishes that every required data class has actually been captured and restored successfully.

A fresh receipt for one backup operation cannot independently prove recoverability of every other store.

**Recommendation.** Maintain a recovery matrix.

| Data class | Evidence required |
|---|---|
| PostgreSQL execution authority | Verified database backup and isolated restoration |
| Raw depth recordings | Segment inventory, hashes and sampled reconstruction |
| Trade progress | SQLite integrity, event ranges and restored trade reconstruction |
| Databento archives | Original archives, manifests and cache recovery |
| Options observations | Coverage and integrity by collector |
| Worker research evidence | Versioned inventory and continuity |
| Authentication and protected configuration | Recoverability under the protected local procedure |
| Historical Journal archives | Existing verified encrypted recovery copies |

Each status should include backup generation, scope, verification time and most recent restoration evidence.

**Expected benefit.** You know what can actually be recovered following host loss.

**Trade-off.** Additional receipt metadata and periodic isolated restore exercises.

**Verification.** Recover a representative trading day and an execution database into an isolated recovery environment. Reconstruct the corresponding market activity, positions, fills and research inputs.

I have not verified the present backup state of peteamdpc.

### F36. Shared modules and duplicated calculations create maintenance risk

**Medium · P2 · Confirmed · Medium–Large, incremental**

**Implementation**

- [`S/bot_service.py`](../../../backend/app/services/bot_service.py) contains more than 15,000 lines.
- [`S/bot_service.py`](../../../backend/app/services/bot_service.py#L9280) lines 9280, 10499 and 10990 contain definitions of `_ema_series`.
- [`S/bot_service.py`](../../../backend/app/services/bot_service.py#L9394) lines 9394 and 10613 contain definitions of `_relative_volume_ratio`.
- [`B/BotSignalChart.tsx`](../../../frontend/src/pages/bot/BotSignalChart.tsx) combines generation handling, history fetching, cache management, polling, gap correction, chart rendering and interaction.
- Live and archived depth reconstruction exist in separate implementations.

Python resolves the last definition of a repeated module-level function. Earlier definitions can therefore create misleading maintenance assumptions.

**Recommendation.** Extract narrowly scoped calculation and state-management modules incrementally. I would start with the following.

1. Exact-delivery candle acquisition.
2. Candle and session coverage.
3. Market-by-price reconstruction.
4. Depth qualification.
5. Broker exposure reconciliation.
6. Technical-indicator implementations.

Before removing duplicate functions, establish characterization tests against the behavior actually invoked by the current revision.

**Benefit.** Reduced risk of fixing one version while another remains in use.

**Trade-off.** Large structural changes around execution logic can introduce regression risk. Keep each extraction isolated and behavior-preserving.

**Verification.** Require output parity over existing fixtures and recorded examples before replacing callers. Add static checks for duplicate module-level definitions.

## 12. Authentication, account isolation and monitoring

### 12.1 Authentication and account isolation

The current implementation has strong defensive foundations.

- Authentication defaults to required in [`A/auth.py`](../../../backend/app/auth.py#L28-L32) lines 28–32.
- Trusted-device enrollment uses explicit local-origin and request-header checks in [`A/local_auth.py`](../../../backend/app/local_auth.py#L221-L233) lines 221–233.
- Authentication verification is bounded and moved off the event loop in [`A/main.py`](../../../backend/app/main.py#L522-L545) lines 522–545.
- Long-lived market streams avoid retaining an unnecessary request database transaction in [`A/main.py`](../../../backend/app/main.py#L2905-L2907) lines 2905–2907.
- Market service credentials are scoped and protected.
- Trade-progress subscriptions share market observations within appropriate ownership boundaries while maintaining account-specific lifecycle state.

I would preserve these choices.

#### Defensive validation worth adding

**Priority P2 · Medium complexity**

The stream endpoints authenticate a request before beginning a potentially long-lived response. I would explicitly verify the intended behavior when local authorization expires or is revoked during that response.

Test the following within an isolated test environment.

- A stream established before session expiration.
- Authorization revocation while a browser stays open.
- User or account changes during subscription.
- Reuse of stale browser cache state after sign-out.
- Changes to market credential ownership.
- Background code accidentally obtaining a default owner context.

The benefit is clear authorization behavior for long-lived streams. Periodic revalidation introduces overhead, so use a bounded mechanism tied to actual revocation requirements.

I did not perform an offensive security assessment or attempt to bypass access controls.

### 12.2 Monitoring

The repository contains a considerable amount of diagnostic infrastructure.

- [`S/collection_diagnostics.py`](../../../backend/app/services/collection_diagnostics.py)
- [`S/collection_host.py`](../../../backend/app/services/collection_host.py)
- [`S/recording_health.py`](../../../backend/app/services/recording_health.py)
- [`S/system_health.py`](../../../backend/app/services/system_health.py)
- [`S/event_loop_monitor.py`](../../../backend/app/services/event_loop_monitor.py)
- [`A/evaluation_timing.py`](../../../backend/app/evaluation_timing.py)
- [`S/topbot_execution_trace.py`](../../../backend/app/services/topbot_execution_trace.py)
- [`A/production_logging.py`](../../../backend/app/production_logging.py)

The next step should be to connect those diagnostics into a small number of operational questions.

#### Recommended operator health panel

| Component | Primary measure |
|---|---|
| Independent recorder | Last actual event, backlog age and known gaps |
| Terminal price | Provider timestamp, host receipt and browser delay |
| Depth | BBO validity, level coverage, generation and reset status |
| Trade stream | Observed prints, duplicates, dropped intervals and backlog |
| Options | Oldest relevant input, calculation time, commit time and coverage |
| Cross-market | Valid constituents and maximum observation skew |
| Worker | Cycle latency, outstanding obligations and deadline drift |
| PostgreSQL | Lock waits, connection pressure and transaction duration |
| Disk | Available capacity, write latency and estimated retention |
| Backup | Verified scope and recovery age |

Add a small bounded incident recorder that preserves diagnostic events immediately before and after an anomaly. Avoid recording credentials, bearer tokens, raw authentication payloads or unnecessarily sensitive account data.

The system already has enough components that a single green connection indicator cannot establish trustworthy operation.

## 13. Historical and statistical research assessment

TopSignal has more useful research infrastructure than its current Terminal exposes.

### Existing capabilities worth developing

| Existing component | Underused potential |
|---|---|
| [`U/depth_features.py`](../../../backend/tools/depth_features.py) | Thin liquidity, refill, depletion, activity rates and volatility |
| [`S/depth_research.py`](../../../backend/app/services/depth_research.py) | Strict order-book research and validated reconstruction |
| [`S/imbalance_study.py`](../../../backend/app/services/imbalance_study.py) | Event-based imbalance experiments |
| [`S/session_order_flow.py`](../../../backend/app/services/session_order_flow.py) | Archive-backed signed flow and coverage |
| [`S/context_research.py`](../../../backend/app/services/context_research.py) | Point-in-time cross-market studies |
| [`S/qqq_history.py`](../../../backend/app/services/qqq_history.py) | Historical mapped options context |
| [`S/wall_reaction.py`](../../../backend/app/services/wall_reaction.py) | Level reaction research |
| [`S/probabilistic_validation.py`](../../../backend/app/services/probabilistic_validation.py) | Session-aware statistical validation |
| [`S/forward_evaluation.py`](../../../backend/app/services/forward_evaluation.py) | Forward evaluation and holdout safeguards |
| [`S/trade_progress.py`](../../../backend/app/services/trade_progress.py) | Actual position and fill lifecycle context |
| [`S/topbot_replay.py`](../../../backend/app/services/topbot_replay.py) | Strategy-specific historical reproduction |

In particular, [`S/depth_research.py`](../../../backend/app/services/depth_research.py#L178-L244) lines 178–244 distinguishes an explicitly verified complete snapshot from ordinary observed depth. That distinction should remain intact.

I would resist the temptation to make a strict order-flow research feature available by simply relaxing its reconstruction requirements. A separate observed-book approximation can be developed and evaluated honestly.

### 13.1 The most important research principle

Every proposed feature must be computable from the information that was actually available at the proposed trading decision time.

The following can introduce subtle look-ahead or selection bias.

- Using the completed candle when the decision happened before its close.
- Applying a revised historical option chain to an earlier timestamp.
- Using an option wall before its archive or strategy eligibility time.
- Using a later-received news headline based on its earlier publication timestamp.
- Reconstructing a complete historical book that was incomplete during live operation.
- Selecting a basket of stocks based on their later importance.
- Replaying an entry at a price observed before the signal reached the trader.
- Excluding losing periods because coverage happened to deteriorate.

TopSignal already contains several useful protections against these problems. They should be adopted consistently across every new research tool.

## 14. New trading tools I would build

The best new opportunities come from combining data you already collect.

The following rankings are based on expected discretionary usefulness, evidence availability and ability to validate the feature. Profitability remains unproven.

### Ranked opportunities

| Rank | Tool | Trading value | Existing data | Difficulty | Validation potential |
|---:|---|---|---|---|---|
| 1 | Liquidity shock and recovery | Very high | Strong | Medium | Excellent |
| 2 | Aggressive volume versus price response | Very high | Strong, subject to coverage | Medium | Excellent |
| 3 | Session-aware market regime | Very high | Strong | Medium | Excellent |
| 4 | Failed auction and level acceptance | High | Strong | Medium | Excellent |
| 5 | Multi-distance depth imbalance and flow | High | Strong observed depth | Medium | High |
| 6 | Liquidity persistence and replenishment | High | Strong observed depth | Medium | High |
| 7 | MNQ/MES and constituent divergence | High | Partial historical overlap | Medium | High where synchronized |
| 8 | Options wall stability and uncertainty | High | Strong feature foundation | Medium | High |
| 9 | Historical time-of-day comparisons | High | Strong | Small–Medium | Excellent |
| 10 | Event-anchored VWAP and profile | High | Strong | Medium | High |
| 11 | Execution-quality review | High | Strong | Medium | Excellent |
| 12 | Filtered large-trade and sweep analysis | Medium–high | Available with limitations | Medium | Moderate–high |
| 13 | Stacked footprint imbalances | Medium | Available after correction | Small–Medium | High |
| 14 | Iceberg-likelihood proxy | Uncertain | Incomplete | Large | Limited |
| 15 | Institutional participation estimator | Low confidence | Insufficient identity information | Large | Limited |

### 14.1 Liquidity shock and recovery

**My first new trading feature.**

At present, a large displayed quantity or extreme imbalance gives little information about whether current liquidity is unusually good or unusually poor.

What matters to a discretionary trader is often the stability of available liquidity around current price.

#### Calculation

Track the following independently.

- Spread.
- Total displayed quantity within one, two, five and ten ticks of the best price.
- Relative depth against recent valid observations.
- Relative depth against the same historical time of day.
- Rate at which visible depth decreases.
- Time required for depth and spread to recover.

One simple quantity is the ratio of present depth to its time-of-day baseline.

$$
R_t =
\frac{\text{current near-touch depth}}
{\text{historical median near-touch depth at this time}}
$$

A result of 0.35 means the observed depth is 35% of its chosen baseline. This should be accompanied by explicit coverage and spread information.

#### Why it could help

The tool could identify when ordinary chart patterns are occurring in unusually fragile market conditions. It may also reveal when an initial volatility shock is subsiding and ordinary market behavior is returning.

**Observable evidence** includes displayed quantities, spread, price movement and elapsed recovery time.

**Inferences** include the degree of fragility and the probability of continued instability.

#### Verification

Measure subsequent spread expansion, five- and fifteen-second realized range, adverse movement, depth restoration time and slippage proxies.

Use matched controls for time of day, preceding price movement and volatility. I would initially present this as a market-condition indicator, without a buy or sell recommendation.

### 14.2 Aggressive execution versus price response

**This is the most interesting potential directional research tool.**

A large positive delta does not necessarily imply that price should rise. A more informative question is whether aggressive buying is accomplishing anything.

For a short window, measure both signed volume and midpoint movement.

$$
D_t = V_{\text{buy}} - V_{\text{sell}}
$$

$$
M_t = \text{midprice}_{t} - \text{midprice}_{t-w}
$$

Then evaluate the observed price response conditional on signed volume, total executed volume, spread, current volatility, available depth and distance from a known level.

| Observation | Possible interpretation |
|---|---|
| Strong positive delta, substantial price advance | Effective buying pressure |
| Strong positive delta, little price advance | Possible opposing liquidity or absorption |
| Negative delta, price holding above a level | Possible support or absorption |
| Strong price movement on little volume | Thin liquidity or rapid withdrawal |
| Repeated aggressive execution with declining response | Possible exhaustion |

The words “possible” and “inferred” matter here. The practical tool should show the actual execution and response measurements before presenting an interpretation.

The academic basis is reasonable. Cont, Kukanov and Stoikov found a strong short-horizon relationship between price change and order-flow imbalance, with the relationship depending on depth. Their study concerns equities and does not establish a profitable MNQ strategy. [The Price Impact of Order Book Events](https://arxiv.org/abs/1011.6402)

**Validation.** Build a historical distribution of price response conditional on signed volume and market conditions. An absorption candidate should be a statistically unusual low-response event, followed by a separately evaluated future outcome. Avoid defining absorption using the later reversal that the feature is intended to predict.

### 14.3 Market-regime and historical context indicator

A 12-point MNQ movement can be relatively small at one time of day and extreme at another. TopSignal has enough historical data to give these observations context, subject to coverage.

#### Suggested measures

- One-minute realized range percentile.
- Recent spread percentile.
- Trade-rate percentile.
- Executed-volume percentile.
- Near-touch depth percentile.
- Directional efficiency.
- Current distance from session VWAP normalized by volatility.
- Opening-range expansion relative to comparable sessions.

Directional efficiency can be measured using appropriately sampled and validated prices.

$$
E = \frac{|P_t-P_{t-w}|}{\sum_{i=t-w+1}^{t}|P_i-P_{i-1}|}
$$

Higher efficiency indicates relatively persistent directional movement. Lower efficiency indicates more movement back and forth relative to net progress.

#### Suggested display

```text
MARKET CONDITIONS

Volatility        91st percentile
Trade activity    87th percentile
Near depth        23rd percentile
Spread            Elevated
Directionality    High
Coverage          Complete
```

These are illustrative display values. The trader could quickly see whether the current environment is historically unusual.

**Validation.** Evaluate actual future volatility and directional persistence conditional on each measure. Test the measures individually before attempting to combine them into a regime classifier.

### 14.4 Failed auctions, liquidity sweeps and level acceptance

TopSignal already has several ingredients in [`S/context_participation.py`](../../../backend/app/services/context_participation.py), [`S/wall_reaction.py`](../../../backend/app/services/wall_reaction.py), recorded candles and trade data.

I would extend them into a consistent event framework.

#### Candidate reference levels

- Previous session high and low
- Overnight high and low
- Opening-range high and low
- Session VWAP
- Recorded POC and value-area edges
- Stable options wall bands
- Previously observed high-volume liquidity locations

For each reference, record the following events and measurements.

1. First approach.
2. First touch.
3. First trade through.
4. Maximum excursion beyond the level.
5. Executed volume beyond the level.
6. Time spent beyond the level.
7. Return through the level.
8. Subsequent retest.

The user-facing distinction should be between **acceptance** and **rejection of a known location**.

A move beyond a previous high followed by a return provides observable evidence of a failed break. It does not prove how many traders became trapped or why they entered.

**Validation.** Define the level before the approach. Take the feature values only when the selected confirmation event occurs. Measure subsequent movement at fixed horizons, targeting the incremental value of volume, depth and time spent beyond the level.

### 14.5 Multi-distance order-book imbalance

The existing raw imbalance measure is useful.

$$
I_N = \frac{B_N-A_N}{B_N+A_N}
$$

Its interpretation changes substantially with $N$. I would show a compact comparison.

```text
DEPTH IMBALANCE

Best level         +38%
Nearest 5 ticks    +22%
Nearest 10 ticks    +6%
Nearest 20 ticks   −14%
```

These are illustrative values.

The shape is more informative than a single aggregate. Strong buying interest near the best bid can coexist with heavier liquidity further above price.

Add a second measurement for changes at the best prices, with explicit handling of price-level transitions.

Research on queue imbalance supports investigating short-horizon predictive relationships, but the market structure and instrument need separate validation. [Gould and Bonart, Queue Imbalance as a One-Tick-Ahead Price Predictor](https://arxiv.org/abs/1512.03492)

#### Avoid redundant indicators

A common weighted midpoint uses the bid $B$, ask $A$ and the corresponding quantities $Q_b$ and $Q_a$.

$$
P_{\text{weighted}} = \frac{A Q_b+B Q_a}{Q_b+Q_a}
$$

Its difference from the ordinary midpoint equals the following.

$$
P_{\text{weighted}}-P_{\text{mid}} =
\frac{A-B}{2}\frac{Q_b-Q_a}{Q_b+Q_a}
$$

This means a simple weighted midpoint contains the same basic information as spread and top-level imbalance. I would not treat those as three independent confirming signals.

**Validation.** Compare top-level, fixed-tick, fixed-level and weighted-distance imbalance against subsequent midpoint moves. Evaluate whether additional levels contribute meaningful incremental information over spread, volatility and top-level imbalance.

### 14.6 Liquidity persistence and replenishment

The current heatmap can show where liquidity appeared. The more useful next question is whether it remained present and how it responded to trading.

Track the following for each relevant price.

- First observation.
- Total observed duration.
- Maximum and average quantity.
- Changes in quantity.
- Executed volume at or through the price.
- Apparent replenishment after execution.
- Distance from the current market.
- Whether the level is currently observable.

An apparent refill following aggressive execution is potentially informative. With market-by-price data, however, an increase can be caused by unrelated new participants. It cannot be uniquely attributed to the order previously displayed.

**Validation.** Identify price interactions containing similar executed volume and initial depth. Compare subsequent price response between those with observed replenishment and those without. Exclude uncertain reconstruction periods.

### 14.7 Cross-market divergence that accounts for timing

The current MNQ/MES pair and equity context are good foundations.

I would calculate a short-horizon relative return residual.

$$
\epsilon_t = r_{\text{MNQ},t} - \hat{\beta}_{t-1} r_{\text{MES},t}
$$

The beta must be estimated from prior observations only, and the horizons must be synchronized. Add a separate model for the fixed equity basket and QQQ.

Potential observations include the following.

- MNQ makes a new local high while MES does not.
- MNQ continues higher with falling constituent participation.
- The largest constituents advance while broader participation declines.
- MNQ recovers a previous level before QQQ or MES confirms.

The first requirement is proving continuous overlapping historical coverage. I would not assume the current independent MNQ recorder establishes a comparable independent MES archive.

**Validation.** Compare time-aligned divergence against a simple momentum and volatility baseline. Test individual market sessions separately because cash-equity availability and futures trading hours differ.

### 14.8 Options wall stability

A number of existing features would improve substantially if the platform measured how much trust an individual wall deserves.

For every wall, track the following.

- Current exposure rank.
- Exposure share of that side.
- Age.
- Consecutive publications at the same rank.
- Distance to the next candidate.
- Rank sensitivity to missing strikes.
- Mapping residual.
- Confirmation or disagreement from other positioning sources.

An illustrative display might look like this.

```text
QQQ CALL WALL

Mapped level       21,450.25
Previous rank      1
Stable for         18 minutes
Near-strike data   98% covered
Mapping residual   1.25 points
Model agreement    Partial
```

**Validation.** Compare price behavior around four groups.

1. Stable walls.
2. Recently created walls.
3. Low-confidence walls.
4. Price levels matched for distance, round-number proximity and volatility.

The final control group is particularly important. A wall at an obvious round number may seem useful simply because the market already responds to round levels.

### 14.9 Execution-quality review

This is an opportunity I would prioritize more highly than several additional market indicators.

Your trade-progress recorder and broker histories provide the basis for analyzing what happened between your intended action and the actual execution.

Suggested measurements include the following.

- Decision-to-order delay where available.
- Submission-to-acknowledgement time.
- Acknowledgement-to-fill time.
- Fill relative to the last valid bid/ask.
- Spread cost.
- Adverse movement immediately after entry.
- Maximum favorable excursion before exit.
- Exit efficiency relative to observable movement.
- Stop adjustments and protection continuity.

For a personal trader, improving execution and avoiding recurring operational mistakes may have greater practical value than discovering a marginally predictive indicator.

The system must clearly distinguish actual broker fills from estimates, quote-based comparisons and hypothetical alternative outcomes.

**Validation.** Reconcile every calculation against broker lifecycle events, account ownership, delivery identity, fees and commissions. Treat hypothetical execution prices conservatively. A touched limit price does not establish that the order would have filled.

### 14.10 Icebergs, hidden liquidity and institutional identification

This is an area where I would deliberately limit the product's claims.

CME Market by Order provides individual order information that enables more sophisticated order-level analysis. [CME Market by Order FAQ](https://www.cmegroup.com/articles/faqs/market-by-order-mbo.html)

Research on CME iceberg detection uses information about individual order modifications and trade-summary behavior. [CME Iceberg Order Detection and Prediction](https://arxiv.org/abs/1909.09495)

The reviewed ProjectX market-depth path reconstructs observed aggregate quantities by price.

You can reasonably build measures of the following behavior.

- Repeated execution at a price.
- Continued displayed liquidity despite heavy execution.
- Apparent replenishment.
- Unusually high executed-to-displayed quantity.
- Limited price response.

The following details cannot be established reliably from this evidence.

- Remaining hidden quantity.
- Individual order identity.
- True queue position.
- Institutional identity.
- Whether the same participant replenished the level.
- Whether a participant intended to deceive.
- Whether a trade opened or closed a particular participant's position.

I would call this feature **replenishment** or **possible absorption**.

I would not pay for additional data solely to add an iceberg icon until the available observed-data implementation has demonstrated independent practical value.

## 15. Lessons from professional trading platforms

I reviewed these platforms for the engineering and analytical distinctions they expose.

| Platform | Capability worth studying | Application to TopSignal |
|---|---|---|
| Sierra Chart | Explicit depth aggregation choices and detailed footprint calculations | Distinguish maximum, last and persistent liquidity |
| Bookmap | Execution and depth relationship, sensitivity of iceberg analytics to data quality | Combine execution response with liquidity history |
| ATAS | Adjacent-level footprint imbalances with volume and ratio filters | Add carefully filtered diagonal imbalance |
| Quantower | DOM volume-change columns and cumulative changes | Show event-aware additions and reductions |
| Jigsaw | Alignment of depth, executed volume and profile | Integrate information around the price ladder |

### Sierra Chart

Sierra Chart's historical depth graph makes a meaningful distinction between maximum quantity and last quantity. Its Numbers Bars documentation also emphasizes the importance of suitable underlying tick data.

I would adopt explicit aggregation semantics and allow the trader to understand exactly which metric a color represents. [Market Depth Historical Graph](https://www.sierrachart.com/index.php?ID=375&Name=Market_Depth_Historical_Graph&page=doc%2FStudiesReference.php) · [Numbers Bars](https://www.sierrachart.com/index.php?page=doc%2FNumbersBars.php)

### Bookmap

Bookmap's documentation acknowledges sensitivity of more advanced order-level features to the available feed and processing characteristics.

The most valuable lesson for TopSignal is to make executed volume and displayed liquidity visible on the same time and price coordinates while preserving evidence limitations. [Bookmap Stops and Icebergs](https://bookmap.com/knowledgebase/docs/Addons-Stops-And-Icebergs-On-Chart-Indicator)

### ATAS

ATAS uses minimum-volume, ratio and adjacent-level conditions for stacked imbalances. [ATAS Stacked Imbalance](https://help.atas.net/en/articles/17219407-stacked-imbalance)

A TopSignal implementation should include the following controls.

- Configurable diagonal comparison.
- Minimum executed volume.
- Minimum absolute difference.
- Consecutive price levels.
- Explicit zero-denominator behavior.
- Unknown-side and partial-candle exclusions.

I would investigate the incremental value over total candle delta before making this a default layer.

### Quantower and Jigsaw

Their DOM presentations bring executed quantities and changing depth into the same spatial frame. [Quantower DOM columns](https://help.quantower.com/quantower/trading-panels/dom-trader/dom-trader-columns) · [Jigsaw Depth & Sales](https://daytradr.jigsawtrading.com/dands.html)

This is a more useful direction for TopSignal than adding another detached panel. A compact executed-at-price column alongside the existing DOM would make it easier to see whether a large resting level is actually interacting with market orders.

## 16. How to validate new trading signals objectively

This is the research framework I would use before promoting any new tool from an experiment to a primary trading feature.

### Step 1. Define the hypothesis in advance

One testable hypothesis follows.

> Following an approach to a previously known session high, unusually strong aggressive buying with unusually little upward movement increases the probability of a short-horizon return below the level.

Define the exact inputs, thresholds, decision timestamp, evaluation horizon and invalidation criteria before evaluating the final holdout.

### Step 2. Establish data eligibility

Every candidate observation should contain the following evidence.

- Exact delivery.
- Session identifier.
- Feed generation.
- Source and feature timestamps.
- Known coverage.
- Bid/ask validity.
- Trade classification coverage.
- Feature calculation version.
- Earliest decision availability.

A missing feature must remain missing.

### Step 3. Select appropriate comparison groups

Compare candidate events against similar periods matched where practical for time of day, volatility, spread, trade activity, prior movement, distance to a known level and economic-event environment.

A purported order-flow signal can otherwise appear useful simply because it identifies volatility.

### Step 4. Use chronological validation

A reasonable starting design would use the following split.

| Partition | Purpose |
|---|---|
| Earliest 60% of eligible sessions | Development |
| Next 20% | Model selection and threshold calibration |
| Latest 20% | Locked final evaluation |

These percentages are a proposed starting point.

Use session-level walk-forward analysis within the development and validation periods. Remove overlapping outcome windows at boundaries and prevent repeated observations from a single market event dominating the sample.

The existing [`S/probabilistic_validation.py`](../../../backend/app/services/probabilistic_validation.py#L46-L77) lines 46–77 and [`S/forward_evaluation.py`](../../../backend/app/services/forward_evaluation.py#L292-L309) lines 292–309 provide relevant foundations.

### Step 5. Model realistic execution

For a hypothetical market entry, use the first eligible executable quote after the feature becomes available, including an explicitly declared reaction delay.

- Ask-side entry and bid-side exit for a simulated long.
- Bid-side entry and ask-side exit for a simulated short.
- Applicable commissions and fees.
- Multiple slippage assumptions.
- Explicit handling of unavailable prices.

The existing context research implementation already uses a future observation, transaction-cost assumptions and non-overlapping event handling in [`S/context_research.py`](../../../backend/app/services/context_research.py#L116-L141) lines 116–141 and 186–225.

Extend these safeguards to the other signal studies.

### Step 6. Measure more than win rate

| Metric | Purpose |
|---|---|
| Subsequent return distribution | Directional effect |
| Maximum adverse excursion | Risk |
| Maximum favorable excursion | Opportunity |
| Probability of continuation | Breakout usefulness |
| Probability of recovery | Reversal usefulness |
| Net result after costs | Economic significance |
| Calibration | Whether confidence corresponds to outcomes |
| Coverage | Frequency of usable evidence |
| Independent session count | Effective evidence |
| Performance by market regime | Robustness |
| Worst session contribution | Concentration risk |
| Confidence intervals | Statistical uncertainty |
| Incremental value over baseline | Whether the feature adds information |

Use session-based uncertainty estimates or block resampling. Individual market updates are heavily dependent and should not be treated as independent observations.

### Step 7. Control overfitting

- Record every substantial variant tested.
- Prevent the final evaluation period from becoming another development set.
- Limit arbitrary threshold searches.
- Apply multiple-comparison controls.
- Compare against simple alternatives.
- Require useful behavior across several nearby parameter values.
- Measure performance on sessions where the feature fails or is unavailable.
- Retain prospective shadow results before considering automated use.

Most importantly, a useful discretionary indicator does not need to be a standalone profitable trading system. It may be valuable because it identifies conditions in which an existing trade setup is especially risky. That hypothesis should be evaluated directly.

## 17. What I would redesign, simplify and leave alone

### 17.1 What I would redesign

#### Establish a common market observation contract

If I were designing the platform today, I would give every significant market observation a common envelope.

```text
Instrument and exact delivery
Source provider
Source generation
Provider event time
Host receipt time
Monotonic receipt sequence
Processing time
Publication time
Coverage state
Quality flags
Calculation version
```

This would provide a common vocabulary across charting, recording, research and trading without merging their responsibilities.

#### Separate market truth from presentation

The backend should own trustworthy aggregation, coverage and market state.

The frontend should own display cadence, interaction, layout, visual compression and user-selected filtering.

Browser sampling should not determine which executions existed in a candle.

#### Make every analytical feature explainable

I would want to click a market observation and see answers to six questions.

- What happened?
- Which data was used?
- When did it become available?
- How complete was it?
- How unusual is it historically?
- What part of the conclusion is inferred?

That would make TopSignal more useful than another screen full of unexplained green and red signals.

### 17.2 What appears overengineered

#### Multiple overlapping historical and live state implementations

There are numerous specialized caches, collectors, snapshot calculations and overlapping market representations. Some are justified by the separation of execution, research and display. The duplicated semantics for freshness, session coverage and book reconstruction are harder to justify.

#### Technical complexity inside large shared modules

The size and duplicated helpers inside [`S/bot_service.py`](../../../backend/app/services/bot_service.py) make changes unnecessarily difficult to reason about.

#### Multiple detailed options views before complete input-quality validation

The platform has rich positioning analytics. The marginal value of another wall variation is currently lower than the value of establishing that the existing wall is trustworthy.

#### Background calculations for hidden panels

The current design can continue detailed analytical reads and dependent calculations when the relevant information is not visible.

### 17.3 What appears underengineered

- Deterministic book-state parity.
- Delivery-specific data isolation.
- Account-level emergency recovery under partial failure.
- Separation of exposure management from trade accounting.
- Timestamp and coverage consistency across panels.
- End-to-end latency measurement.
- Full-session trade-derived reference levels.
- Evidence of independent predictive value for composite indicators.
- Recovery evidence by dataset.
- Automated replay-based performance regression testing.

### 17.4 What I would deliberately leave alone

| Existing decision | Why I would preserve it |
|---|---|
| Local PostgreSQL execution authority | Clear authoritative boundary |
| Retired cloud mirror and existing authority fences | Avoids conflicting execution state |
| Independent recording | Essential for complete market research |
| Filesystem historical archives | Appropriate for large, immutable datasets |
| SQLite research and observation stores | Practical for this single-host workload |
| Existing execution lease protections | Important against concurrent broker actions |
| No uncertain broker mutation retries | Fundamental safety behavior |
| Protected credentials | Appropriate separation from the browser |
| Release lane selection and safety gates | Useful operational discipline |
| Lower priority for optional derivation and backup jobs | Appropriate workload prioritization |
| Lightweight Charts and canvas-based specialized rendering | Sufficient until profiling demonstrates otherwise |
| Separate research and execution eligibility | Essential for responsible experimentation |

I would also preserve the current prohibition on using retired cloud data as an execution fallback and the existing recovery restrictions around historical environments.

## 18. Prioritized roadmap

### Phase 1 — Critical correctness and reliability fixes

**Indicative effort 2–4 weeks of focused engineering, plus safety validation**

| Work | Priority | Complexity |
|---|---|---|
| Redesign emergency flatten failure handling | P0 | Large |
| Separate verified-flat accounting from broker management | P0 | Medium–Large |
| Strengthen execution deadline timing | P1 | Medium |
| Fix footprint replay duplication | P1 | Small–Medium |
| Enforce exact-delivery isolation | P1 | Medium |
| Fix silent book mutation and replay parity | P1 | Medium–Large |
| Establish explicit depth entry-quality requirements in shadow mode | P1 | Medium |
| Protect raw capture from optional processing failures | P1 | Medium–Large |
| Strengthen QQQ rank eligibility | P1 | Medium |

**Exit criteria**

- All confirmed synthetic defects have deterministic regression tests.
- No exposure-management authority remains after verified flatness.
- No known silent cross-delivery acceptance.
- Canonical book and subscriber states agree.
- Synthetic replay demonstrates exact footprint accounting.
- Existing trading protections and authority boundaries remain intact.

### Phase 2 — High-impact quick wins

**Indicative effort 1–2 weeks**

| Work | Benefit |
|---|---|
| Explicit cache fallback and freshness status | Trustworthy price indicators |
| Protect candle cache from incomplete pruning | Reliable history |
| Consistent book-quality badges | Less misleading liquidity interpretation |
| Fix selected stale option lines | Correct mapped levels |
| Lower cached depth prominence | Better separation of historical and current liquidity |
| Propagate profile and delta coverage | More dependable order-flow interpretation |
| Fix archived persistence timing | Correct research statistics |
| Separate viewer gaps from research gaps | Independent research continuity |
| Scanner warm-up and source indicators | Clear opening-session readiness |
| Unified clock and calendar parity tests | Consistent gap and session handling |

**Exit criteria.** Every main Terminal panel can explain its current data source, delivery, age and relevant coverage limitations.

### Phase 3 — Performance and infrastructure improvements

**Indicative effort 3–5 weeks**

| Work | Benefit |
|---|---|
| Deterministic replay benchmark harness | Repeatable performance validation |
| Event-to-screen latency telemetry | Actual bottleneck identification |
| Trade aggregation before display sampling | Accurate intrabar candles |
| Ordered recorder writer separation | Better burst resilience |
| Protected trade lifecycle queues | Reliable fill and position histories |
| Provider request-budget coordination | Reduced resource contention |
| Revision-based DOM and level updates | Lower frontend CPU |
| Incremental heatmap and tape processing | Lower allocation pressure |
| Options summary/detail separation | Lower serialization and network costs |
| Execution-first shutdown coordination | Improved recovery behavior |
| Dataset-specific backup receipts | Stronger operational assurance |

**Exit criteria.** Demonstrated performance under ordinary, opening and stressed replay without silent data loss or material degradation of safety operations.

### Phase 4 — Terminal and discretionary trading enhancements

**Indicative effort 4–8 weeks, incremental**

Recommended order of implementation follows.

1. Canonical session statistics and anchored profiles.
2. Liquidity shock and recovery.
3. Aggressive trade volume versus price response.
4. Historical time-of-day percentiles.
5. Integrated DOM executions and replenishment.
6. Synchronized MNQ/MES workspace.
7. Failed-auction and level-acceptance studies.
8. Options wall uncertainty and stability.
9. Execution-quality review.
10. Filtered stacked footprint imbalances.

Each new indicator should begin with an observation-only mode and an independent historical evaluation.

### Phase 5 — Longer-term architectural opportunities

**Ongoing, driven by evidence**

- Consolidate calculation kernels and duplicated indicators.
- Extract market-state and broker-reconciliation responsibilities from the largest modules.
- Develop a shared event and feature availability model.
- Improve historical live-versus-replay parity.
- Introduce an interactive session replay using the existing Terminal components.
- Evaluate additional licensed datasets only where existing evidence identifies a genuine limitation.
- Consider further process isolation only where profiling demonstrates contention or a meaningful common failure risk.

I would implement these incrementally. The machine and current technology stack are capable of supporting the proposed direction.

## 19. Final engineering judgment

If I depended on TopSignal every trading day, I would be comfortable with the fundamental architecture and cautious about trusting every live analytical value equally.

The existing platform already collects enough information to support an excellent personal futures terminal.

Its competitive advantage is the combination of independent MNQ recording, broker lifecycle information, options observations, historical futures data and custom research infrastructure. Commercial platforms generally present their own interpretation of market activity. TopSignal gives you the opportunity to test interpretations against your own recorded market conditions and actual execution history.

That opportunity is valuable only if the evidence remains consistent.

A footprint displaying double volume, a missed wick, an incomplete options ranking, or an old best quote can invalidate a sophisticated analysis before the model itself even begins.

My first objective would be to make the existing information dependable enough that a trader can act on it without mentally compensating for the software.

My second objective would be to quantify the market conditions under which your trading works well or poorly.

My third objective would be to add analytical tools that explain the interaction between liquidity, executed volume and price movement.

That is where I believe TopSignal has the greatest opportunity to become exceptionally useful.

## 20. My top 10 recommendations

| Rank | Recommendation | Priority | Primary benefit |
|---:|---|---|---|
| **1** | Redesign emergency flatten so partial broker failures cannot silently remove protection and strand exposure. | P0 | Trading safety |
| **2** | Permanently separate verified-flat broker management from incomplete fill accounting. | P0 | Prevent unintended future broker actions |
| **3** | Fix book reconstruction, best-quote freshness and shared market-quality requirements. | P1 | Trustworthy depth and strategy inputs |
| **4** | Enforce exact-delivery identity across candles, streams, caches, overlays and historical studies. | P1 | Correct futures prices and rollover behavior |
| **5** | Fix footprint resubscription duplication and make trade-volume coverage consistent throughout the Terminal. | P1 | Accurate order flow |
| **6** | Aggregate trades into truthful OHLCV candles before display throttling, and distinguish cached from newly verified market data. | P1 | Reliable real-time charts |
| **7** | Protect independent raw recording and trade lifecycle persistence from optional workloads, queue overflow and shutdown failures. | P1 | Dependable historical evidence |
| **8** | Require defensible options wall coverage, mapping uncertainty and point-in-time availability before interpreting or using positioning signals. | P1 | More trustworthy options intelligence |
| **9** | Build a deterministic market replay benchmark with end-to-end latency, queue, database, disk and rendering measurements. | P2 | Evidence-based performance improvements |
| **10** | Build liquidity recovery, aggressive-volume response and historical regime tools using the data already being recorded. | P2 | The largest potential improvement in discretionary trading information |
