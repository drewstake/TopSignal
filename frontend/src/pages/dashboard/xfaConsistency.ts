import type { AccountPnlCalendarDay } from "../../lib/types";

export const XFA_CONSISTENCY_PERCENT = 40;
export const XFA_REQUIRED_DAYS = 3;

export function getXfaConsistency(
  days: readonly AccountPnlCalendarDay[],
  lastPayoutDay: string,
  tradingDay: string,
  sessionClosed: boolean,
) {
  let netCents = 0;
  let bestCents = 0;
  let lockedBestCents = 0;
  let openNetCents = 0;
  let lockedDays = 0;
  let openDay = false;
  for (const day of days) {
    if (day.trade_count <= 0 || day.date <= lastPayoutDay || day.date > tradingDay) continue;
    const cents = Math.round(day.net_pnl * 100);
    netCents += cents;
    bestCents = Math.max(bestCents, cents);
    if (day.date === tradingDay && !sessionClosed) {
      openDay = true;
      openNetCents += cents;
    } else {
      lockedDays += 1;
      lockedBestCents = Math.max(lockedBestCents, cents);
    }
  }
  // Round the required net up to the next cent. Topstep compares the unrounded share.
  const requiredCents = Math.ceil(bestCents * 100 / XFA_CONSISTENCY_PERCENT);
  const lockedNetCents = netCents - openNetCents;
  // For a session ending at X, both X and the previous best must fit within
  // 40% of (locked net + X). Check the previous best at the upper endpoint.
  const numerator = lockedNetCents * XFA_CONSISTENCY_PERCENT;
  const denominator = 100 - XFA_CONSISTENCY_PERCENT;
  const limitCents = Math.floor(numerator / denominator);
  const belowCents = Math.ceil(numerator / denominator) - 1;
  const canMeetLimit = lockedNetCents > 0 &&
    lockedBestCents * 100 <= (lockedNetCents + limitCents) * XFA_CONSISTENCY_PERCENT;
  const canFinishBelow = canMeetLimit &&
    lockedBestCents * 100 < (lockedNetCents + belowCents) * XFA_CONSISTENCY_PERCENT;
  return {
    net: netCents / 100,
    best: bestCents > 0 ? bestCents / 100 : null,
    share: netCents > 0 ? 100 * bestCents / netCents : null,
    remaining: bestCents > 0 ? Math.max(0, requiredCents - netCents) / 100 : null,
    sessionLimit: canMeetLimit ? {
      maxNet: limitCents / 100,
      maxNetBelow: canFinishBelow ? belowCents / 100 : null,
      room: (limitCents - openNetCents) / 100,
    } : null,
    lockedDays,
    openDay,
  };
}
