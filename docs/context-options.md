# Reading Webull and Public options in Terminal

Use **Terminal → Context → Positioning** to select NDX, QQQ, SPX, SPY or VIX.
**Flow** shows the last minute of observed premium. **Customize** controls the
NDX overlay and optional nearby-level details on hover. These are observational studies. They have no
order, risk, sizing or automatic filter path. Neither a gamma wall nor an
execution measures resting MNQ liquidity.

## Inputs and coverage

The observer takes standard 100-unit pairs from Webull's
[option snapshots](https://developer.webull.com/apis/docs/reference/option-snapshot/)
and [individual trades](https://developer.webull.com/apis/docs/reference/option-tick/).
The QQQ portion reuses the current recorder's Webull observations. The dedicated
[QQQ model](qqq-options-levels.md) and [options studies](options-study.md)
continue separately. In particular, the Context tab's smaller QQQ sample can
differ from the full QQQ study. The overlap check uses the full model's eligible
publication.

During regular hours, Public supplies [index cash quotes](https://public.com/api/docs/resources/market-data/get-quotes)
and [chains](https://public.com/api/docs/resources/market-data/get-option-chain) for NDX, SPX and VIX.
Request all strikes for each active [listed date](https://public.com/api/docs/resources/market-data/get-option-expirations)
in rotation. A listing can omit roots. The December 23 check returned NDXP
and SPXW for those two indices, so Webull's AM coverage still matters.
**Health** shows the number of dates visited and the last response's valid
rows, which can be zero even on a successful visit. **Positioning** counts
the contracts currently selected from each provider. A complete pass does
not imply simultaneous fresh quotes at every strike.

Within an index, match contracts by standard root, expiration, right and
strike. Keep one whole row per contract, preferring a row with gamma and OI,
then the newer quote. Webull wins a tie. Public must supply a positive,
uncrossed two-sided market and a timestamp for each side. The older side
sets its age. Select index quotes under 26 seconds old, leaving four seconds
for delivery inside the 30-second expiry. An option trade cannot refresh a
quote. Only Webull executions and Webull quote history enter trade classification.

Treat every value as a **sample**. The scanner prioritizes nearby pairs and
rotates through wings and additional expirations. A contract that has no recent
quote disappears. Dominant positions outside the sample may go unseen. Missing
open interest (OI), missing Greeks, rejected data and a quiet tape have different
meanings from zero. A live label requires at least one accepted fresh option
quote. It says nothing about whole-chain coverage. The panel shows the number
of fresh series and latest quote time. Individual inputs must have zero reported
delay, belong to the session and be less than 30 seconds old. Future timestamps
and expired series are excluded.

Use New York time and the existing TopSignal holiday calendar. The observer
samples QQQ and SPY from 07:30 to 09:25 ET and during regular hours.
The SPY wall study uses the same early window and ends at the equity close.
Both ETFs require fresh data after the five-minute break. The observer samples
[Nasdaq index options](https://www.nasdaq.com/NDX_NDXP_Factsheet) during regular hours only.
Standard NDX and SPX series settle in the morning. Their last trading session
precedes expiration. NDXP and SPXW are PM series. The observer removes expiring
PM series at 16:00 ET, or 13:00 ET on short days. It ends regular sampling for
the other Nasdaq and ETF expiries 15 minutes later.

For [SPX](https://www.cboe.com/tradable-products/sp-500/spx-options/spx-specifications)
and [VIX options](https://www.cboe.com/tradable_products/vix/vix_options/specifications),
the normal [Cboe windows](https://www.cboe.com/about/hours/us-options) include
20:15 to 09:25 ET for the following trading date and 09:30 to 17:00 ET including
the curb. VIX and VIXW are excluded on their settlement date, including its
preceding evening. The observer skips special holiday extensions and early-close
curb hours. DTE counts calendar days from the exchange trading date. Wednesday
PM contracts can therefore show 0DTE on Tuesday evening. Availability still
depends on fresh Webull quotes and trades. The evening sample cannot inherit
an afternoon timestamp.

## Positioning and changes

The dealer convention assumes long calls and short puts. For each strike,
sum provider gamma × OI × 100 separately by side. The call and put walls are
the largest respective sums in the fresh sample. Use only matched call and
put pairs sharing root, expiry and strike with reported gamma and OI.
Require at least three distinct paired strikes and nonzero exposure on each
side for a wall. Rank peak OI separately, including rows without gamma.
Daily [open interest](https://www.optionseducation.org/referencelibrary/faq/general-information)
does not identify dealers, intraday opening trades or net customer direction.

Subtract put from call gamma to estimate signed delta units per index point.
The three largest positive and three largest negative concentrations describe
that distribution. Multiplying by the square of a fresh reference level and
0.01 converts to estimated USD delta-notional change per 1% move. Without a
reference, native strike rankings and per-point gamma remain usable. Dollar
exposure is unavailable. The expiry rows separate 0DTE from later positioning.
Changes in net exposure and wall strikes compare only the intersection of
eligible contracts now and 60 to 65 seconds ago. Changing coverage can still
change a displayed wall without any corresponding shift on matched contracts.

For NDX, the headline comparison (`matched` version 1) shows how many paired
contracts qualify on both observations for the same futures delivery. Hover
for the common expirations. Compare both sets of gamma weights at the current
index scale. When the index ages out, use native gamma units per point. Fewer
than three comparable paired strikes or missing weight on either side leaves
the comparison unavailable. Retain the raw rotating view and its original
change for research. Treat each visible expiry row, wall and flip as a sample.

In **Options → Compare**, each side shows net modeled exposure for the dates
present in both QQQ and native NQ, alongside its own full totals. Hover for
the shared dates and available input ages. The same dates can still have
different trading hours, delivery bases, coverage and pricing assumptions.
An expired or stale input, a different delivery, or no common dates leaves
the comparison unavailable.

The estimated NDX or SPX flip uses the same fixed-strike IV, zero-carry
crossing solver as the QQQ model. For AM series the model uses time to
09:30 ET by adjusting the solver's volatility width, leaving reported IV
unchanged. For PM series it uses the equity close. A flip needs a crossing
inside the sampled strikes, agreement with current provider gamma and adequate
exposure. It is withheld near expiry or if the checks fail. Rates, dividends,
settlement prices and changing volatility can all move the actual exposure.

## NDX mapping and independent comparisons

NDX and SPX use Public's direct INDEX last price during cash hours. Verify
the instrument, trading date, price scale, receipt and provider clocks. A
price expires four seconds after its provider timestamp. A missed NDX poll
keeps the cash basis history for up to 12 seconds from the last cash quote.
That wait never extends a mapped level's own deadline. A held cash basis can
still map strikes when dollar GEX and the flip have expired. After the cash
window lapses, the separately labeled estimate can qualify again using
[put-call parity](https://www.optionseducation.org/advancedconcepts/put-call-parity)
on actual NDXP or SPXW pairs expiring that trading day. The median of strike
plus call midpoint minus put midpoint approximates a near-expiry forward under
zero carry. **Parity is an estimate**, with potential rate, dividend, spread
and timing error. This can be especially important for overnight SPX, when
the cash index is closed. The coarser price used to center the scanner never
supplies this estimate.

- Require three or more distinct strikes within 0.5% of their implied levels.
  Both markets must have positive bids and strictly wider asks. Quotes must be
  under four seconds old. Call and put times may differ by at most one second.
  The entire retained set must fit within 1.5 seconds.
- Reject pairs with combined spread over five NDX points or 1.5 SPX points.
  Reject the estimate if the retained midpoint range exceeds 2.5 NDX points
  or 0.75 SPX points.
- For the NDX overlay, pair the index estimate with the independent recorder's
  MNQ midpoint, keeping the entire timestamp span within 1.5 seconds. Subtract
  the index level from the futures midpoint. Require at least three distinct
  synchronized pairs in 60 seconds with no observation gap over 30 seconds.
  Use the median of up to seven pairs. The absolute difference must be within
  5% of the index, the sample range within five points, and the latest estimate
  within 2.5 points of the median.
- Add this basis to each NDX strike and round to a quarter point. MNQ and NQ
  use the same dated delivery's MNQ reference. Never reuse validation across
  a source, delivery or session change. Between polls, hold a validated basis
  for at most 12 seconds from the matched pair. Require a current recorder
  mark under seven seconds old. A contradictory synchronized pair or a missing
  current book suppresses the overlay. These checks bound disagreement and
  freshness. They cannot validate the estimate against an unavailable cash feed.
- The optional tooltip reports another model's wall within five futures points.
  The comparison sources are the existing mapped QQQ walls and eligible
  [native NQ daily walls](nasdaq-gex.md). The latter use dated inputs and a
  recorded mark. Missing sources stay unknown. The distance is a display
  tolerance with no calibrated predictive meaning.

SPX and SPY stay on their own scales. Compare the direction of each sampled
one-minute return with MNQ. A flat or missing comparator yields neither
direction. Hover to inspect uncalibrated touches. A wall reaction uses a
30-second lookback. After approaching from above or below,
the reference must reach or cross a known wall, then return at least 0.05
native points to the original side. A reclaim returns above, a rejection below.
The observation expires after ten seconds. SPY uses the existing ETF reaction
rule with a three-second maximum gap. For SPX, require three distinct sampled
references from one source at the same wall with no more than 15 seconds
between observations. Sparse snapshots can miss reactions entirely.

### Shifted-level check

On the isolated December 22, 2026 restore, join 44,279 regular-hours SPY
quotes to their recorded wall publications. Use the published levels only
while valid, reject provider ages over two seconds, and apply the same
30-second reaction test to both directions. Count each non-overlapping
30-second ET interval at most once if any eligible observation has a
reaction. Shift both strikes together and keep quote history fixed.

| Shift in SPY dollars | Intervals with a reaction out of 778 eligible |
| ---: | ---: |
| −1.00 | 36 |
| −0.25 | 56 |
| 0 | 66 |
| +0.25 | 50 |
| +1.00 | 31 |

Nearby artificial levels also triggered frequently. This comparison counts
labels, with no estimate of forward returns, trading costs or statistical
significance. Keep reactions and nearby levels in optional detail only.

VIX positioning uses **options only**. For each expiry, subtract put gamma ×
OI × 100 from the corresponding call sum. Show this per-point proxy only
with at least three matched strikes carrying weight and positive total
weight on both sides. Treat each maturity separately because its forward
can differ. The overview shows a separate Public cash VIX reading for under
four seconds. It cannot supply a missing IV comparison. There is no pooled
VIX wall, dollar conversion, implied futures price or MNQ projection.
VIX also reports sampled OI, volume, premium and option IV.
Displayed IV is the median reported IV in the fresh sample. IV change is the
median of changes for at least two matched series over the sampled minute.
Positive and negative changes indicate expansion and contraction in those
options. The VIX comparison tests the inverse sign against MNQ. The relationship
is an exploratory hypothesis.

## Trade interpretation and replay

The separate QQQ Research panel infers activity from changes in cumulative
volume. Its last price and estimated side can apply to many unseen trades.
In the 100-contract regression a final $2 ask implies $20,000 of buying.
The individual print fixture has 90 contracts at a $1.80 bid and ten at a
$2 ask, for $18,200 gross and $2,000 classified at the ask. The Context
print table stays empty until it receives actual tick evidence.

Gross premium equals execution price × contract volume × 100. The rolling
60-second window groups by call or put, expiration and strike. Large means
at least $100,000 per observed print. Repeated counts distinct series with two
or more such prints. Unusual activity lists up to three leaders with reported
volume of at least 100 contracts and at least twice positive daily OI. These
are descriptive screens. They have no assigned probability or trading effect.

Estimate buyer initiation only at the ask and seller initiation only at the bid
using a valid, unlocked two-sided quote seen before the execution and no more
than two seconds old. Midpoints, out-of-market prints, missing quotes and
observed same-millisecond prints across multiple contracts remain unknown.
Legs can also arrive separately or never appear in the sample. Call and put
premium alone cannot establish sentiment. Near-wall premium requires a wall
observed within the preceding four seconds and a trade strike within 0.1% of
that wall.

For identical contract, exchange time, price, size and vendor side, retain
the highest multiplicity seen in any one overlapping response. Webull's
sampled windows can truncate bursts and cannot resolve corrections reliably.
Above 32,768 distinct trade keys per underlying, suppress the affected minute's
summary and set `flow_overflow`. The dedicated QQQ archive continues separately.
Only inputs received by the observer contribute. Use frame availability for
historical studies and exclude gaps before drawing conclusions. See the
[sweep review and holdout protocol](context-research.md).
