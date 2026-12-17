# TopBot QQQ wall reclaim v2

This practice strategy is opt-in per MNQ account through the saved TopBot revision `qqq_wall_reclaim_v2`. A deployment alone leaves current selections unchanged. Stop and Start preserve the selection. The earlier imbalance strategy remains available for other configurations. Existing trades retain the exit plan saved at entry.

## Signal

- Start at 09:30 New York. Reserve the final 126 seconds before the earlier of the TopBot cutoff (normally 14:30) or the equity close. Normal exchange, daily P&L, position, account and worker checks still apply.
- Sample the worker's continuous MNQ book on incoming updates at least 250 ms apart. Require an uncrossed book, ten levels on each side and both best quotes at most two seconds old. A reset, a sequence break or a missing clock second clears the approach.
- Use the current owner's successfully archived same-day QQQ publication for the exact MNQ delivery. Require both rank-one call and put levels, synchronized inputs less than 20 seconds old and contributing quotes less than 30 seconds old. Incomplete refreshes and unavailable inputs block entry. The [options study](options-study.md) and later historical downloads cannot trigger trades.
- As the midpoint moves from more than five points away to within five, freeze the level from the prior observation. Resolve ties by distance, lower price, then calls. Cancel if the primary strike changes, the book or publication becomes unusable, the price leaves the band or 30 seconds elapse without a reclaim.
- Require a touch or cross followed by a two-point return to the original side. From above, buy only with at least +10% imbalance. From below, sell only at −10% or lower. Compute (bid size − ask size) / (bid size + ask size) across the nearest ten levels on each side. Decide on the first recovery with a spread no wider than one point.
- Reserve 126 seconds after each valid candidate, including weak confirmations and previously used strikes. Only the first confirmed reclaim per strike and option type each Eastern day qualifies, even if the order is withheld. The worker saves the reservation and consumed levels before it can route an order. The signal expires after two seconds. Recheck the band, direction, quotes, wall and strength before dispatch.

## Exits and review

Start with one MNQ and a fixed broker bracket of 24 points of risk and 36 points to target (96 and 144 ticks). No trailing or break-even adjustment. The worker requests a close after 120 seconds from the verified entry fill or at the session cutoff, whichever comes first. While the fill is unverified the provisional deadline is measured from order preparation. Earlier risk exits remain active. Polling, disconnects, reconciliation and slippage can delay exits or increase losses. The timer requires the worker.

The entry audit records the frozen strike, side, mapped price, publication time, approach, touch, confirmation, depth evidence, rechecks and versioned settings. The runner saves verified fills and exit reasons. Filter by strategy version when reviewing results. Account totals include older strategies. The separate 25-point comparison study excludes trades with different initial risk.

The December 16 development replay used independent sampled books and simulated fills. Practice uses a separate worker book, broker brackets and dispatch checks. Results can differ. Review new sessions separately from development data, compare net results after fees and check missing observations before changing one rule at a time. The small exploratory sample does not establish profitability.
