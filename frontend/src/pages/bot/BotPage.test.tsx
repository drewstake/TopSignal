// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { botsApi } from "../../lib/api";
import type { ManualOrderState } from "../../lib/manualOrderTypes";
import type { AccountEmergencyFlattenResult, BotActivity, BotConfig } from "../../lib/types";
import { BotPage } from "./BotPage";
import { decisionIsStale } from "./topBotPresentation";

const context = vi.hoisted(() => ({
  accounts: [{ id: 1, trade_data_source: "projectx" }, { id: 2, trade_data_source: "projectx" }],
  accountsLoading: false, accountsError: null, selectedAccountId: 1, visible: true,
}));
vi.mock("react-router-dom", async importOriginal => ({ ...await importOriginal<typeof import("react-router-dom")>(), useOutletContext: () => context }));
vi.mock("../../lib/demoMode", () => ({ useDemoMode: () => ({ enabled: false }) }));
vi.mock("./usePageVisibility", () => ({ usePageVisibility: () => context.visible }));

vi.mock("./BotSignalChart", () => ({ BotSignalChart: ({ monitorDecision }: { monitorDecision?: BotActivity["decisions"][number] | null }) =>
  <div data-decision-id={monitorDecision?.id}>Chart</div> }));
vi.mock("./ProjectXSignalChart", () => ({ ProjectXSignalChart: () => <div>Market chart</div> }));
vi.mock("./OrderBookPanel", () => ({ OrderBookPanel: () => <div>Order book</div> }));
vi.mock("./LiquidityHeatmapPanel", () => ({ LiquidityHeatmapPanel: () => <div>Liquidity heatmap</div> }));
vi.mock("./SessionOrderFlowPanel", () => ({ SessionOrderFlowPanel: () => <div>Session order flow</div> }));
vi.mock("./TopBotBiasStrip", () => ({ TopBotBiasStrip: () => <div>Biases</div> }));
vi.mock("./TopBotTradeRecorder", () => ({ TopBotTradeRecorder: ({ accountId }: { accountId: number }) => <div>Trade recorder for {accountId}</div> }));
vi.mock("./history/BotLiquidityHistory", () => ({
  HistoryView: ({ accountId }: { accountId: number }) => <div>Liquidity history for {accountId}</div>,
}));

vi.mock("./BotLogsPanel", () => ({ BotLogsPanel: ({ accountId }: { accountId: number | null }) => <div>Logs for {accountId}</div> }));

const bot = { id: 10, account_id: 1, enabled: true, strategy_type: "topbot_adaptive" } as BotConfig;
const activity = { config: bot, decisions: [], order_attempts: [], risk_events: [], runs: [{ id: 1, account_id: 1, bot_config_id: 10, status: "running", started_at: "2026-10-31T10:00:00Z", dry_run: true, stopped_at: null, stop_reason: null, last_heartbeat_at: null }] } as BotActivity;
const flat: ManualOrderState = { account_id: 1, positions: [], orders: [], recent_attempts: [], max_stop_risk: 250,
  contract: { id: "CON.F.US.MNQ.Z26", name: "MNQZ6", tick_size: .25, tick_value: .5 } };

beforeEach(() => {
  context.selectedAccountId = 1;
  context.visible = true;
  vi.spyOn(botsApi, "getManualOrderState").mockResolvedValue(flat);
  vi.spyOn(botsApi, "getTopBotStatistics").mockResolvedValue({ scope: "This account", items: [], closed_trades: 0,
    wins: 0, losses: 0, net_pnl_usd: 0, winner_hold_mean_seconds: null, winner_hold_median_seconds: null,
    loser_hold_mean_seconds: null, loser_hold_median_seconds: null });
  vi.spyOn(botsApi, "listConfigsWithCacheScope").mockResolvedValue({ configs: { items: [bot], total: 1 }, cacheScope: "test" });
  vi.spyOn(botsApi, "getActivity").mockResolvedValue(activity);
  vi.spyOn(botsApi, "getRuntimeStatus").mockResolvedValue({ ready: true, provider_status: "healthy", counts: {}, state: "running", checks: {
    worker_enabled: true, worker_task_healthy: true, lease_healthy: true,
  }, start_admission: { live: { allowed: true, reason: null, message: null }, dry_run: { allowed: true, reason: null, message: null } } });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const botStatus = () => within(screen.getByRole("banner")).getByRole("status");

it.each(["success", "residual", "timeout", "mismatch"])("confirms account-wide emergency action once (%s)", async scenario => {
  let finish!: (value: AccountEmergencyFlattenResult) => void;
  let fail!: (error: Error) => void;
  const pending = new Promise<AccountEmergencyFlattenResult>((resolve, reject) => { finish = resolve; fail = reject; });
  const flatten = vi.spyOn(botsApi, "emergencyFlattenAccount").mockReturnValue(pending);
  const view = render(<MemoryRouter><BotPage /></MemoryRouter>);
  await screen.findByText("Stop new entries");
  fireEvent.click(screen.getByText("Emergency flatten"));
  expect(screen.getByText(/including manual trades/)).toBeTruthy();
  const submit = screen.getByRole<HTMLButtonElement>("button", { name: "Flatten account 1" });
  const confirm = screen.getByRole("textbox", { name: /Type FLATTEN 1/ });
  fireEvent.change(confirm, { target: { value: "FLATTEN 2" } });
  expect(submit.disabled).toBe(true);
  expect(flatten).not.toHaveBeenCalled();
  fireEvent.change(confirm, { target: { value: "FLATTEN 1" } });
  fireEvent.click(submit);
  fireEvent.click(submit);
  expect(flatten).toHaveBeenCalledTimes(1);
  expect(flatten).toHaveBeenCalledWith(1, true);
  expect(screen.getByText(/Waiting for broker verification/)).toBeTruthy();
  const success = scenario !== "residual";
  await act(async () => {
    if (scenario === "timeout") fail(new Error("lost"));
    else finish({ account_id: scenario === "mismatch" ? 2 : 1, audit_id: 71, confirmed_flat: success,
      status: success ? "confirmed_account_flat" : "unconfirmed", risk_block: null, disabled_bot_config_ids: [],
      stopped_bot_run_ids: [], audit: { scope: "entire_account", confirmed_flat: success, state_verified: true,
        remaining_order_ids: [], positions_after_close: success ? {} : { MNQ: 1 }, protection_unverified: ["MNQ"] } });
  });
  if (scenario === "success") expect(screen.getByText(/Verified flat at.*Audit #71/)).toBeTruthy();
  else expect(screen.getByText(/Flatness unconfirmed/)).toBeTruthy();
  if (scenario === "residual") expect(screen.getByText(/Protection unverified on MNQ/)).toBeTruthy();
  context.selectedAccountId = 2;
  view.rerender(<MemoryRouter><BotPage /></MemoryRouter>);
  expect(screen.queryByText(/Audit #71|Flatness unconfirmed/)).toBeNull();
});

it("clears emergency confirmation on an account change and hides it without a ProjectX account", () => {
  const view = render(<MemoryRouter><BotPage /></MemoryRouter>);
  fireEvent.click(screen.getByText("Emergency flatten"));
  fireEvent.change(screen.getByRole("textbox", { name: /Type FLATTEN 1/ }), { target: { value: "FLATTEN 1" } });
  context.selectedAccountId = 2;
  view.rerender(<MemoryRouter><BotPage /></MemoryRouter>);
  expect(screen.queryByText("Flatten account 1")).toBeNull();
  context.selectedAccountId = 3;
  view.rerender(<MemoryRouter><BotPage /></MemoryRouter>);
  expect(screen.queryByText("Emergency flatten")).toBeNull();
});

it.each(["current", "legacy", "bot"])("labels the wall bot loss basis (%s)", async source => {
  const config = { ...bot, strategy_params: { revision: "qqq_wall_reclaim_v2" } };
  vi.mocked(botsApi.listConfigsWithCacheScope).mockResolvedValue({ configs: { items: [config], total: 1 }, cacheScope: "test" });
  const at = new Date().toISOString();
  vi.mocked(botsApi.getActivity).mockResolvedValue({ ...activity, config, profit_guard: {
    available: true, pnl: -682.20, observed_at: at, loss_config_id: config.id, loss_pnl: 0,
    trigger: source === "current" ? null : "daily_loss_limit_reached",
    trigger_loss_config_id: source === "bot" ? config.id : null,
  } });
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  const text = source === "current" ? /TopBot daily P&L \+\$0.00.*Loss limit \$500/
    : source === "bot" ? /TopBot daily loss stop triggered/ : /Account daily loss stop triggered/;
  expect(await within(screen.getByRole("banner")).findByText(text)).toBeTruthy();
});

it("ages a depth evaluation from its own recorded time, including candle-less HOLDs", () => {
  const created = "2026-12-02T00:10:26Z";
  const decision: BotActivity["decisions"][number] = {
    id: 51, bot_config_id: 10, bot_run_id: 1, account_id: 1, contract_id: "contract", symbol: null,
    decision_type: "signal", action: "HOLD", reason: "Waiting for imbalance", price: null, quantity: null,
    created_at: created, candle_timestamp: null, raw_payload: { depth_entry: {} },
  };
  const scoped = { ...activity, config: { ...bot, timeframe_unit: "minute" as const, timeframe_unit_number: 5 } };
  expect(decisionIsStale(decision, scoped, Date.parse(created) + 30_000)).toBe(false);
  expect(decisionIsStale(decision, scoped, Date.parse(created) + 1_200_000)).toBe(true);
  expect(decisionIsStale({ ...decision, raw_payload: {} }, scoped, Date.parse(created))).toBe(true);
});

it.each(["running", "stopped"] as const)("passes the latest run's decision to the chart only while running (%s)", async status => {
  const at = new Date().toISOString();
  const config = { ...bot, enabled: status === "running", timeframe_unit: "minute" as const, timeframe_unit_number: 5 };
  const buy = { id: 51, bot_config_id: bot.id, bot_run_id: 1, account_id: 1, contract_id: "MNQ", symbol: "MNQ",
    decision_type: "signal", action: "BUY" as const, price: 100, quantity: 1, reason: "Depth entry",
    candle_timestamp: at, created_at: at, raw_payload: { depth_entry: {} } };
  vi.mocked(botsApi.getActivity).mockResolvedValue({ ...activity, config, runs: [{ ...activity.runs[0], status }],
    decisions: [{ ...buy, bot_run_id: 0, id: 52 }, buy] });
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  const chart = await screen.findByText("Chart");
  expect(chart.getAttribute("data-decision-id")).toBe(status === "running" ? "51" : null);
});

it("explains the open-position pause and keeps yesterday's risk event in history", async () => {
  const old = "2026-11-30T01:31:04Z";
  const active = { ...activity, runs: [{ ...activity.runs[0], dry_run: false }],
    decisions: [{ id: 51, bot_config_id: 10, account_id: 1, bot_run_id: 1, action: "SELL",
      reason: "Depth entry", created_at: old, candle_timestamp: null }] as BotActivity["decisions"],
    risk_events: [{ id: 30, bot_config_id: 10, account_id: 1, bot_run_id: 1, severity: "critical",
      code: "recent_live_submission_settling", created_at: old, message: "Historical settlement warning" }],
    profit_guard: { available: true, observed_at: new Date().toISOString(), has_open_position: true },
  } as BotActivity;
  vi.mocked(botsApi.getActivity).mockResolvedValue(active);
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  const banner = within(screen.getByRole("banner"));
  expect(await banner.findByText(/Entry evaluations paused while/)).toBeTruthy();
  expect(banner.queryByText(/overdue|Historical settlement warning/)).toBeNull();
  expect(screen.getByText("Risk event history")).toBeTruthy();
  expect(banner.getByRole("button", { name: "Stop new entries" })).toBeTruthy();
});

it.each([true, false])("distinguishes scheduled waiting from a verified Practice session (%s)", async verified => {
  const end = "2026-12-29T19:30:00Z";
  vi.mocked(botsApi.getActivity).mockResolvedValue({
    ...activity, runs: [{ ...activity.runs[0], dry_run: false }],
    practice_review: { approved: true, expires_at: end, session_verified: verified,
      session_ends: [end], provider_name: "PRAC-V2-123-456", version: "a".repeat(32) },
    decisions: [{ id: 51, bot_config_id: 10, account_id: 1, bot_run_id: 1, action: "HOLD",
      reason: "Prior session", created_at: "2026-01-01T12:00:00Z", candle_timestamp: null }] as BotActivity["decisions"],
  });
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botStatus().textContent).toBe(verified ? "Practice session verified" : "Practice scheduled"));
  if (!verified) expect(screen.queryByText(/Decision update overdue/)).toBeNull();
  expect(stopButton().disabled).toBe(false);
});

it("shows green only for a confirmed running bot and healthy worker", async () => {
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  expect(screen.getByRole("heading", { name: "TopBot" })).not.toBeNull();
  expect(screen.queryByText("Trade recorder for 1")).toBeNull();
  expect(screen.queryByRole("region", { name: "Recording and research status" })).toBeNull();
  expect(screen.queryByRole("heading", { name: "Recorded live signal replay" })).toBeNull();
  await waitFor(() => expect(botStatus().title).toBe("Dry Run active"));
  expect(botStatus().querySelector(".bg-emerald-400")).not.toBeNull();
  expect(screen.queryByText("Liquidity history for 1")).toBeNull();
  expect(screen.queryByText("Liquidity heatmap")).toBeNull();
});

it("shows red when there is no configured TopBot", async () => {
  vi.mocked(botsApi.listConfigsWithCacheScope).mockResolvedValue({ configs: { items: [], total: 0 }, cacheScope: "test" });
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botStatus().title).toContain("Inactive"));
  expect(botStatus().querySelector(".bg-red-400")).not.toBeNull();
  expect(botsApi.getActivity).not.toHaveBeenCalled();
});

it("keeps a reset strategy inactive even if an old running record remains", async () => {
  const resetBot = { ...bot, strategy_params: { revision: "custom_unconfigured" } };
  vi.mocked(botsApi.listConfigsWithCacheScope).mockResolvedValue({ configs: { items: [resetBot], total: 1 }, cacheScope: "test" });
  vi.mocked(botsApi.getActivity).mockResolvedValue({ ...activity, config: resetBot });
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botStatus().title).toBe("Inactive · strategy not configured"));
  expect(screen.getByText("Waiting for entry, exit and risk rules.")).toBeTruthy();
  expect(screen.getByText("Chart")).not.toBeNull();
  for (const name of ["Order flow", "Strategy settings", "Evaluation history"]) {
    expect(screen.getByRole("region", { name }).closest("details")).toBeNull();
  }
  expect(await screen.findByText("Order book")).toBeTruthy();
  expect(botsApi.getRuntimeStatus).not.toHaveBeenCalled();
});

it("shows yellow if a running record cannot be confirmed by the worker", async () => {
  vi.mocked(botsApi.getRuntimeStatus).mockResolvedValue({ ready: false, provider_status: "unknown", counts: {}, state: "stopped", checks: {} });
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botStatus().title).toContain("worker needs attention"));
  expect(botStatus().querySelector(".bg-amber-400")).not.toBeNull();
});

it("shows yellow when the status request fails", async () => {
  vi.mocked(botsApi.listConfigsWithCacheScope).mockRejectedValue(new Error("Offline"));
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botStatus().title).toBe("Bot status unavailable"));
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Start practice bot" }).disabled).toBe(true);
});

const startButton = () => screen.getByRole<HTMLButtonElement>("button", { name: "Start practice bot" });
const stopButton = () => screen.getByRole<HTMLButtonElement>("button", { name: "Stop new entries" });

it("identifies other open positions and clears the old position when the tab resumes", async () => {
  const config = { ...bot, contract_id: "CON.F.US.MNQ.Z26" };
  vi.mocked(botsApi.getActivity).mockResolvedValue({ ...activity, config });
  vi.mocked(botsApi.getManualOrderState).mockResolvedValueOnce({ ...flat,
    positions: [{ id: "p1", contract_id: "CON.F.US.MNQ.H27", type: 1, size: 1, average_price: 20000 }] })
    .mockReturnValue(new Promise(() => {}));
  const view = render(<MemoryRouter><BotPage /></MemoryRouter>);
  await screen.findByText("1 open position on other contracts");
  expect(within(screen.getByLabelText("Account position")).getByText("Flat")).toBeTruthy();
  context.visible = false;
  view.rerender(<MemoryRouter><BotPage /></MemoryRouter>);
  context.visible = true;
  view.rerender(<MemoryRouter><BotPage /></MemoryRouter>);
  const checking = within(screen.getByLabelText("Account position"));
  expect(checking.getByText("Checking…")).toBeTruthy();
  expect(checking.queryByText("Flat")).toBeNull();
  expect(checking.queryByText(/open position/)).toBeNull();
});

it("requires fresh admission after opening the tab and after returning to it", async () => {
  vi.mocked(botsApi.listConfigsWithCacheScope).mockResolvedValue({ configs: { items: [], total: 0 }, cacheScope: "test" });
  const view = render(<MemoryRouter><BotPage /></MemoryRouter>);
  expect(startButton().disabled).toBe(true);
  await waitFor(() => expect(startButton().disabled).toBe(false));
  context.visible = false;
  view.rerender(<MemoryRouter><BotPage /></MemoryRouter>);
  vi.mocked(botsApi.getRuntimeStatus).mockResolvedValue({ ready: true, state: "running", provider_status: "ok",
    counts: {}, checks: {}, start_admission: { dry_run: { allowed: true, reason: null, message: null },
      live: { allowed: false, reason: "blocked", message: "Practice execution blocked." } } });
  context.visible = true;
  view.rerender(<MemoryRouter><BotPage /></MemoryRouter>);
  expect(startButton().disabled).toBe(true);
  expect(await screen.findByText("Practice execution blocked.")).toBeTruthy();
  expect(startButton().disabled).toBe(true);
});

it("uses the same stopped configuration as Start and offers Stop immediately after confirmed arming", async () => {
  const stopped = { ...bot, enabled: false };
  const configs = vi.mocked(botsApi.listConfigsWithCacheScope).mockResolvedValueOnce({
    configs: { items: [{ ...stopped, id: 11 }, stopped], total: 2 }, cacheScope: "test",
  }).mockReturnValue(new Promise(() => {}));
  vi.mocked(botsApi.getActivity).mockResolvedValue({ ...activity, config: stopped, runs: [] });
  const start = vi.spyOn(botsApi, "startTopBot").mockResolvedValue({
    config: bot, run: { ...activity.runs[0], dry_run: false },
  } as Awaited<ReturnType<typeof botsApi.startTopBot>>);
  const stop = vi.spyOn(botsApi, "stop").mockResolvedValue({ ...activity.runs[0], status: "stopped" });
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(startButton().disabled).toBe(false));
  expect(botsApi.getActivity).toHaveBeenCalledWith(bot.id, 20, expect.anything());
  // Flush the resolved Start and its passive monitor effect together. The DOM
  // can show Stop before that effect starts the follow-up configuration read.
  // Keep the read unresolved so it cannot be what makes Stop available.
  await act(async () => { fireEvent.click(startButton()); });
  expect(stopButton().disabled).toBe(false);
  expect(start).toHaveBeenCalledTimes(1);
  expect(configs).toHaveBeenCalledTimes(2);
  expect(configs.mock.calls[1][0]).toBe(bot.account_id);
  expect(configs.mock.calls[1][1]?.signal?.aborted).toBe(false);
  fireEvent.click(stopButton());
  await waitFor(() => expect(configs).toHaveBeenCalledTimes(3));
  expect(stop).toHaveBeenCalledWith(bot.id);
  expect(startButton().disabled).toBe(true);
  expect(configs.mock.calls[1][1]?.signal?.aborted).toBe(true);
});

it("keeps Stop available for an enabled bot even when its activity cannot load", async () => {
  vi.mocked(botsApi.getActivity).mockRejectedValue(new Error("Timeout"));
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botStatus().title).toBe("Bot status unavailable"));
  expect(stopButton().disabled).toBe(false);
});

it.each([true, false])("offers Stop when the enabled flag (%s) and running row disagree", async enabled => {
  const config = { ...bot, enabled };
  vi.mocked(botsApi.getActivity).mockResolvedValue({ ...activity, config,
    runs: [{ ...activity.runs[0], status: enabled ? "stopped" : "running" }] });
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botStatus().title).toBe("Run state needs review"));
  expect(stopButton().disabled).toBe(false);
});

it("withholds green and keeps Stop available when worker checks pass but readiness fails", async () => {
  vi.mocked(botsApi.getRuntimeStatus).mockResolvedValue({ ready: false, state: "running", provider_status: "error",
    counts: {}, checks: { worker_enabled: true, worker_task_healthy: true, lease_healthy: true, provider_healthy: false } });
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botStatus().title).toContain("worker needs attention"));
  expect(stopButton().disabled).toBe(false);
});

it("rechecks an ambiguous practice start without repeating the request", async () => {
  const list = vi.mocked(botsApi.listConfigsWithCacheScope)
    .mockResolvedValueOnce({ configs: { items: [], total: 0 }, cacheScope: "test" })
    .mockRejectedValue(new Error("Offline"));
  const start = vi.spyOn(botsApi, "startTopBot").mockRejectedValue(new Error("Lost response"));
  render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(startButton().disabled).toBe(false));
  fireEvent.click(startButton());
  await waitFor(() => expect(botStatus().title).toBe("Bot status unavailable"));
  expect(startButton().disabled).toBe(true);
  expect(start).toHaveBeenCalledTimes(1);
  expect(list).toHaveBeenCalledTimes(2);
});

it("discards a previous account's pending status response", async () => {
  let resolve!: (value: BotActivity) => void;
  vi.mocked(botsApi.getActivity).mockReturnValue(new Promise(done => { resolve = done; }));
  const view = render(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botsApi.getActivity).toHaveBeenCalled());
  const oldSignal = vi.mocked(botsApi.getActivity).mock.calls[0][2]?.signal;
  context.selectedAccountId = context.accounts[1].id;
  view.rerender(<MemoryRouter><BotPage /></MemoryRouter>);
  await waitFor(() => expect(botStatus().title).toContain("Inactive"));
  expect(oldSignal?.aborted).toBe(true);
  // The empty account still asks the worker whether Start is available.
  expect(botsApi.getRuntimeStatus).toHaveBeenCalledTimes(1);
  await act(async () => { resolve(activity); });
  expect(botStatus().title).toContain("Inactive");
  expect(screen.queryByRole("button", { name: "Stop new entries" })).toBeNull();
  expect(botsApi.getRuntimeStatus).toHaveBeenCalledTimes(1);
});

it("opens account-scoped logs inside Bot and returns to the overview", async () => {
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={["/bot?account=1"]}><BotPage /></MemoryRouter>);
  await user.click(screen.getByRole("button", { name: "Logs" }));
  expect(screen.getByText("Logs for 1")).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "TopBot" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Overview" }));
  expect(screen.getByRole("heading", { name: "TopBot" })).toBeTruthy();
  expect(screen.queryByText("Logs for 1")).toBeNull();
});

it("opens a bookmarked logs view with the current account", () => {
  render(<MemoryRouter initialEntries={["/bot?account=1&view=logs"]}><BotPage /></MemoryRouter>);
  expect(screen.getByText("Logs for 1")).toBeTruthy();
  expect(botsApi.listConfigsWithCacheScope).not.toHaveBeenCalled();
});
