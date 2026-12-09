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
    net: 100, best: 100, share: 100, remaining: 150, lockedDays: 3, openDay: true,
  });
  expect(getXfaConsistency(rows, "2026-12-02", today, true)).toMatchObject({ lockedDays: 4, openDay: false });
  expect(getXfaConsistency(rows, today, today, true)).toMatchObject({ net: 0, best: null, share: null, remaining: null, lockedDays: 0 });
});

it("uses cents for the inclusive threshold and the next cent when the required total is fractional", () => {
  const rows = [day("2026-12-07", 400), day("2026-12-08", 300), day(today, 300)];
  expect(getXfaConsistency(rows, "", today, true)).toMatchObject({ share: 40, remaining: 0 });
  rows[0] = day("2026-12-07", 400.01);
  expect(getXfaConsistency(rows, "", today, true).remaining).toBe(0.02);
  expect(getXfaConsistency(rows, "", today, true).share).toBeGreaterThan(40);
  rows[1] = day("2026-12-08", -1000);
  expect(getXfaConsistency(rows, "", today, true)).toMatchObject({ net: -299.99, share: null, remaining: 1300.02 });
});
