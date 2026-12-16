# QQQ at broker fills

In a trade’s progress review, open **QQQ at broker fills** and pick an execution. The last displayed fill is selected initially. A truncated history is labeled. Opening and closing labels depend on the broker’s realized P&L field. The selector works even when an opening fill could not be identified.

The panel reads one archived [QQQ calculation](qqq-options-levels.md) at the selected broker timestamp, preserving microseconds. Changing fills or collapsing the panel cancels the previous read. The same delivery, session and freshness checks apply as at entry. A missing publication stays missing. The chart keeps its entry lines. The selector shows distance from the fill to each primary wall and, when available, the flip, net GEX, confidence and regime. Net change requires a matching contract and expiration and a publication at or after the entry publication.

## Check completed TopBot round trips

Run on peteamdpc from the installed backend after the options session closes. Supply the local cache path, the account under review and one ET date. The optional second invocation uses available daily NQ revisions with contemporaneous MNQ marks. Keep these cohorts separate.

```powershell
& ./.venv/Scripts/python.exe -B tools/options_trade_check.py --root $cache --account $account --day $day
& ./.venv/Scripts/python.exe -B tools/options_trade_check.py --root $cache --account $account --day $day --native
```

The tool reads local evidence and prints aggregates. It has no order, subscription or database write path. The [registered study](options-study.md) remains separate. The same January 4 through February 12, 2027 holdout stays sealed until February 13 ET. All earlier fill checks are exploratory. An unconfirmed or provisional broker day may change.

1. Count directional MNQ decisions and verified opening and closing receipts during regular US equity hours. Use the actual depth check time for decisions and broker times for fills. Match a unique attempt, decision, configuration, correlation, run and contract. Require one or two contracts, one distinct fill per leg and one intact broker revision per fill. Check both legs against [ProjectX trade fields](https://gateway.docs.projectx.com/docs/api-reference/trade/trade-search/) and reconcile the reported closing gross, fees and net with the actual price difference and [MNQ contract value](https://www.cmegroup.com/markets/equities/nasdaq/micro-e-mini-nasdaq-100.contractSpecs.html). Split, revised, reused and incomplete fills are excluded.
2. For QQQ, require the original observation link and the same fresh publication available by each event. For daily NQ, require the revision and matching mark received by that event. Never use a later fill to supply decision context. Report the count whose classification changed between decision and entry.
3. At the decision, a primary wall from zero through ten points ahead in the trade direction counts as near. Use the checked ask for buys and bid for sells. Compare recorded net against skipping these trades with zero P&L and no replacements. This comparison covers completed, verified trades with decision context. It cannot model how a skip would change later trading.
4. For near decisions, measure the price difference against a quote five seconds after the check. Positive dollars mean a better entry quote. This measures price only. A delayed entry could miss a trade or change the entire subsequent path.
5. Separately classify proximity at the actual entry price. For near entries still open after 30 seconds, compare the observed opposite side with the eventual exit, retaining quantity and fees. Earlier actual exits remain separate.

Both timing checks require an audit receipt by the target time and the first independent MNQ quote 250 milliseconds to two seconds after it. Every intermediate recorded book must be clean, with consecutive indices, the same delivery and stream, and no missing whole second. Require sufficient displayed size at the first eligible price. Report exclusions and repeat with one adverse tick. A displayed price cannot prove a fill, queue position or future liquidity. A zero sample has no dollar estimate. These results have no effect on TopBot.
