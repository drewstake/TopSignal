import type { AccountInfo, AccountPnlCalendarDay } from "../../lib/types";

export const XFA_CONSISTENCY_PERCENT = 40;
export const XFA_REQUIRED_DAYS = 3;
// A $125 minimum request can use at most half of the current XFA balance.
const XFA_MIN_BALANCE = 250;
// Consistency caps for the three plan sizes, including the higher promotional caps.
// A DLL tag alone doesn't establish when the trader added the limit.
export const XFA_PAYOUT_CAPS = [3000, 4000, 6000, 8000, 12000] as const;

export function getXfaConsistency(
  days: readonly AccountPnlCalendarDay[],
  lastPayoutDay: string,
  tradingDay: string,
  sessionClosed: boolean,
) {
  let priorNetCents = 0;
  let priorBestCents = 0;
  let priorDays = 0;
  let todayCents: number | null = null;
  for (const day of days) {
    if (day.trade_count <= 0 || day.date <= lastPayoutDay || day.date > tradingDay) continue;
    const cents = Math.round(day.net_pnl * 100);
    if (day.date === tradingDay) {
      todayCents = cents;
    } else {
      priorDays += 1;
      priorNetCents += cents;
      priorBestCents = Math.max(priorBestCents, cents);
    }
  }
  const netCents = priorNetCents + (todayCents ?? 0);
  const bestCents = Math.max(priorBestCents, todayCents ?? 0);
  const openDay = todayCents !== null && !sessionClosed;
  const lockedDays = priorDays + Number(todayCents !== null && sessionClosed);
  const lockedNetCents = openDay ? priorNetCents : netCents;
  const lockedBestCents = openDay ? priorBestCents : bestCents;
  // The payout rule allows exactly 40%. Preserve the stricter planning range below.
  const qualifiedBeforeToday = priorDays >= XFA_REQUIRED_DAYS && priorNetCents > 0
    && priorBestCents * 100 <= priorNetCents * XFA_CONSISTENCY_PERCENT;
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
    qualifiedBeforeToday,
  };
}

type PayoutStatus =
  | { label: "Likely eligible"; halfBalanceCents: number; detail?: never }
  | { label: "Not yet" | "Pending" | "Check account"; detail: string };

// https://help.topstep.com/en/articles/8284233-topstep-payout-policy
export function getXfaPayoutStatus(
  stats: ReturnType<typeof getXfaConsistency>,
  account: Pick<AccountInfo, "balance" | "provider_data_stale" | "account_state" | "can_trade">,
  payoutDayLocked: boolean,
): PayoutStatus {
  const remaining = XFA_REQUIRED_DAYS - stats.lockedDays - Number(stats.openDay);
  if (remaining > 0) {
    return { label: "Not yet", detail: `${remaining} more trading day${remaining === 1 ? "" : "s"} needed` };
  }
  if (stats.share === null) return { label: "Not yet", detail: "Positive net profit needed" };
  if (stats.share > XFA_CONSISTENCY_PERCENT) {
    return { label: "Not yet", detail: `Best day exceeds ${XFA_CONSISTENCY_PERCENT}%` };
  }
  if (!payoutDayLocked && !stats.qualifiedBeforeToday) {
    return { label: "Pending", detail: "Topstep locks today at 5 p.m. ET" };
  }
  if (account.provider_data_stale || account.balance === null || !Number.isFinite(account.balance)) {
    return { label: "Check account", detail: "Refresh account balance" };
  }
  if (account.account_state !== "ACTIVE" || account.can_trade === false) {
    return { label: "Check account", detail: "Confirm status with Topstep" };
  }
  if (account.balance < XFA_MIN_BALANCE) {
    return { label: "Not yet", detail: `$${XFA_MIN_BALANCE} balance needed` };
  }
  // Drop a half cent so the request never exceeds 50% of the current balance.
  return { label: "Likely eligible", halfBalanceCents: Math.floor(Math.round(account.balance * 100) / 2) };
}

export function getXfaPayoutSplit(halfBalanceCents: number, cap: number | null) {
  const needsCap = halfBalanceCents > XFA_PAYOUT_CAPS[0] * 100;
  const selectedCap = XFA_PAYOUT_CAPS.find(value => value === cap);
  if (needsCap && selectedCap === undefined) return null;
  const requestCents = Math.min(halfBalanceCents, (selectedCap ?? XFA_PAYOUT_CAPS[0]) * 100);
  const traderCents = Math.round(requestCents * 9 / 10);
  return {
    needsCap,
    request: requestCents / 100,
    trader: traderCents / 100,
    topstep: (requestCents - traderCents) / 100,
  };
}
