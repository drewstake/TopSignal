import { expect, it } from "vitest";
import type { AccountPnlCalendarDay } from "../../lib/types";
import { getXfaConsistency } from "./xfaConsistency";

const today = "2026-12-09";
function day(date: string, net_pnl: number, trade_count = 1): AccountPnlCalendarDay {
  return { date, trade_count, net_pnl, gross_pnl: net_pnl + 2, fees: 2 };
}

it("includes losing and breakeven days, excludes the payout day and future dates, and locks the open session at close", () => {
  const rows = [day("2026-12-01", 9000), day("2026-12-02", 300), day("2026-12-03", 100),
    day("2026-12-04", -50), day("2026-12-07", 0), day("2026-12-08", 0, 0), day(today, 50), day("2026-12-10", 1000)];
  expect(getXfaConsistency(rows, "2026-12-02", today, false)).toEqual({
    net: 100, best: 100, share: 100, sessionRange: null, lockedDays: 3, openDay: true,
  });
  expect(getXfaConsistency(rows, "2026-12-02", today, true)).toMatchObject({ lockedDays: 4, openDay: false });
  expect(getXfaConsistency(rows, today, today, true)).toMatchObject({ net: 0, best: null, share: null, sessionRange: null, lockedDays: 0 });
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
