# Terminal signal quality

## Option map comparison v1

The terminal follows the contracts in a selected strike across changes in the
QQQ to futures basis. A changed scope, underlying, delivery or expiration set
retires the selection. Losing a live QQQ publication clears its selected strike.
A closed or delayed chain can still be inspected with its status visible.

On December 21, 2026 from 09:30 through 16:00 ET the isolated restore of
`qqq-levels-v1` supplied 2,291 eligible same-day H27 publications. Use publication
time in that interval, spot and future timestamps within 1.5 seconds of each
other, both less than 20 seconds old at publication, and oldest included quote
under 30 seconds. All inputs must precede or equal valuation and publication.

| Comparison in futures points | Samples | Median | 95th percentile | Above five |
| --- | ---: | ---: | ---: | ---: |
| Absolute future minus QQQ times the published ratio | 2,291 | 0.413 | 1.419 | 1 |
| Absolute change in the same leading side and strike on the next eligible publication within 30 seconds | 4,464 | 0 | 0 | 2 |

In 29 publications the residual reached at least two points. That is the
lower edge of the two-to-five-point setup band. One day describes potential
mapping error and gives no estimate of trading performance.

The **shadow** status is a display-only comparison. It requires a live feed,
synchronized marks, complete observed coverage within 2% of spot with at least
two usable contracts on each side, no invalid rows, and the same two leaders
on distinct publications. Repeated reads of a single publication cannot
establish stability. Hold when a prior leader disappears or when the absolute
residual plus the larger leader movement reaches two points. Measure movement
from each leader's first price for at most 30 seconds. A new leader restarts
that comparison. Missing evidence holds eligibility. The coverage denominator
is the received chain and cannot detect a strike absent from every sweep.

This leaves the original chain publications, frozen committed setup price,
reclaim rule and registered study intact. Keep the January 4 through February
12, 2027 ET holdout sealed under the [options study protocol](../backend/tools/options_study.py).
No shadow results are inputs to orders or to that study.
