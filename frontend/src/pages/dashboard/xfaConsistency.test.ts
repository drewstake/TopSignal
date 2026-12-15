import { expect, it } from "vitest";
import type { AccountPnlCalendarDay } from "../../lib/types";
import { getXfaConsistency, getXfaPayoutSplit, getXfaPayoutStatus } from "./xfaConsistency";

const today = "2026-12-09";
function day(date: string, net_pnl: number, trade_count = 1): AccountPnlCalendarDay {
  return { date, trade_count, net_pnl, gross_pnl: net_pnl + 2, fees: 2 };
}

it("includes losing and breakeven days, excludes the payout day and future dates, and locks the open session at close", () => {
  const rows = [day("2026-12-01", 9000), day("2026-12-02", 300), day("2026-12-03", 100),
    day("2026-12-04", -50), day("2026-12-07", 0), day("2026-12-08", 0, 0), day(today, 50), day("2026-12-10", 1000)];
  expect(getXfaConsistency(rows, "2026-12-02", today, false)).toEqual({
    net: 100, best: 100, share: 100, sessionRange: null, lockedDays: 3, openDay: true, qualifiedBeforeToday: false,
  });
  expect(getXfaConsistency(rows, "2026-12-02", today, true)).toMatchObject({ lockedDays: 4, openDay: false });
  expect(getXfaConsistency(rows, today, today, true)).toMatchObject({ net: 0, best: null, share: null, sessionRange: null, lockedDays: 0 });
});

const active = { balance: 250, provider_data_stale: false, account_state: "ACTIVE", can_trade: true } as const;
const threeDays = [day("2026-12-07", 400), day("2026-12-08", 300), day(today, 300)];

it.each([
  [250, 125, 112.50, 12.50],
  [2558.42, 1279.21, 1151.29, 127.92],
  [2558.43, 1279.21, 1151.29, 127.92],
  [250.10, 125.05, 112.55, 12.50],
  [6000.01, 3000, 2700, 300],
])("splits half of a $%s balance independently of cycle profit and reconciles every cent", (balance, request, trader, topstep) => {
  const stats = getXfaConsistency(threeDays, "", today, true);
  const status = getXfaPayoutStatus(stats, { ...active, balance }, true);
  if (status.label !== "Likely eligible") throw Error(status.detail);
  expect(getXfaPayoutSplit(status.halfBalanceCents, null)).toEqual({ request, trader, topstep, needsCap: false });
});

it("requires a valid cap only when it can affect the payout and applies it before the split", () => {
  expect(getXfaPayoutSplit(300001, null)).toBeNull();
  expect(getXfaPayoutSplit(300001, 9999)).toBeNull();
  expect(getXfaPayoutSplit(350000, 4000)).toEqual({ request: 3500, trader: 3150, topstep: 350, needsCap: true });
  for (const cap of [3000, 4000, 6000, 8000, 12000]) {
    expect(getXfaPayoutSplit(1500000, cap)).toEqual({ request: cap, trader: cap * 0.9, topstep: cap * 0.1, needsCap: true });
  }
});

it("accepts exactly 40% for payouts, rejects a one-cent miss and resets after a payout request", () => {
  const exact = getXfaConsistency(threeDays, "", today, true);
  expect(getXfaPayoutStatus(exact, active, true).label).toBe("Likely eligible");
  const miss = getXfaConsistency([...threeDays.slice(0, 2), day(today, 299.99)], "", today, true);
  expect(getXfaPayoutStatus(miss, active, true).detail).toBe("Best day exceeds 40%");
  const reset = getXfaConsistency(threeDays, "2026-12-07", today, true);
  expect(getXfaPayoutStatus(reset, active, true).detail).toBe("1 more trading day needed");
  const loss = getXfaConsistency([...threeDays.slice(0, 2), day(today, -700)], "", today, true);
  expect(getXfaPayoutStatus(loss, active, true).detail).toBe("Positive net profit needed");
});

it("checks the current balance and account status separately from cycle profit", () => {
  const stats = getXfaConsistency(threeDays, "", today, true);
  expect(getXfaPayoutStatus(stats, { ...active, balance: 249.99 }, true).detail).toBe("$250 balance needed");
  for (const account of [{ ...active, balance: null }, { ...active, provider_data_stale: true },
    { ...active, account_state: "LOCKED_OUT" as const }, { ...active, can_trade: false }]) {
    expect(getXfaPayoutStatus(stats, account, true).label).toBe("Check account");
  }
});

it("does not rely on an unlocked improvement or ignore a new loss", () => {
  const prior = [day("2026-12-04", 400), day("2026-12-07", 300), day("2026-12-08", 200)];
  const improved = getXfaConsistency([...prior, day(today, 100)], "", today, false);
  expect(getXfaPayoutStatus(improved, active, false).label).toBe("Pending");
  const declined = getXfaConsistency([...prior, day("2026-12-03", 100), day(today, -1)], "", today, false);
  expect(getXfaPayoutStatus(declined, active, false).label).toBe("Not yet");
});

it("excludes exact 40% at both ends and rounds fractional boundaries inward", () => {
  const rows = [day("2026-12-07", 820.06), day("2026-12-08", 500), day(today, 405.12)];
  expect(getXfaConsistency(rows, "", today, true).sessionRange).toEqual({ minNet: 324.98, maxNet: 1150.11 });
  rows[0] = day("2026-12-07", 820.07);
  expect(getXfaConsistency(rows, "", today, true).sessionRange).toEqual({ minNet: 324.99, maxNet: 1150.12 });
});

it("holds the full-session range fixed during trading and recalculates it at the lock", () => {
  const locked = [day("2026-12-07", 450), day("2026-12-08", 350)];
  for (const pnl of [100, -50, 540]) {
    expect(getXfaConsistency([...locked, day(today, pnl)], "", today, false).sessionRange)
      .toEqual({ minNet: 325.01, maxNet: 533.33 });
  }
  expect(getXfaConsistency([...locked, day(today, 100)], "", today, true).sessionRange)
    .toEqual({ minNet: 225.01, maxNet: 599.99 });
});

it("reports no range when one session cannot bring the best day strictly below 40%", () => {
  const locked = [day("2026-12-07", 400), day("2026-12-08", 200)];
  expect(getXfaConsistency(locked, "", today, false).sessionRange).toBeNull();
  expect(getXfaConsistency([day("2026-12-07", 400), day("2026-12-08", 199.99)], "", today, false).sessionRange).toBeNull();
  expect(getXfaConsistency([day("2026-12-07", -50), day(today, 500)], "", today, false).sessionRange).toBeNull();
  expect(getXfaConsistency([], "", today, false).sessionRange).toBeNull();
  locked.push(day(today, 300));
  expect(getXfaConsistency(locked, "2026-12-08", today, true).sessionRange).toBeNull();
});

it("includes losses when the account is already below 40% and supports a single valid cent", () => {
  const rows = [day("2026-12-07", 100), day("2026-12-08", 100), day(today, 100)];
  expect(getXfaConsistency(rows, "", today, true).sessionRange).toEqual({ minNet: -49.99, maxNet: 199.99 });
  const cents = [day("2026-12-07", 0.02), day("2026-12-08", 0.02)];
  expect(getXfaConsistency(cents, "", today, false).sessionRange).toEqual({ minNet: 0.02, maxNet: 0.02 });
});
