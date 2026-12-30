// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { botsApi } from "../../lib/api";
import { BotRunControl, TopBotStrategyPanel, type TopBotStatistics } from "./TopBotStrategyPanel";
import type { BotConfig, BotEvaluation, BotRun } from "../../lib/types";
vi.mock("./usePageVisibility", () => ({ usePageVisibility: () => true }));
const fixedFuture = { exit_mode: "fixed" as const, take_profit_points: 25, initial_stop_points: 25, trail_activation_points: null,
  trail_points: null, persistent: false, fixed_bracket_session: "2026-11-04", bot_enabled: true, source: "Bot configuration" };
const trailingFuture = { ...fixedFuture, exit_mode: "trailing" as const, take_profit_points: null, trail_activation_points: 25, trail_points: 25 };
const stats: TopBotStatistics = { scope: "Account only", items: [], closed_trades: 2, wins: 1, losses: 1,
  net_pnl_usd: 23.56, winner_hold_mean_seconds: 420, winner_hold_median_seconds: 420,
  loser_hold_mean_seconds: 120, loser_hold_median_seconds: 120, account_id: 123,
  exit_settings: { future_entries: fixedFuture, open_trades: [], as_of: "2026-11-04T15:00:00Z" } };
beforeEach(() => {
  vi.spyOn(botsApi, "getTopBotStatistics").mockResolvedValue(stats);
  vi.spyOn(botsApi, "getTopBotAudit").mockResolvedValue({ items: [], next_before: null, storage: "Worker" });
  vi.spyOn(botsApi, "getTopBotComparison").mockReturnValue(new Promise(() => {}));
  vi.spyOn(botsApi, "getTopBotResearchStatus").mockReturnValue(new Promise(() => {}));
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });
it("describes bracket and safety exits for new wall trades", async () => {
  render(<TopBotStrategyPanel accountId={123}
    bot={{ id: 40, strategy_params: { revision: "qqq_wall_reclaim_v2" } } as BotConfig} demoMode={false} />);
  await screen.findByText("$23.56");
  expect(screen.getByText(/until the stop or target fills, unless a risk rule or the session cutoff/)).toBeTruthy();
  expect(screen.queryByText(/120 seconds after the fill/)).toBeNull();
  expect(screen.getByText(/New entries stop 126 seconds before the cutoff/)).toBeTruthy();
  expect(screen.getByText(/Account profit target.*TopBot loss stop.*Only trades opened by this bot/)).toBeTruthy();
});
it("distinguishes the regular entry cutoff from the safety close and an older trade's deadline", async () => {
  vi.mocked(botsApi.getTopBotStatistics).mockResolvedValue({ ...stats, exit_settings: {
    ...stats.exit_settings!,
    future_entries: { ...fixedFuture, trading_start_time: "09:30", trading_end_time: "14:30",
      reviewed_entry_cutoff: "2026-12-28T19:30:00Z",
      protected_position_cutoff: "2026-12-28T21:07:00Z" },
    open_trades: [{ entry_id: 7, exit_mode: "fixed", exit_deadline: "2026-12-28T19:30:00Z" }],
  } });
  render(<TopBotStrategyPanel accountId={123}
    bot={{ id: 39, strategy_params: { revision: "qqq_wall_reclaim_v2" } } as BotConfig} demoMode={false} />);
  expect(await screen.findByText(/2:27:54 PM ET.*verified stop and target.*4:07 PM ET/)).toBeTruthy();
  expect(screen.getByText(/Open entry 7.*Scheduled close 2:30 PM ET/)).toBeTruthy();
  expect(screen.queryByText(/closes any open position it manages at the cutoff/)).toBeNull();
});
it.each([true, false])("shows the server-resolved exit policy for new entries (fixed=%s)", async fixed => {
  vi.mocked(botsApi.getTopBotStatistics).mockResolvedValue({ ...stats, exit_settings: { ...stats.exit_settings!, future_entries: fixed ? fixedFuture : trailingFuture } });
  render(<TopBotStrategyPanel accountId={123}
    bot={{ id: 39, strategy_params: { fixed_bracket_session: "2026-11-04" } } as BotConfig}
    demoMode={false} />);
  expect(screen.getByText(/New entries: checking exit settings/)).toBeTruthy();  // Never a hard-coded guess.
  expect(await screen.findByText(fixed ? /New entries: Fixed stop 25 pts · Take-profit 25 pts · No trailing · Session 2026-11-04 only/ : /New entries: Initial stop 25 pts · Trail 25 pts after \+25/)).toBeTruthy();
  expect(screen.getByText(/Daily profit target \+\$500 · Daily loss stop −\$500/)).toBeTruthy();
  expect(screen.getByText(/Daily loss limit \$500/)).toBeTruthy();
  if (fixed) expect(screen.getByText(/Trailing exits resume for new entries next session/)).toBeTruthy();
  expect(screen.getByText("$23.56")).toBeTruthy();
});
it("keeps exactly one audit poller when the panel re-renders", async () => {
  // Sibling children sharing one React key make React orphan the earlier one on
  // re-render without running its effect cleanup, leaking a 15 s polling loop each time.
  const props = { accountId: 123, bot: null, activity: null, demoMode: false };
  const { rerender } = render(<TopBotStrategyPanel {...props} />);
  await waitFor(() => expect(screen.getByText("$23.56")).toBeTruthy());
  for (let i = 0; i < 5; i += 1) rerender(<TopBotStrategyPanel {...props} />);
  await waitFor(() => expect(screen.getByText(/No audit events recorded yet/)).toBeTruthy());
  expect(screen.getAllByRole("region", { name: "TopBot action audit" })).toHaveLength(1);
  expect(botsApi.getTopBotAudit).toHaveBeenCalledTimes(1);
  expect(botsApi.getTopBotResearchStatus).not.toHaveBeenCalled();
  expect(botsApi.getTopBotComparison).not.toHaveBeenCalled();
});
it("stops all audit polling when a re-rendered panel unmounts", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const props = { accountId: 123, bot: null, activity: null, demoMode: false };
    const { rerender, unmount } = render(<TopBotStrategyPanel {...props} />);
    await waitFor(() => expect(screen.getByText("$23.56")).toBeTruthy());
    for (let i = 0; i < 5; i += 1) rerender(<TopBotStrategyPanel {...props} />);
    await waitFor(() => expect(screen.getAllByText(/No audit events recorded yet/).length).toBeGreaterThan(0));
    const before = vi.mocked(botsApi.getTopBotAudit).mock.calls.length;
    unmount();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(vi.mocked(botsApi.getTopBotAudit).mock.calls.length - before).toBe(0);
  } finally { vi.useRealTimers(); }
});
it("shows the saved entry-limit preference", async () => {
  render(<TopBotStrategyPanel accountId={123} bot={{ id: 39, enabled: true, strategy_params: { daily_entry_limit_enabled: false } } as BotConfig}
    demoMode={false} />);
  expect(screen.getByText(/Daily entry-count limit disabled/)).toBeTruthy();
  await waitFor(() => expect(screen.getByText("$23.56")).toBeTruthy());
});
it("shows persistent fixed exits and keeps an open trade's saved protection separate", async () => {
  vi.mocked(botsApi.getTopBotStatistics).mockResolvedValue({ ...stats, exit_settings: {
    future_entries: { ...fixedFuture, persistent: true, take_profit_points: 40,
      trading_start_time: "00:00", trading_end_time: "14:30" },
    open_trades: [{ entry_id: 188, exit_mode: "fixed", take_profit_points: 25, initial_stop_points: 25, confirmed_stop: 28373, confirmed_target: 28323 }],
    as_of: "2026-11-04T15:00:00Z" } });
  render(<TopBotStrategyPanel accountId={123}
    bot={{ id: 39, strategy_params: { exit_mode: "fixed", fixed_bracket_session: "2026-11-04" } } as BotConfig}
    demoMode={false} />);
  expect(await screen.findByText(/New entries: Fixed stop 25 pts · Take-profit 40 pts · No trailing/)).toBeTruthy();
  expect(screen.getByText(/TopBot trades from 00:00 to 14:30 New York time/)).toBeTruthy();
  expect(screen.getByText(/Open entry 188: saved fixed take-profit 25 \/ stop 25 pts · broker-confirmed stop 28373, target 28323/)).toBeTruthy();
  expect(screen.getByText(/Fixed exits stay selected across sessions and restarts/)).toBeTruthy();
  expect(screen.queryByText(/Trailing exits resume/)).toBeNull();
  expect(screen.queryByText(/Session 2026-11-04 only/)).toBeNull();
});
it("labels blocked and failed attempts truthfully and keeps genuine unresolved submissions distinct", async () => {
  const row = (entry_id: number, attempt_status: string, kind: string, label: string, reason: string | null = null) => ({
    entry_id, side: "BUY", stats_status: "awaiting_fill", attempt_status, display_status: { kind, label, reason } });
  vi.mocked(botsApi.getTopBotStatistics).mockResolvedValue({ ...stats, items: [
    row(1, "blocked", "blocked", "Blocked before submission · no order sent", "Bot execution state changed before provider routing."),
    row(2, "error", "submission_error", "Submission failed · no fill"),
    row(3, "submitted", "awaiting_fill", "Submitted · awaiting fill confirmation")] });
  render(<TopBotStrategyPanel accountId={123} bot={null} demoMode={false} />);
  expect(await screen.findByText(/Blocked before submission · no order sent/)).toBeTruthy();
  expect(screen.getByText(/Bot execution state changed before provider routing/)).toBeTruthy();
  expect(screen.getByText(/Submission failed · no fill/)).toBeTruthy();
  expect(screen.getByText(/Submitted · awaiting fill confirmation/)).toBeTruthy();
  expect(screen.queryByText("Awaiting fill")).toBeNull();
});
it("ignores a statistics response for a different account", async () => {
  vi.mocked(botsApi.getTopBotStatistics).mockResolvedValue({ ...stats, account_id: 999, net_pnl_usd: 777 });
  render(<TopBotStrategyPanel accountId={123} bot={null} demoMode={false} />);
  expect(await screen.findByText(/Statistics unavailable/)).toBeTruthy();
  expect(screen.queryByText("$777.00")).toBeNull();
  expect(screen.queryByText(/No strategy fills/)).toBeNull();
});
it("cancels stuck statistics and rechecks the saved bracket after a settings change", async () => {
  vi.useFakeTimers();
  try {
    const fetch = vi.mocked(botsApi.getTopBotStatistics).mockReturnValueOnce(new Promise(() => {}));
    const bot = { id: 10, updated_at: "2026-12-10T15:00:00Z" } as BotConfig;
    const view = render(<TopBotStrategyPanel bot={bot} accountId={123} demoMode={false} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(fetch.mock.calls[0][1]?.signal?.aborted).toBe(true);
    expect(screen.getByText(/Statistics unavailable/)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(screen.getByText("$23.56")).toBeTruthy();
    fetch.mockResolvedValue({ ...stats, exit_settings: { ...stats.exit_settings!, future_entries: trailingFuture } });
    await act(async () => view.rerender(<TopBotStrategyPanel bot={{ ...bot, updated_at: "2026-12-10T15:01:00Z" }}
      accountId={123} demoMode={false} />));
    expect(fetch).toHaveBeenCalledTimes(3);
    expect(screen.getByText(/New entries: Initial stop/)).toBeTruthy();
  } finally { vi.useRealTimers(); }
});
it("starts broker practice routing for the selected account, not dry run", async () => {
  const start = vi.spyOn(botsApi, "startTopBot").mockResolvedValue({ config: { id: 44, enabled: true, account_id: 123 },
    run: { bot_config_id: 44, account_id: 123, status: "running", dry_run: false } } as BotEvaluation);
  const changed = vi.fn();
  render(<BotRunControl accountId={123} stopId={null} startBlock={null} demoMode={false} onChanged={changed} />);
  fireEvent.click(screen.getByRole("button", { name: "Start practice bot" }));
  await waitFor(() => expect(start).toHaveBeenCalledWith(123, false));
  await waitFor(() => expect(changed).toHaveBeenCalledWith(44));
});
it("stops entries using the exact bot and explains protection remains", async () => {
  const stop = vi.spyOn(botsApi, "stop").mockResolvedValue({ bot_config_id: 44, account_id: 123, status: "blocked" } as BotRun);
  const changed = vi.fn();
  render(<BotRunControl accountId={123} stopId={44} startBlock="Offline" demoMode={false} onChanged={changed} />);
  fireEvent.click(screen.getByRole("button", { name: "Stop new entries" }));
  await waitFor(() => expect(stop).toHaveBeenCalledWith(44));
  expect(screen.getByTitle(/Stopping entries keeps protection/)).toBeTruthy();
  expect(changed).toHaveBeenCalledWith(null);
});
it("lets Stop supersede an in-flight Start after polling confirms the run", async () => {
  let resolve!: (value: BotEvaluation) => void;
  vi.spyOn(botsApi, "startTopBot").mockReturnValue(new Promise(done => { resolve = done; }));
  const run = { bot_config_id: 44, account_id: 123, status: "running", dry_run: false } as BotRun;
  vi.spyOn(botsApi, "stop").mockResolvedValue({ ...run, status: "stopped" });
  const changed = vi.fn();
  const props = { accountId: 123, startBlock: null, demoMode: false, onChanged: changed };
  const view = render(<BotRunControl {...props} stopId={null} />);
  fireEvent.click(screen.getByRole("button", { name: "Start practice bot" }));
  view.rerender(<BotRunControl {...props} stopId={44} />);
  fireEvent.click(screen.getByRole("button", { name: "Stop new entries" }));
  await waitFor(() => expect(changed).toHaveBeenCalledWith(null));
  await act(async () => resolve({ config: { id: 44, enabled: true, account_id: 123 }, run } as BotEvaluation));
  expect(changed).toHaveBeenCalledTimes(1);
});
it("never routes orders or fetches practice stats in demo mode", () => {
  const start = vi.spyOn(botsApi, "startTopBot");
  render(<BotRunControl accountId={123} stopId={null} startBlock={null} demoMode onChanged={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Start practice bot" }));
  expect(start).not.toHaveBeenCalled();
  expect(botsApi.getTopBotStatistics).not.toHaveBeenCalled();
});

const review = { version: "a".repeat(32), provider_name: "PRAC-V2-123-456",
  approved: false, expires_at: "2026-12-28T19:30:00Z" };

it("ignores stale afternoon options and honors an early close", () => {
  const change = vi.spyOn(botsApi, "reviewTopBot").mockReturnValue(new Promise(() => {}));
  const options = { ...review, expires_at: "2026-12-24T18:00:00Z", extended_expires_at: "2026-12-24T21:00:00Z" };
  const view = render(<BotRunControl accountId={123} configId={44} stopId={null} startBlock={null}
    demoMode={false} onChanged={vi.fn()} review={options} />);
  const dialog = view.container.querySelector("dialog")!;
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; };
  fireEvent.click(screen.getByRole("button", { name: "Review practice account" }));
  expect(screen.getByText(/Last entry 12:57:54 PM ET/)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Approve until 1:00 PM ET" })).toBeTruthy();
  expect(screen.queryByText(/Allow afternoon entries/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Approve until 4:00 PM ET" })).toBeNull();
  expect(change).not.toHaveBeenCalled();
});

it("requires all three confirmations and a separate Start after a new account poll", async () => {
  const start = vi.spyOn(botsApi, "startTopBot");
  const change = vi.spyOn(botsApi, "reviewTopBot").mockResolvedValue({
    account_id: 123, config_id: 44, approved: true, expires_at: review.expires_at,
  });
  const props = { accountId: 123, configId: 44, stopId: null, startBlock: null, demoMode: false, onChanged: vi.fn() };
  const view = render(<BotRunControl {...props} review={review} />);
  const dialog = view.container.querySelector("dialog")!;
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; };
  fireEvent.click(screen.getByRole("button", { name: "Review practice account" }));
  expect(screen.getByText(/verified stop and target stays open when entry approval ends/)).toBeTruthy();
  expect(screen.getByText(/safety close at 4:07 PM ET on regular days.*Short sessions close earlier/)).toBeTruthy();
  expect(screen.getByText(/Last entry 2:27:54 PM ET/)).toBeTruthy();
  expect(screen.getByText(/restart clears approval/)).toBeTruthy();
  const approve = screen.getByRole("button", { name: "Approve until 2:30 PM ET" }) as HTMLButtonElement;
  expect(screen.queryByRole("button", { name: "Start practice bot" })).toBeNull();
  const boxes = screen.getAllByRole("checkbox");
  expect(boxes).toHaveLength(3);
  for (const box of boxes) {
    expect(approve.disabled).toBe(true);
    fireEvent.click(box);
  }
  expect(change).not.toHaveBeenCalled();
  fireEvent.click(approve);
  await waitFor(() => expect(props.onChanged).toHaveBeenCalledWith());
  expect(change).toHaveBeenCalledWith(123, { action: "approve", config_id: 44, version: review.version,
    confirmed_practice_owner: true, confirmed_no_copier: true, confirmed_direct_device: true, expires_at: review.expires_at });
  expect(start).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "Start practice bot" })).toBeNull();
  view.rerender(<BotRunControl {...props} review={{ ...review, approved: true, version: "b".repeat(32) }} />);
  expect(screen.getByRole("button", { name: "Start practice bot" })).toBeTruthy();
  change.mockResolvedValue({ account_id: 123, config_id: 44, approved: false, expires_at: null });
  fireEvent.click(screen.getByRole("button", { name: "Revoke approval" }));
  await waitFor(() => expect(props.onChanged).toHaveBeenCalledTimes(2));
  expect(change).toHaveBeenLastCalledWith(123, { action: "revoke", config_id: 44, version: "b".repeat(32) });
  expect(start).not.toHaveBeenCalled();
});

it("keeps Stop available during a review and blocks stale or unavailable approvals", async () => {
  const change = vi.spyOn(botsApi, "reviewTopBot").mockReturnValue(new Promise(() => {}));
  const props = { accountId: 123, configId: 44, stopId: null, startBlock: null, demoMode: false, onChanged: vi.fn() };
  const view = render(<BotRunControl {...props} review={{ ...review, expires_at: null }} />);
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.getByText(/Entries are closed.*still manages protected trades/)).toBeTruthy();
  view.rerender(<BotRunControl {...props} review={review} startBlock="Worker unavailable" />);
  fireEvent.click(screen.getByRole("button", { name: "Review practice account" }));
  expect(change).not.toHaveBeenCalled();
  view.rerender(<BotRunControl {...props} review={{ ...review, approved: true }} />);
  fireEvent.click(screen.getByRole("button", { name: "Revoke approval" }));
  expect(change).toHaveBeenCalledTimes(1);
  view.rerender(<BotRunControl {...props} stopId={44} review={review} />);
  expect((screen.getByRole("button", { name: "Stop new entries" }) as HTMLButtonElement).disabled).toBe(false);
  expect(screen.queryByRole("button", { name: "Review practice account" })).toBeNull();
});

it("requires exact dates and a separate versioned Start for automatic Practice entries", async () => {
  const start = vi.spyOn(botsApi, "startTopBot").mockResolvedValue({ config: { id: 44, enabled: true, account_id: 123 },
    run: { bot_config_id: 44, account_id: 123, status: "running", dry_run: false } } as BotEvaluation);
  const change = vi.spyOn(botsApi, "reviewTopBot").mockResolvedValue({
    account_id: 123, config_id: 44, approved: true, expires_at: review.expires_at,
  });
  const props = { accountId: 123, configId: 44, stopId: null, startBlock: null, demoMode: false, onChanged: vi.fn() };
  const session_ends = ["2026-12-24T18:00:00Z", review.expires_at];
  const view = render(<BotRunControl {...props} resumeAfterDeployment review={{...review, expires_at: null, session_ends}} />);
  const dialog = view.container.querySelector("dialog")!;
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; };
  fireEvent.click(screen.getByRole("button", { name: "Review practice account" }));
  const select = screen.getByRole("combobox", { name: "Entry schedule" });
  expect(screen.getByText(/verified deployment.*remaining approved dates.*unexpected restart/)).toBeTruthy();
  expect((screen.getByRole("button", { name: "Approve dates" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(select, { target: { value: "1" } });
  for (const box of screen.getAllByRole("checkbox")) fireEvent.click(box);
  fireEvent.change(select, { target: { value: "2" } });
  expect(screen.getByText("12:57:54 PM ET")).toBeTruthy();
  expect(screen.getByText("2:27:54 PM ET")).toBeTruthy();
  const approve = screen.getByRole<HTMLButtonElement>("button", { name: "Approve 2 sessions" });
  const boxes = screen.getAllByRole("checkbox");
  expect(boxes).toHaveLength(4);
  for (const box of boxes) {
    expect(approve.disabled).toBe(true);
    fireEvent.click(box);
  }
  fireEvent.click(approve);
  await waitFor(() => expect(props.onChanged).toHaveBeenCalledOnce());
  expect(change).toHaveBeenCalledWith(123, { action: "approve", config_id: 44, version: review.version,
    confirmed_practice_owner: true, confirmed_no_copier: true, confirmed_direct_device: true,
    confirmed_automatic_entries: true, session_ends, expires_at: review.expires_at });
  const approved = { ...review, approved: true, version: "b".repeat(32), session_ends };
  view.rerender(<BotRunControl {...props} review={approved} />);
  expect(start).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Start practice bot" }));
  await waitFor(() => expect(props.onChanged).toHaveBeenCalledWith(44));
  expect(start).toHaveBeenCalledWith(123, false, approved.version);
  view.rerender(<BotRunControl {...props} review={approved} stopId={44} />);
  expect(screen.getByText(/Waiting for a verified session/)).toBeTruthy();
  view.rerender(<BotRunControl {...props} review={{ ...approved, session_verified: true }} stopId={44} />);
  expect(screen.getByText(/Session verified/)).toBeTruthy();
  expect(screen.getByRole<HTMLButtonElement>("button", {name: "Stop new entries"}).disabled).toBe(false);
});
