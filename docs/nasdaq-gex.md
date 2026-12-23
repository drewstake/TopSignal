# Nasdaq options levels on MNQ

For the separate live ETF overlay, see [QQQ Options Levels](qqq-options-levels.md).

Open **Bot → Signal Chart → NQ gamma levels** on a dated MNQ contract. **Automatic** uses the newest eligible options revision and a fresh price from the independent MNQ recorder when available. **Expiring this session** follows the New York futures trade date, which advances at 6 p.m. ET. Open **Inspect strikes, inputs and coverage** for ranked concentrations, a specific mapped strike, the contributing expirations and the age of the inputs.

In **Trades → Review path**, the cutoff is the first identified broker entry leg for the reviewed fill. The chart places fills and observed marks on an MNQ price axis. The table also gives distances from the fill for levels outside the path’s viewport. The separate 30-second market context uses the last completed half-second before entry, retained book levels and reported buy/sell trade volume from the independent recorder. Delta is provider-classified buy volume less sell volume. Unknown volume and gaps have separate fields.

## Automatic daily update on peteamdpc

The native NQ chain uses daily settlements. The separate MNQ mark can move during the session while the options trade date stays fixed. A fresh mark never resets the age of the options inputs.

The production Windows backend checks the [Trading-Commodity Guide catalog](https://trading-commodity.com/download/nq/) hourly for a newer session. The first check runs two minutes after startup to leave time for recorder verification. The updater only runs for the independent recorder's existing owner store when its most recent daily revision is from that provider. A different daily source leaves updates manual. Keep Chrome installed on the host. The viewing PC, dashboard and bot arm state are independent of this process.

The low-priority worker uses a temporary sandboxed Chrome profile on the service desktop and the normal single-session download button. It receives no application credentials. It checks recorder health and delivery before and after the export, the catalog date, byte count, row count, contract and expiry counts, usable calls and puts on the recorded delivery, and the exact preview ID. Existing exclusions and storage limits still apply. The import appends one strictly newer daily session at the actual host receipt time. Same-day corrections require manual review.

Unhealthy recorder checks defer work for five minutes. A failed download or validation leaves the previous revision and its original clocks intact. The next hourly check retries. A single row in the owner's SQLite `daily_refresh` table records the last attempted check and outcome across restarts. Inspect `SELECT datetime(attempt,'unixepoch'),state FROM daily_refresh` in read-only mode. An interrupted `checking` attempt becomes eligible for recovery after five minutes. The vendor's date-only export cannot resolve special settlement times, including December 24. Those sessions require an authorized timestamped file.

## Manual daily file import

1. Open the NQ download page and choose **Download option chain CSV** for one session. The vendor’s terms permit private trading research and internal analysis. The export is free and requires no account. Keep the source file private. [NQ download](https://trading-commodity.com/download/nq/) · [Data terms](https://trading-commodity.com/terms/)
2. On the chart, open **Import daily options**, choose the original CSV and select **Preview file**. Check the source, date, distinct rows, exclusions, sample, duplicates and earlier revisions. The vendor CSV supplies a delivery-specific futures price, decimal IV, settlement and OI. Its trade date supplies date-level precision. It does not identify the exact OI observation time, publication time or clearing stage. TopSignal displays these as unreported or unclassified. [Vendor field guide](https://trading-commodity.com/learn/how-to-read-an-options-chain/)
3. Choose **Import this revision**. Confirmation binds the bytes and import metadata to the preview ID. Identical rows collapse, conflicting duplicates reject the complete file, and re-importing the same revision preserves its original receipt. The viewing PC can be closed after import.

Topstep’s supported market universe is futures. The installed Databento source archives contain MNQ definitions and historical futures bars. An options API entitlement was not identified on the release host. CME QuikStrike can help check available series and settlement fields. CME publishes bulletin schedules and limits automated use of website market data. Use explicitly permitted exports or separately licensed feeds. No GEX service or data purchase is part of this workflow. [Topstep products](https://help.topstep.com/en/articles/8284206-when-and-what-products-can-i-trade) · [QuikStrike settlement guide](https://www.cmegroup.com/tools-information/quikstrike/quikstrike-user-guide-option-settlements.html) · [CME Daily Bulletin](https://www.cmegroup.com/market-data/daily-bulletin.html) · [CME market-data notice](https://www.cmegroup.com/content/dam/cmegroup/notices/clearing/2023/12/Chadv23-364.pdf)

### Other permitted exports

Use UTF-8 CSV with this header. Each file represents one complete revision of the included universe. Join instrument definitions, OI and settlements by exact series, expiry, delivery, strike and side before importing. Supply the source name and trade date in the preview form. Select the clearing stage from the source. Enter a publication timestamp only if the source supplies it.

```csv
series,underlying,expiry_at,exercise,strike,right,multiplier,open_interest,oi_as_of,iv,option_price,vol_as_of,future_price,future_as_of
```

| Field | Expected value |
| --- | --- |
| series, underlying | Exact series identifier and CME NQ quarterly delivery, such as NQZ26 |
| expiry_at, exercise | Exact timestamp with UTC offset and American or European exercise |
| strike, right, multiplier | Index points, C or P, and 20 USD per NQ point |
| open_interest, oi_as_of | Nonnegative contracts and original observation time, blank if unknown |
| iv, option_price, vol_as_of | Annualized decimal IV or option premium in index points and its observation time |
| future_price, future_as_of | Price of this option’s actual futures delivery and its observation time |
| optional mnq_contract, mnq_price, mnq_as_of | Dated MNQ quote to measure micro/mini basis directly |

Use ISO 8601 timestamps with offsets. Blank numeric observations stay missing. A zero premium or an intrinsic-only premium cannot yield a positive implied volatility. For a licensed live quote source, a host adapter can submit normalized, timestamped files with `--kind quotes` to the same preview/import CLI. Quote and underlying age must each be within 90 seconds for live coverage. The installed daily source requires a browser export.

## Pricing and ranking

Model version `nq-black76-r0-sticky-strike-v1` uses Black's lognormal futures model with a zero discount rate, exact time to expiry and ACT/365F. Under this rate assumption a martingale futures price and convex payoff give no early-exercise premium for the American quarterly. A positive-rate American model can give different results, especially for long-dated or deep-in-the-money options. Supplied IV is held fixed by strike. For the native export a missing IV can use the matching opposite side’s supplied IV under model parity. Otherwise a valid premium is inverted against its own delivery mark within 60 seconds of the volatility observation.

For futures price F, strike K, volatility σ and remaining years T, d₁ = [ln(F/K) + σ²T/2] / (σ√T). Unit gamma is φ(d₁)/(Fσ√T), in futures delta per index point. Exposure per series is gamma × open interest × $20 × F² × 0.01, in USD of delta-notional change for a 1% underlying move. Gross concentration adds calls and puts. **Estimated signed dealer GEX assumes dealers are long calls and short puts.** Open interest gives no dealer inventory.

The native import uses the file's actual quarterly delivery to distinguish quarterly AM expiries at 9:30 a.m. ET from ordinary weekly and month-end PM fixings at 4 p.m. ET, including the two deliveries that can expire on one date. The daily valuation clock for a regular date-only export is 4 p.m. ET. Flagged holiday fixings require explicit timestamps. Expired rows drop out at the exact instant of expiry. [CME Chapter 359A](https://www.cmegroup.com/content/dam/cmegroup/rulebook/CME/IV/350/359A/359A.pdf) · [CME weekly specifications](https://www.cmegroup.com/trading/equity-index/e-mini-nasdaq-100-weekly-options.html)

Each strike maps to MNQ as K + (target delivery mark − option delivery mark). A synchronized MNQ mark measures the micro/mini spread when supplied. Otherwise the matching NQ and MNQ delivery use point parity. Cross-delivery curves require synchronized marks from the same revision (maximum skew 60 seconds). Intraday repricing holds the measured calendar spread constant. A missing chart-delivery anchor excludes the affected rows. Inputs and basis older than five calendar days are excluded. Unknown OI vintage is counted separately for otherwise usable rows. Coverage counts describe the imported universe.

The model aggregates each mapped strike and exact expiration, ranks gross dollars, then shows the nearest of the top three on each side plus any at-the-money concentration. Rank ties resolve by distance and price. For the modeled flip under the long-call/short-put assumption, all included series reprice across ±5% of the reference with fixed IV and calendar spreads. A 321-point grid adds up to 1,200 probes near narrow strike kernels. Brent refinement locates sign changes. The panel lists all resolved crossings and puts the nearest on the chart. Very closely spaced crossings between probes can be missed. A balanced or one-sided book can have no sign crossing.

## Point-in-time inputs and operations

The owner-scoped cache retains compressed original bytes, their SHA-256, normalized inputs, model version, source stage, trade date, optional publication time and host first receipt. Each revision is immutable. The default replay requires both receipt and any known publication to precede the cutoff. Later final data cannot revise the earlier view. Among eligible daily files the newest trade date wins, then clearing stage, source publication or receipt, and a stable revision tie-break. The same reader serves the chart, trade review and CLI.

Every 30 seconds the backend can record a fresh MNQ print from the existing independent recorder’s status. It checks owner, process, capture, contract, data mode, book quality and clock freshness. Each mark retains its market receipt time, observation time, capture and event index. The automatic view reprices at that saved observation clock for up to 90 seconds. With no eligible mark it shows the dated daily reference. This path never changes orders, bot configuration, recorder tasks or account selection.

From `backend` on the authorized host, use `python tools/nasdaq_gex.py --root <absolute-cache> --owner <owner-id> preview <file>`, then repeat with `import <file> --expected-id <preview-id>`. Use `levels --contract CON.F.US.MNQ.Z26 --as-of <timestamp>` for strict replay.

To establish a historical reconstruction, an operator must verify independent source evidence identifying the exact revision and when it became accessible. Examples include an archived timestamped distributor delivery receipt with the file digest or a timestamped immutable source release manifest. A bulletin’s expected schedule, a trade date and a later downloaded file alone are insufficient. Preserve the original evidence bytes. Run `attest <receipt.json> <evidence-file>` with a JSON receipt containing `schema` equal to `nq-publication-receipt-v1`, the preview `id`, `raw_sha256`, exact `source`, `available_at`, a human-readable `reference`, and `evidence_sha256`. The host checks the digests and input chronology, retains the evidence and original host receipt, and rejects conflicting attestations. Only **Include verified reconstructions** or CLI `--reconstruct` can use this evidence before host receipt. A reconstructed result carries that label.

Storage is under `TOPSIGNAL_DATABENTO_CACHE_DIR/nasdaq-gex-v1/<owner-hash>/snapshots.sqlite3`. Limits are 8 MiB and 24,000 rows per file, 24 daily revisions or 1,440 quote revisions per trade date, 1 GiB per owner database and a 10 GiB drive free-space floor. Capacity exhaustion stops new writes. Historical inputs remain available. The full market-cache backup includes the database using SQLite online backup. Verify the off-device copy and original-file digest before any separately authorized archival or retention change. [Storage policy](supabase-storage-policy.md)
