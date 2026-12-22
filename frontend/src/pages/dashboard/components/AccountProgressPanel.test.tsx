// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { accountsApi } from "../../../lib/api";
import { getScopedStorageKey } from "../../../lib/storageScope";
import type { AccountInfo, AccountPnlCalendarDay, AccountTrade } from "../../../lib/types";
import { AccountProgressPanel } from "./AccountProgressPanel";

const accounts = [1, 2, 3, 4, 5].map(id => ({
  id, name: `Combine ${id}`, provider_name: `250KTC-LABS002-V2-DLL-test-${id}`,
  account_state: "ACTIVE", trade_data_source: "projectx", balance: 251197.56,
} as AccountInfo));
const close: AccountTrade = {
  id: 1, account_id: 1, side: "SELL", symbol: "MNQ", contract_id: "MNQ.Z26", size: 2,
  price: 25785, timestamp: "2026-11-25T17:55:42.326Z", pnl: 1200, fees: 2.44,
  order_id: "1", source_trade_id: null,
};
const props = { account: accounts[0], accounts, copyIds: [], singleTrade: close, reloadVersion: 0 };

afterEach(() => { cleanup(); localStorage.clear(); vi.useRealTimers(); vi.restoreAllMocks(); });

it("shows one decision across five verified closes and progress per Freedom combine", async () => {
  vi.spyOn(accountsApi, "getTrades").mockImplementation(async id => [{ ...close, account_id: id }]);
  render(<AccountProgressPanel {...props} />);
  expect(await screen.findByText("1 trade across 5 accounts")).toBeTruthy();
  expect(screen.getByText(/\+\$5,987.80 net on matched accounts/)).toBeTruthy();
  expect(screen.getAllByText("7.98%")).toHaveLength(5);
  expect(screen.getAllByText("$13,802.44")).toHaveLength(5);
  expect(screen.getByText(/\$10,000.00 end-of-day trailing loss limit/)).toBeTruthy();
  expect(screen.queryByText("Trading sample")).toBeNull();
});

it("excludes unmatched, ambiguous, unselected and unreadable fills", async () => {
  const fetch = vi.spyOn(accountsApi, "getTrades").mockImplementation(async id => {
    if (id === 3) throw Error("unavailable");
    if (id === 4) return [close, close].map(trade => ({ ...trade, account_id: id }));
    return [{ ...close, account_id: id, size: 5 }];
  });
  render(<AccountProgressPanel {...props} copyIds={[1, 2, 3, 4]} />);
  expect(await screen.findByText("1 matched account")).toBeTruthy();
  expect(screen.getByText(/Some account matches could not be verified/)).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(3);
});

const express = (id: number, provider_name: string): AccountInfo => ({
  ...accounts[0], id, name: `Desk ${id}`, provider_name, provider_data_stale: false, can_trade: true,
});
const first = express(10, "EXPRESS-V2-CT-DLL-192577-38052525");
const second = express(11, "XFA-V2-CT-11");
const standard = express(12, "EXPRESS-V2-ST-12");
function day(date: string, net_pnl: number): AccountPnlCalendarDay {
  return { date, trade_count: 1, net_pnl, gross_pnl: net_pnl + 1, fees: 1 };
}

it("renders nothing for counts alone and requires an Express provider name with a distinct CT tag", () => {
  const calendar = vi.spyOn(accountsApi, "getPnlCalendar");
  for (const account of [standard, express(13, "EXPRESS-ACTIVE-CT2"), express(14, "50KTC-CT-14"),
    { ...standard, name: first.provider_name }, { ...first, trade_data_source: "csv_import" as const }]) {
    const view = render(<AccountProgressPanel {...props} account={account} singleTrade={null} />);
    expect(view.container.childElementCount).toBe(0);
    view.unmount();
  }
  expect(calendar).not.toHaveBeenCalled();
});

it("loads only the selected CT account's consistency stats and uses its own payout day when switching", async () => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-09T20:00Z") });
  const days = [day("2026-12-04", 400), day("2026-12-07", 300), day("2026-12-08", 200), day("2026-12-09", 100)];
  const calendar = vi.spyOn(accountsApi, "getPnlCalendar").mockImplementation(async id => id === first.id ? days : [days[3]]);
  const roster = [standard, second, first, { ...second, id: 19, is_archived: true }, accounts[0]];
  const panel = <AccountProgressPanel {...props} account={first} accounts={roster} singleTrade={null} />;
  const view = render(panel);
  const a = within(screen.getByRole("rowheader", { name: /Desk 10/ }).closest("tr")!);
  expect(screen.getAllByRole("rowheader")).toHaveLength(1);
  expect(await a.findByText("40.00%")).toBeTruthy();
  expect(a.getByText("+$1,000")).toBeTruthy();
  expect(a.getByText("+1 pending")).toBeTruthy();
  expect(a.getByText("Pending")).toBeTruthy();
  expect(screen.queryByText("Max request")).toBeNull();
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(screen.getByRole("columnheader", { name: "Session net range" })).toBeTruthy();
  expect(screen.queryByRole("columnheader", { name: /Max session net|Additional net needed/ })).toBeNull();
  expect(a.getByRole("cell", { name: "$100.01 to $599.99" })).toBeTruthy();
  expect(calendar.mock.calls).toEqual([[first.id, { all_time: true }]]);

  expect(view.container.querySelector("details, input[type=date]")).toBeNull();
  expect(screen.queryByText("All recorded days")).toBeNull();
  const key = getScopedStorageKey(`topsignal.xfa.lastPayoutDay.${first.id}`);
  act(() => {
    localStorage.setItem(key, "2026-12-07");
    window.dispatchEvent(new StorageEvent("storage", { key }));
  });
  expect(a.getByText("+$300")).toBeTruthy();
  expect(a.getByText("66.67%")).toBeTruthy();
  expect(a.getByText("1 more trading day needed")).toBeTruthy();
  expect(screen.queryByText("Max request")).toBeNull();
  expect(a.getByText("Needs more trading days")).toBeTruthy();
  view.rerender(<AccountProgressPanel {...props} account={second} accounts={roster} singleTrade={null} />);
  const b = within(screen.getByRole("rowheader", { name: "Desk 11" }).closest("tr")!);
  expect(screen.getAllByRole("rowheader")).toHaveLength(1);
  expect(screen.queryByText("66.67%")).toBeNull();
  expect(await b.findByText("100.00%")).toBeTruthy();
  expect(b.getByText("2 more trading days needed")).toBeTruthy();
  expect(b.getByText("Needs more trading days")).toBeTruthy();
  expect(calendar.mock.calls).toEqual([[first.id, { all_time: true }], [second.id, { all_time: true }]]);
  view.rerender(panel);
  expect(await screen.findByText("66.67%")).toBeTruthy();
});

it("keeps all three payout amounts in the account row with seven locked days and a 32.17% best day", async () => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-15T22:45:00Z") });
  const days = ["07", "08", "09", "11", "14"].map(d => day(`2026-12-${d}`, 300));
  days.push(day("2026-12-10", 823.06), day("2026-12-15", 235.36));
  vi.spyOn(accountsApi, "getPnlCalendar").mockResolvedValue(days);
  const account = { ...first, name: first.provider_name, balance: 2554.92 };
  const view = render(<AccountProgressPanel {...props} account={account} singleTrade={null} />);
  expect(screen.getByRole("columnheader", { name: "Payout eligibility" })).toBeTruthy();
  expect(await screen.findByText("Likely eligible")).toBeTruthy();
  expect(screen.getByText("32.17%")).toBeTruthy();
  expect(screen.getByText("-$500.76 to $1,705.61")).toBeTruthy();
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(screen.getAllByRole("columnheader").slice(-3).map(cell => cell.textContent))
    .toEqual(["Max request", "You keep (90%)", "Topstep (10%)"]);
  const row = screen.getByRole("rowheader", { name: account.name }).closest("tr")!;
  expect(within(row).getAllByRole("cell").slice(-3).map(cell => cell.textContent))
    .toEqual(["$1,277.46", "$1,149.71", "$127.75"]);
  expect(screen.getByText(/Payout estimates exclude fees/)).toBeTruthy();
  view.rerender(<AccountProgressPanel {...props} account={{ ...account, provider_data_stale: true }} singleTrade={null} />);
  expect(screen.queryByText("$1,149.71")).toBeNull();
  expect(screen.queryByText("Max request")).toBeNull();
  expect(screen.getByText("Refresh account balance")).toBeTruthy();
});

it("uses the selected account's saved cap only when half its balance exceeds $3,000", async () => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-15T22:45:00Z") });
  vi.spyOn(accountsApi, "getPnlCalendar").mockResolvedValue(["07", "08", "09"].map(d => day(`2026-12-${d}`, 300)));
  const panel = (account: AccountInfo) =>
    <AccountProgressPanel {...props} account={{ ...account, balance: 10000 }} singleTrade={null} />;
  const view = render(panel(first));
  const cap = await screen.findByRole("combobox", { name: "Topstep payout cap" });
  expect(screen.queryByText("Max request")).toBeNull();
  fireEvent.change(cap, { target: { value: "4000" } });
  const row = within(cap.closest("tr")!);
  expect(row.getByRole("cell", { name: "$3,600.00" })).toBeTruthy();
  expect(row.getByRole("cell", { name: "$400.00" })).toBeTruthy();
  view.rerender(panel(second));
  expect(await screen.findByRole("combobox", { name: "Topstep payout cap" })).toBeTruthy();
  expect(screen.queryByText("$3,600.00")).toBeNull();
  view.rerender(panel(first));
  expect(await screen.findByText("$3,600.00")).toBeTruthy();
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "" } });
  expect(screen.queryByText("Max request")).toBeNull();
});

it("locks the third day at 4:10 ET and updates payout eligibility at 5 ET without a reload", async () => {
  vi.useFakeTimers({ now: new Date("2026-07-15T20:09:59.999Z") });
  vi.spyOn(accountsApi, "getPnlCalendar").mockResolvedValue([
    day("2026-07-13", 100), day("2026-07-14", 100), day("2026-07-15", 100),
  ]);
  await act(async () => { render(<AccountProgressPanel {...props} account={first} singleTrade={null} />); });
  expect(screen.getByText("Pending")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(screen.getByRole("cell", { name: "3" })).toBeTruthy();
  expect(screen.getByText("Topstep locks today at 5 p.m. ET")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(50 * 60_000 - 1); });
  expect(screen.getByText("Pending")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(screen.getByText("Likely eligible")).toBeTruthy();
});

it("locks the pending XFA day and updates the range at 4:10 p.m. ET in an open tab", async () => {
  vi.useFakeTimers({ now: new Date("2026-12-15T21:09:59.999Z") });
  const days = ["07", "08", "09", "10", "11", "14", "15", "16"].map(d => day(`2026-12-${d}`, 100));
  vi.spyOn(accountsApi, "getPnlCalendar").mockResolvedValue(days);
  await act(async () => { render(<AccountProgressPanel {...props} account={first} singleTrade={null} />); });
  expect(screen.getByRole("cell", { name: /^6\s*\+1 pending$/ })).toBeTruthy();
  expect(screen.getByText("-$349.99 to $399.99")).toBeTruthy();
  expect(screen.getByText("Likely eligible")).toBeTruthy();

  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(screen.getByRole("cell", { name: "7" })).toBeTruthy();
  expect(screen.queryByText("+1 pending")).toBeNull();
  expect(screen.getByText("-$449.99 to $466.66")).toBeTruthy();

  await act(async () => { await vi.advanceTimersByTimeAsync(50 * 60_000); });
  expect(screen.getByRole("cell", { name: "7" })).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(60 * 60_000); });
  expect(screen.getByRole("cell", { name: /^7\s*\+1 pending$/ })).toBeTruthy();
});

it("shows today's XFA day as locked when opened after the cutoff during daylight saving time", async () => {
  vi.useFakeTimers({ now: new Date("2026-07-14T20:15:00Z") });
  vi.spyOn(accountsApi, "getPnlCalendar").mockResolvedValue([day("2026-07-14", 100)]);
  await act(async () => { render(<AccountProgressPanel {...props} account={first} singleTrade={null} />); });
  expect(screen.getByRole("cell", { name: "1" })).toBeTruthy();
  expect(screen.queryByText("+1 pending")).toBeNull();
});

it("shows one strict net range and distinguishes a result just below 40% from an exact 40%", async () => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-09T20:00Z") });
  const days = [day("2026-12-04", 820.06), day("2026-12-07", 500), day("2026-12-08", 405.12), day("2026-12-09", 324.98)];
  vi.spyOn(accountsApi, "getPnlCalendar").mockResolvedValue(days);
  render(<AccountProgressPanel {...props} account={first} accounts={[first]} singleTrade={null} />);
  expect(await screen.findByRole("cell", { name: "$324.98 to $1,150.11" })).toBeTruthy();
  expect(screen.getByRole("cell", { name: "<40%" })).toBeTruthy();
});

it("shows an unavailable calendar per account and discards a response after switching accounts", async () => {
  let finish!: (days: AccountPnlCalendarDay[]) => void;
  vi.spyOn(accountsApi, "getPnlCalendar").mockImplementation(id => id === first.id
    ? new Promise(resolve => { finish = resolve; }) : Promise.reject(new Error("unavailable")));
  const view = render(<AccountProgressPanel {...props} account={first} accounts={[first]} singleTrade={null} />);
  view.rerender(<AccountProgressPanel {...props} account={second} accounts={[second]} singleTrade={null} />);
  expect(await screen.findByText("Trade history unavailable.")).toBeTruthy();
  await act(async () => finish([day("2026-12-07", 999)]));
  expect(screen.queryByText("+$999")).toBeNull();
});

it("counts today's trade and updates the next session range as soon as the selected XFA locks out", async () => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-22T15:00Z") });
  const days = ["07", "08", "09", "10", "11", "14", "15", "16", "17"].map(d => day(`2026-12-${d}`, 150));
  days.push(day("2026-12-18", 149.60), day("2026-12-21", 1299.18), day("2026-12-22", -559.85));
  vi.spyOn(accountsApi, "getPnlCalendar").mockResolvedValue(days);
  const locked = { ...first, account_state: "LOCKED_OUT" as const, can_trade: false };
  const panel = (account: AccountInfo) =>
    <AccountProgressPanel {...props} account={account} accounts={[account, second]} singleTrade={null} />;
  const view = render(panel(first));
  expect(await screen.findByText("+1 pending")).toBeTruthy();
  expect(screen.getByText("$449.18 to $1,865.85")).toBeTruthy();

  view.rerender(panel(locked));
  expect(screen.queryByText("+1 pending")).toBeNull();
  expect(screen.getByRole("cell", { name: "12" })).toBeTruthy();
  expect(screen.getByText("$1,009.03 to $1,492.61")).toBeTruthy();
  expect(screen.getByText("Best day exceeds 40%")).toBeTruthy();

  view.rerender(panel({ ...locked, provider_data_stale: true }));
  expect(screen.getByText("+1 pending")).toBeTruthy();
  view.rerender(panel(first));
  expect(screen.getByText("+1 pending")).toBeTruthy();
});

it("does not add an untraded day or advance the payout cutoff on XFA lockout", async () => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-09T15:00Z") });
  const prior = [day("2026-12-07", 100), day("2026-12-08", 100)];
  vi.spyOn(accountsApi, "getPnlCalendar").mockResolvedValueOnce(prior).mockResolvedValueOnce([...prior, day("2026-12-09", 100)]);
  const account = { ...first, account_state: "LOCKED_OUT" as const, can_trade: false };
  const view = render(<AccountProgressPanel {...props} account={account} singleTrade={null} />);
  expect(await screen.findByRole("cell", { name: "2" })).toBeTruthy();
  view.rerender(<AccountProgressPanel {...props} account={account} singleTrade={null} reloadVersion={1} />);
  expect(await screen.findByRole("cell", { name: "3" })).toBeTruthy();
  expect(screen.getByText("Topstep locks today at 5 p.m. ET")).toBeTruthy();
});
