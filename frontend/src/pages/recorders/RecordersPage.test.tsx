// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { router as appRouter } from "../../app/routes";
import { requestJson, streamProjectXMarketDepth } from "../../lib/api";
import { CaptureHealth } from "./CaptureHealth";

vi.mock("../../lib/appShellApi", () => {
  const accounts = async () => [1, 2].map(id => ({
    id, name: `Account ${id}`, trade_data_source: "projectx", is_main: id === 1, is_visible: true,
  }));
  return { getSelectableAccountsLocalFirst: accounts, getSelectableAccounts: accounts, refreshTrades: vi.fn() };
});
vi.mock("../../lib/api", async original => ({ ...await original<typeof import("../../lib/api")>(), requestJson: vi.fn(),
  streamProjectXMarketDepth: vi.fn(), streamProjectXMarketTrades: () => () => {} }));
vi.mock("../bot/useProjectXChartConnection", () => ({ useProjectXChartConnection: () => ({
  connection: { scope: "owner", market: { contract_id: "CON.F.US.MNQ.Z26", tick_size: 0.25, symbol: "MNQ" } },
}) }));
vi.mock("../bot/BotPage", () => ({ BotPage: () => <h1>TopBot</h1> }));
vi.mock("../scanner/ScannerAlerts", () => ({ ScannerAlerts: () => null }));
vi.mock("../bot/TopBotComparison", () => ({ TopBotComparison: () => <section>Exit comparison</section> }));
vi.mock("../bot/TopBotResearchStatus", () => ({ TopBotResearchStatus: () => <section>Recording and research status</section> }));
vi.mock("../../app/AccountAccess", () => ({ AccountAccess: ({ children }: { children: React.ReactNode }) => children }));
afterEach(() => { cleanup(); vi.resetAllMocks(); window.localStorage.clear(); });

it("separates independent depth health from dated worker losses and cache backup warnings", async () => {
  vi.mocked(requestJson).mockResolvedValue({ as_of: "2026-12-12T14:00:00Z",
    depth_recorder: { state: "recording", rejected_events: 0 }, problems: [
      { code: "worker_evidence_events_dropped", count: 22561, last: { reason: "queue_event_limit",
        received_at: "2026-12-10T16:00:40Z" }, action: "Inspect the capture." },
      { code: "off_device_backup_stale", last_verified_at: "2026-11-04T20:52:13Z", action: "Check the backup." },
    ] });
  render(<CaptureHealth />);
  expect(await screen.findByText("Recording")).toBeTruthy();
  expect(screen.getByText("Independent depth gaps").nextElementSibling?.textContent).toBe("None reported");
  expect(screen.getByText(/Last drop Dec 10.*queue event limit/)).toBeTruthy();
  expect(screen.getByText(/Last verified Nov 4/)).toBeTruthy();
});

it("labels the old contract's last quote separately from study progress after a rollover", async () => {
  vi.mocked(requestJson).mockResolvedValue({ as_of: "2026-12-12T14:00:00Z",
    depth_recorder: { state: "recording" }, independent_studies: [
      { account: 1, contract_id: "CON.F.US.MNQ.Z26", state: "scheduled_closure", last_processed_at: null,
        last_raw_at: "2026-12-11T22:00:00Z", last_raw_source: "sealed_before_roll" },
    ], problems: [{ code: "independent_study_contract_mismatch", action: "The raw recorder is on CON.F.US.MNQ.H27." }] });
  render(<CaptureHealth />);
  expect(await screen.findByText(/Z26.*Last raw event before rollover Dec 11.*Last processed unavailable/)).toBeTruthy();
  expect(screen.getByText(/raw recorder is on CON.F.US.MNQ.H27/)).toBeTruthy();
});

it("shows MNQ coverage for the selected account and recalculates decision windows", async () => {
  Element.prototype.scrollIntoView = vi.fn();
  vi.mocked(requestJson).mockImplementation(async (path, options) => {
    if (path !== "/api/accounts/2/mnq-coverage") return new Promise(() => {});
    const query = options?.query ?? {};
    const day = query.day || "2026-12-03";
    const window = query.section === "windows";
    const reason = query.profile === "worker" ? "Worker inputs saved, continuity unverified" : "No saved observations";
    return { day, account_id: 2, current: false, state: "ready", recent: [{ day: "2026-12-02", status: "Selected windows", eligible: 60, longest: 180 }],
      detail: { day, elapsed: 200, scheduled: 200, complete: true, usable: 180, eligible: 60, longest: 180, window_count: 1,
        status: "Selected windows", as_of: "2026-12-03T17:00:00Z", through: 1796317200, errors: 0, parts: [],
        total: 1, offset: 0, page_size: 20, rows: [{ start: 1796310000, end: 1796310060,
          reason, contract: window ? "CON.F.US.MNQ.Z26" : null }] } };
  });
  const router = createMemoryRouter(appRouter.routes, { initialEntries: ["/recorders?account=2&view=coverage"] });
  render(<RouterProvider router={router} />);
  const view = within(await screen.findByRole("region", { name: "Daily MNQ coverage" }));
  await view.findByText("No saved observations");
  fireEvent.change(view.getByLabelText("Model inputs"), { target: { value: "worker" } });
  await view.findByText("Worker inputs saved, continuity unverified");
  fireEvent.change(view.getByLabelText("Lookback (s)"), { target: { value: "30" } });
  fireEvent.click(view.getByRole("button", { name: "Apply" }));
  await view.findByText("Worker inputs saved, continuity unverified");
  fireEvent.click(view.getByRole("button", { name: "Eligible decision windows" }));
  await view.findByText("CON.F.US.MNQ.Z26");
  fireEvent.click(view.getByRole("button", { name: "2026-12-02" }));
  await view.findByRole("heading", { name: /2026-12-02 · Selected windows/ });
  const calls = vi.mocked(requestJson).mock.calls.filter(([path]) => path.endsWith("/mnq-coverage"));
  expect(calls.at(-1)?.[1]?.query).toMatchObject({ profile: "worker", section: "windows", lookback: 30, horizon: 60, day: "2026-12-02" });
  expect(streamProjectXMarketDepth).not.toHaveBeenCalled();
});

it("builds from coverage, freezes a cutoff and scores a new day with the saved version", async () => {
  const dataset = "a".repeat(64), experiment = "b".repeat(64);
  const dates = ["2026-11-30", "2026-12-01", "2026-12-02"];
  const requests: unknown[] = [];
  const sessions = dates.map(day => ({ day, rows: 10, eligible: 11, excluded: 1, reasons: { missing_best_level_sizes: 1 }, coverage_errors: 0 }));
  const model = { brier: .25, paper: { trades: 1, ticks_per_trade: -2 }, calibration: [{ n: 10, predicted: .51, observed: .5 }] };
  vi.mocked(requestJson).mockImplementation(async (path, options) => {
    if (!path.endsWith("/mnq-research")) return new Promise(() => {});
    if (options?.method === "POST") {
      requests.push(options.body);
      return { id: String(requests.length), state: "running", message: "Verifying", request: options.body };
    }
    const phase = requests.length;
    return { account_id: 2, datasets: phase ? [{ version: dataset, first: dates[0], last: dates[2], rows: 30 }] : [],
      dataset: phase ? { version: dataset, first: dates[0], last: dates[2], rows: 30, eligible: 33, excluded: 3, sessions } : null,
      experiments: phase >= 2 ? [{ version: experiment, train_through: dates[1] }] : [], experiment: phase >= 2 ? experiment : null,
      job: phase ? { id: String(phase), state: "ready", version: phase === 1 ? dataset : experiment, request: requests.at(-1) } : null,
      card: phase >= 2 ? { version: experiment, train_through: dates[1], training: dates.slice(0, 2), training_rows: 20,
        frozen_at: "2026-12-03T17:00:00Z", rows: 10, evaluated_days: phase - 1, pending: [], daily: [], initial_holdout: [dates[2]],
        settings: { threshold: .55, latency_us: 250000, fee_usd_per_side: .61, slippage_ticks_per_side: 1 }, baseline: model,
        imbalance: model, difference: 0, ci95: null } : null };
  });
  const router = createMemoryRouter(appRouter.routes, { initialEntries: ["/recorders?account=2&view=coverage"] });
  render(<RouterProvider router={router} />);
  fireEvent.click(await screen.findByRole("button", { name: "Build research dataset" }));
  await screen.findByText("No saved datasets for these recordings.");
  fireEvent.change(screen.getByLabelText("First trade date"), { target: { value: dates[0] } });
  fireEvent.change(screen.getByLabelText("Last trade date"), { target: { value: dates[2] } });
  fireEvent.click(screen.getByRole("button", { name: "Build research dataset" }));
  await screen.findByText("33 eligible = 30 exported + 3 excluded");
  fireEvent.change(screen.getByLabelText("Train through"), { target: { value: dates[1] } });
  fireEvent.click(screen.getByRole("button", { name: "Freeze models and score holdout" }));
  const card = within(await screen.findByRole("region", { name: "Paired forecast scorecard" }));
  expect(card.getByText("Evaluated trading days").nextElementSibling?.textContent).toBe("1");
  fireEvent.change(screen.getByLabelText("Completed session to score"), { target: { value: "2026-12-03" } });
  fireEvent.click(screen.getByRole("button", { name: "Score with frozen models" }));
  await waitFor(() => expect(card.getByText("Evaluated trading days").nextElementSibling?.textContent).toBe("2"));
  expect(requests).toEqual([{ action: "build", first: dates[0], last: dates[2] },
    { action: "fit", dataset, train_through: dates[1] }, { action: "score", experiment, day: "2026-12-03" }]);
  fireEvent.click(screen.getByRole("button", { name: "Back to coverage" }));
  await screen.findByRole("heading", { name: "Daily MNQ coverage" });
});

it("opens an old bookmark, compares prior-day signals and preserves the selected account going both ways", async () => {
  Element.prototype.scrollIntoView = vi.fn();
  const calls: number[] = [];
  const closeDepth = vi.fn();
  vi.mocked(streamProjectXMarketDepth).mockReturnValue(closeDepth);
  vi.mocked(requestJson).mockImplementation(async (path, options) => {
    const query = options?.query ?? {};
    if (path === "/api/accounts/2/recorded-signals") {
      const prior = query.day === "2026-11-17";
      return { account_id: 2, day: prior ? query.day : "2026-11-18", signals: (prior ? [6, 9] : [51]).map(id => ({
        id, at: "2026-11-17T19:55:00Z", contract: "CON.F.US.MNQ.Z26", imbalance: "bid-heavy", rule: "0.1/30",
      })), previous_day: prior ? null : "2026-11-17", next_day: null, next_before: null };
    }
    const replay = /^\/api\/accounts\/2\/recorded-signals\/(\d+)\/replay$/.exec(path);
    if (replay) {
      const id = Number(replay[1]); calls.push(id);
      expect(options?.method ?? "GET").toBe("GET");
      expect(query).toMatchObject({ stop_a: "25", target_a: "25", stop_b: "8", target_b: "10", quantity: 1 });
      const native = id === 6 ? {trade_date: "2026-11-16", expiration: "2026-11-17", mark_at: 100,
        received: 80, mark_age: 12.3, unknown_oi_age: 2, walls: [{side: "C", price: 120, exposure: 4000},
          {side: "P", price: 95, exposure: 5000}]} : null;
      return { account_id: 2, id, entry: 100, side: "Long", quantity: 1, native, entry_native: native, exits: {
        a: { net: 48.78, reason: "Target", price: 125, native }, b: { net: 18.78, reason: "Target", price: 110 },
      }, coverage: null };
    }
    return new Promise(() => {});
  });
  const router = createMemoryRouter(appRouter.routes, { initialEntries: ["/backtesting?account=2"] });
  render(<RouterProvider router={router} />);
  await screen.findByRole("heading", { name: "Recorded live signal replay" });
  expect(router.state.location.pathname).toBe("/recorders");
  const nav = within(screen.getByRole("navigation", { name: "Main navigation" }));
  expect(nav.getAllByRole("link").map(l => l.textContent).slice(-4)).toEqual(["Scanner", "Recorders", "Health", "Appearance"]);
  expect(nav.getByRole("link", { name: "Recorders" }).getAttribute("aria-current")).toBe("page");
  expect(screen.queryByRole("region", { name: "Trade recorder" })).toBeNull();
  expect(streamProjectXMarketDepth).not.toHaveBeenCalled();
  expect(screen.queryByText("Recording and research status")).toBeNull();
  await screen.findByLabelText("Select signal 51");
  fireEvent.click(screen.getByRole("button", { name: "Previous recorded day" }));
  await screen.findByLabelText("Select signal 6");
  fireEvent.click(screen.getByLabelText("Select all shown signals"));
  const bracket = within(screen.getByRole("group", { name: "Bracket B" }));
  fireEvent.change(bracket.getByLabelText("Stop (pts)"), { target: { value: "8" } });
  fireEvent.change(bracket.getByLabelText("Target (pts)"), { target: { value: "10" } });
  fireEvent.click(screen.getByRole("button", { name: "Compare brackets (2)" }));
  expect(await screen.findByText(/A \$97.56 · B \$37.56/)).toBeTruthy();
  const contexts = screen.getAllByText(/NQ daily · C 120.00 · P 95.00/);
  expect(contexts).toHaveLength(2);
  fireEvent.click(contexts[0]);
  expect(screen.getAllByText("Chain 2026-11-16 · Expiry 2026-11-17")).toHaveLength(2);
  expect(screen.getAllByText(/OI timestamp unavailable on 2 series/)).toHaveLength(2);
  expect(calls).toEqual([6, 9]);
  expect(vi.mocked(requestJson).mock.calls.every(([, opt]) => (opt?.method ?? "GET") === "GET")).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Research & comparisons" }));
  expect(await screen.findByText("Recording and research status")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Recorded liquidity" }));
  expect(screen.getByRole("region", { name: "Liquidity heatmap" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Live & recorded liquidity" })).toBeTruthy();
  await waitFor(() => expect(streamProjectXMarketDepth).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(vi.mocked(requestJson).mock.calls.some(([path]) => path === "/api/accounts/2/order-book-history")).toBe(true));
  fireEvent.click(nav.getByRole("link", { name: "Bot" }));
  await screen.findByRole("heading", { name: "TopBot" });
  expect(router.state.location.search).toBe("?account=2");
  expect(screen.queryByRole("region", { name: "Trade recorder" })).toBeNull();
  await waitFor(() => expect(closeDepth).toHaveBeenCalledTimes(1));
  fireEvent.change(screen.getByRole("combobox", { name: "Active Account" }), { target: { value: "1" } });
  await waitFor(() => expect(nav.getByRole("link", { name: "Recorders" }).getAttribute("href")).toBe("/recorders?account=1"));
  fireEvent.click(nav.getByRole("link", { name: "Recorders" }));
  await screen.findByRole("region", { name: "Trade recorder" });
  expect(router.state.location.search).toBe("?account=1");
  fireEvent.click(screen.getByRole("button", { name: "Recorded liquidity" }));
  await waitFor(() => expect(vi.mocked(requestJson).mock.calls.some(([path]) => path === "/api/accounts/1/order-book-history")).toBe(true));
  expect(screen.queryByText(/A \$97.56/)).toBeNull();
  fireEvent.click(nav.getByRole("link", { name: "Health" }));
  expect(await screen.findByRole("heading", { name: "Health" })).toBeTruthy();
  expect(nav.getByRole("link", { name: "Health" }).getAttribute("aria-current")).toBe("page");
  expect(screen.getByRole("heading", { name: "Discord reader" })).toBeTruthy();
});
