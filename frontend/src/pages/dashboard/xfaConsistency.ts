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
  let lockedNetCents = 0;
  let lockedDays = 0;
  let openDay = false;
  for (const day of days) {
    if (day.trade_count <= 0 || day.date <= lastPayoutDay || day.date > tradingDay) continue;
    const cents = Math.round(day.net_pnl * 100);
    netCents += cents;
    bestCents = Math.max(bestCents, cents);
    if (day.date === tradingDay && !sessionClosed) {
      openDay = true;
    } else {
      lockedDays += 1;
      lockedNetCents += cents;
      lockedBestCents = Math.max(lockedBestCents, cents);
    }
  }
  // Both the previous best and this session must be strictly below 40% of
  // the projected net. Move each equality boundary inward to the nearest cent.
  const minCents = Math.floor(lockedBestCents * 100 / XFA_CONSISTENCY_PERCENT) - lockedNetCents + 1;
  const maxCents = Math.ceil(lockedNetCents * XFA_CONSISTENCY_PERCENT / (100 - XFA_CONSISTENCY_PERCENT)) - 1;
  return {
    net: netCents / 100,
    best: bestCents > 0 ? bestCents / 100 : null,
    share: netCents > 0 ? 100 * bestCents / netCents : null,
    sessionRange: minCents <= maxCents ? { minNet: minCents / 100, maxNet: maxCents / 100 } : null,
    lockedDays,
    openDay,
  };
}
