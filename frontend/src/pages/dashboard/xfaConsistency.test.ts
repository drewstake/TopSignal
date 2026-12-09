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
    net: 100, best: 100, share: 100, remaining: 150, sessionLimit: null, lockedDays: 3, openDay: true,
  });
  expect(getXfaConsistency(rows, "2026-12-02", today, true)).toMatchObject({ lockedDays: 4, openDay: false });
  expect(getXfaConsistency(rows, today, today, true)).toMatchObject({ net: 0, best: null, share: null, remaining: null, lockedDays: 0 });
});

it("finds the highest compliant cent and distinguishes strictly under 40% from exactly 40%", () => {
  const rows = [day("2026-12-07", 820.06), day("2026-12-08", 500), day(today, 405.12)];
  expect(getXfaConsistency(rows, "", today, true)).toMatchObject({
    remaining: 324.97, sessionLimit: { maxNet: 1150.12, maxNetBelow: 1150.11, room: 1150.12 },
  });
  // At the upper limit, the projected session itself becomes the new best day.
  expect(115012 * 100).toBe((172518 + 115012) * 40);
  expect(115013 * 100).toBeGreaterThan((172518 + 115013) * 40);
  rows[2] = day(today, 405.13);
  expect(getXfaConsistency(rows, "", today, true).sessionLimit).toMatchObject({ maxNet: 1150.12, maxNetBelow: 1150.12 });
});

it("keeps the open-session ceiling fixed as intraday net changes, including losses and overshoots", () => {
  const locked = [day("2026-12-07", 450), day("2026-12-08", 350)];
  for (const [pnl, room] of [[100, 433.33], [-50, 583.33], [540, -6.67]]) {
    expect(getXfaConsistency([...locked, day(today, pnl)], "", today, false).sessionLimit)
      .toEqual({ maxNet: 533.33, maxNetBelow: 533.33, room });
  }
  expect(getXfaConsistency([...locked, day(today, 100)], "", today, true).sessionLimit?.maxNet).toBe(600);
});

it("checks the previous best, the payout boundary and whether the only feasible result is exact equality", () => {
  const locked = [day("2026-12-07", 400), day("2026-12-08", 200)];
  expect(getXfaConsistency(locked, "", today, false).sessionLimit)
    .toEqual({ maxNet: 400, maxNetBelow: null, room: 400 });
  expect(getXfaConsistency(locked, "2026-12-07", today, false).sessionLimit).toBeNull();
  expect(getXfaConsistency([day("2026-12-07", 400), day("2026-12-08", 199.99)], "", today, false).sessionLimit).toBeNull();
  expect(getXfaConsistency([day("2026-12-07", -50), day(today, 500)], "", today, false).sessionLimit).toBeNull();
  expect(getXfaConsistency([], "", today, false).sessionLimit).toBeNull();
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
