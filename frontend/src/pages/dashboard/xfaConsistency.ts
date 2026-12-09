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
  let lockedDays = 0;
  let openDay = false;
  for (const day of days) {
    if (day.trade_count <= 0 || day.date <= lastPayoutDay || day.date > tradingDay) continue;
    const cents = Math.round(day.net_pnl * 100);
    netCents += cents;
    bestCents = Math.max(bestCents, cents);
    if (day.date === tradingDay && !sessionClosed) openDay = true;
    else lockedDays += 1;
  }
  // Round the required net up to the next cent. Topstep compares the unrounded share.
  const requiredCents = Math.ceil(bestCents * 100 / XFA_CONSISTENCY_PERCENT);
  return {
    net: netCents / 100,
    best: bestCents > 0 ? bestCents / 100 : null,
    share: netCents > 0 ? 100 * bestCents / netCents : null,
    remaining: bestCents > 0 ? Math.max(0, requiredCents - netCents) / 100 : null,
    lockedDays,
    openDay,
  };
}
